# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for canonical resolved-state diffing, git baseline loading, and --base / --drift."""

import copy
import shutil
import subprocess
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from conftest import FakeGitHub
from typer.testing import CliRunner

from repo_management import cli
from repo_management.config import ConfigError, load_fleet
from repo_management.diff import NULL_GIT_SHA, diff_fleets, load_fleet_at_ref
from repo_management.reconciler import needs_source_timestamps

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


def _git(cwd: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None
    res = subprocess.run(  # noqa: S603 — test fixture calling git
        [git, *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return res.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for args in (
        ("init", "-b", "main"),
        ("config", "user.email", "t@example.com"),
        ("config", "user.name", "T"),
        ("config", "commit.gpgsign", "false"),
    ):
        _git(path, *args)
    return path


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "--no-verify", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _reverse_unordered(obj: object, *, key: str | None = None) -> object:
    if isinstance(obj, dict):
        return {k: _reverse_unordered(v, key=k) for k, v in obj.items()}
    if isinstance(obj, list):
        items = [_reverse_unordered(item) for item in obj]
        return items if key == "codeowners" else list(reversed(items))
    return obj


_CONFIG: dict[str, Any] = yaml.safe_load("""\
repos: [org/alpha]
settings: {private: false, topics: [python, cli]}
actions: {allowed_actions: selected, selected_actions: {patterns_allowed: ["a/*", "b/*"]}}
pages: {enabled: false, cname: old.example.com}
labels: [{name: bug, color: d73a49}, {name: stale, absent: true}]
collaborators: [{username: Alice, permission: maintain}, {username: bob, permission: push}]
teams: [{slug: Core, permission: push}, {slug: ops, permission: maintain}]
deploy_keys: [{title: ci, key: "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIK1 a@h"}]
autolinks: [{key_prefix: "JIRA-", url_template: "https://j.example.com/<num>"}]
webhooks: [{url: "https://h.example.com/a", events: [push, pull_request], secret_from_env: S}]
secrets: [{name: FIRST, value_from_env: FIRST}, {name: OLD, absent: true}]
variables: [{name: VAR_A, value: "1"}, {name: var_b, value: "2"}]
codeowners: [{pattern: "*", owners: ["@org/core"]}, {pattern: "/docs/", owners: ["@org/docs"]}]
rulesets:
  - name: guard
    bypass_actors:
      - {actor_type: Team, actor_slug: core, bypass_mode: always}
      - {actor_type: OrganizationAdmin, actor_id: 1, bypass_mode: exempt}
    conditions: {ref_name: {include: ["~DEFAULT_BRANCH", "refs/heads/r/*"]}}
    rules:
      - {type: update}
      - {type: required_status_checks, parameters: {required_status_checks: [lint, test]}}
      - {type: deletion}
environments:
  - name: production
    reviewers: [{type: User, login: Alice}, {type: Team, slug: core}]
    deployment_branch_policy:
      custom_branch_policies: true
      patterns: [{name: main, type: branch}, {name: "v*", type: tag}]
    secrets: [{name: ENV_A, value_from_env: ENV_A}]
    variables: [{name: E1, value: x}]
  - {name: staging}
""")


def test_canonical_diff_order_independence_and_semantic_changes(tmp_path: Path) -> None:
    """Reordering/normalization produces zero diff; semantically meaningful edits do."""
    base_dir, curr_dir = tmp_path / "base", tmp_path / "curr"
    _write(base_dir / "fleet.yml", yaml.safe_dump(_CONFIG))

    equiv: Any = _reverse_unordered(_CONFIG)
    equiv["pages"] = {"enabled": False, "cname": "new.example.com"}
    equiv["rulesets"][0]["bypass_actors"][0].pop("actor_id")
    _write(curr_dir / "fleet.yml", yaml.safe_dump(equiv))

    base, curr = load_fleet(base_dir), load_fleet(curr_dir)
    assert diff_fleets(curr, base).targets == []
    assert diff_fleets(curr, base, force_secrets=True).sections_by_repo == {
        "org/alpha": frozenset({"secrets", "environments", "webhooks"})
    }

    # Order-sensitive CODEOWNERS, label casing rename, UpdateRule params, authoritative empty
    edited = copy.deepcopy(equiv)
    edited["codeowners"].reverse()
    edited["labels"][1]["name"] = "Bug"
    edited["labels_mode"] = "authoritative"
    edited["rulesets"][0]["rules"][2] = {
        "type": "update",
        "parameters": {"update_allows_fetch_and_merge": False},
    }
    edited["repos"] = ["org/alpha", "org/brand-new"]
    _write(curr_dir / "fleet.yml", yaml.safe_dump(edited))
    diff = diff_fleets(load_fleet(curr_dir), base)
    assert diff.sections_by_repo == {
        "org/alpha": frozenset({"codeowners", "labels", "rulesets"}),
        "org/brand-new": None,
    }
    assert needs_source_timestamps(diff.targets, diff.sections_by_repo)


def test_git_e2e_refactor_scoping_shallow_and_drift(
    tmp_path: Path, fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refactor makes 0 calls; 1-section edit scopes calls; shallow fetch & --drift work."""
    repo = _init_repo(tmp_path / "origin")
    cfg = repo / "config"
    _write(
        repo / "shared" / "common.yml",
        "settings:\n  description: Shared\nlabels:\n  - {name: bug, color: d73a49}\n"
        "rulesets:\n  - {name: guard, rules: [{type: deletion}]}\n",
    )
    _write(cfg / "base.yml", "extends: ../shared/common.yml\n")
    _write(cfg / "a.yml", "extends: base.yml\nrepos: [org/alpha, org/beta]\n")
    _write(
        cfg / "b.yml",
        'extends: base.yml\nrepos: [org/gamma]\nlabels:\n  - {name: bug, color: "000000"}\n',
    )
    base_sha = _commit(repo, "initial fleet")
    for name in ("org/alpha", "org/beta", "org/gamma"):
        fake_gh.add_repo(name, description="drifted")
    monkeypatch.setattr(cli, "get_client", lambda _token=None, **_kw: fake_gh.new_client())

    # Splitting files across extends without effective config changes -> 0 API calls
    _write(cfg / "a.yml", "extends: base.yml\nrepos: [org/alpha]\n")
    _write(cfg / "beta.yml", "extends: base.yml\nrepos: [org/beta]\n")
    res = runner.invoke(cli.app, ["plan", "--config-dir", str(cfg)])
    assert res.exit_code == 0, res.stdout + res.stderr
    assert "3 unchanged, skipped" in res.stdout
    res = runner.invoke(cli.app, ["apply", "--config-dir", str(cfg), "--yes"])
    assert res.exit_code == 0, res.stdout + res.stderr
    assert "3 unchanged, skipped" in res.stdout
    res = runner.invoke(
        cli.app, ["list-repos", "--config-dir", str(cfg), "--changed", "--format", "names"]
    )
    assert res.exit_code == 0, res.stdout + res.stderr
    assert res.stdout == ""
    assert fake_gh.calls == []

    # Edit ONLY labels in shared/common.yml; org/gamma overrides bug -> only alpha & beta /labels
    _write(
        repo / "shared" / "common.yml",
        'settings:\n  description: Shared\nlabels:\n  - {name: bug, color: "111111"}\n'
        "rulesets:\n  - {name: guard, rules: [{type: deletion}]}\n",
    )
    res = runner.invoke(
        cli.app, ["list-repos", "--config-dir", str(cfg), "--changed", "--format", "names"]
    )
    assert res.exit_code == 0, res.stdout + res.stderr
    assert res.stdout.strip() == "alpha,beta"
    res = runner.invoke(
        cli.app, ["plan", "--config-dir", str(cfg), "--repo", "org/gamma", "--base", "main"]
    )
    assert res.exit_code == 0, res.stdout + res.stderr
    assert "1 unchanged, skipped" in res.stdout
    assert fake_gh.calls == []

    plan_res = runner.invoke(cli.app, ["plan", "--config-dir", str(cfg)])
    assert plan_res.exit_code == 0, plan_res.stdout + plan_res.stderr
    assert {call.path for call in fake_gh.calls} == {
        "/repos/org/alpha",
        "/repos/org/alpha/labels",
        "/repos/org/beta",
        "/repos/org/beta/labels",
    }

    # Commit + shallow depth=1 clone auto-fetches base_sha, applies only labels; --drift fixes all
    _commit(repo, "update bug label")
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "--depth=1", f"file://{repo}", str(shallow))
    fake_gh.calls.clear()
    apply_res = runner.invoke(
        cli.app, ["apply", "--config-dir", str(shallow / "config"), "--base", base_sha, "--yes"]
    )
    assert apply_res.exit_code == 0, apply_res.stdout + apply_res.stderr
    assert fake_gh.repos["org/alpha"].labels["bug"]["color"] == "111111"
    assert fake_gh.repos["org/alpha"].payload["description"] == "drifted"

    drift_res = runner.invoke(
        cli.app, ["apply", "--drift", "--config-dir", str(shallow / "config"), "--yes"]
    )
    assert drift_res.exit_code == 0, drift_res.stdout + drift_res.stderr
    assert all(
        fake_gh.repos[n].payload["description"] == "Shared"
        for n in ("org/alpha", "org/beta", "org/gamma")
    )


def test_git_baseline_errors_and_guards(tmp_path: Path) -> None:
    """Verify NULL_GIT_SHA, absent baseline config, and fail-closed error guards."""
    plain = tmp_path / "plain"
    _write(plain / "fleet.yml", "repos: [org/a]\n")
    res = runner.invoke(cli.app, ["plan", "--config-dir", str(plain)])
    assert res.exit_code != 0
    assert "--drift" in res.stderr
    res = runner.invoke(cli.app, ["plan", "--drift", "--base", "main", "--config-dir", str(plain)])
    assert res.exit_code != 0
    assert "cannot be used together" in res.stderr

    repo = _init_repo(tmp_path / "repo")
    _write(repo / "README.md", "hi\n")
    before_cfg = _commit(repo, "before config")
    cfg = repo / "config"
    _write(cfg / "fleet.yml", "repos: [org/a]\n")
    _commit(repo, "add config")
    assert load_fleet_at_ref(cfg, NULL_GIT_SHA) == []
    assert load_fleet_at_ref(cfg, before_cfg) == []

    for bad_ref, pat in (("nope", "not found"), ("--all", "invalid"), ("a\0b", "invalid")):
        with pytest.raises(ConfigError, match=pat):
            load_fleet_at_ref(cfg, bad_ref)

    _write(cfg / "fleet.yml", "extends: ../../../../etc/passwd\nrepos: [org/a]\n")
    with pytest.raises(ConfigError, match="escapes repository root"):
        load_fleet_at_ref(cfg, _commit(repo, "escape"))

    (cfg / "link.yml").symlink_to("/etc/passwd")
    with pytest.raises(ConfigError, match="not a regular file"):
        load_fleet_at_ref(cfg, _commit(repo, "symlink"))
