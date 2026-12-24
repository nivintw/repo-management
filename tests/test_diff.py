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
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "commit.gpgsign", "false")
    return path


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "--no-verify", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _reverse_unordered(obj: object, *, key: str | None = None) -> object:
    """Recursively reverse every list except order-sensitive ``codeowners``."""
    if isinstance(obj, dict):
        return {k: _reverse_unordered(v, key=k) for k, v in obj.items()}
    if isinstance(obj, list):
        items = [_reverse_unordered(item) for item in obj]
        return items if key == "codeowners" else list(reversed(items))
    return obj


_FULL_CONFIG: dict[str, Any] = yaml.safe_load("""\
repos: [org/alpha]
settings: {visibility: private, topics: [python, automation, cli]}
actions:
  allowed_actions: selected
  selected_actions: {patterns_allowed: ["astral-sh/*", "actions/*"]}
labels:
  - {name: bug, color: d73a49}
  - {name: chore, color: cccccc}
  - {name: stale, absent: true}
collaborators:
  - {username: Alice, permission: maintain}
  - {username: bob, permission: push}
teams:
  - {slug: Core, permission: push}
  - {slug: ops, permission: maintain}
deploy_keys:
  - {title: ci, key: "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKEY1 old@host"}
  - {title: bot, key: "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKEY2 bot@host"}
autolinks:
  - {key_prefix: "JIRA-", url_template: "https://jira.example.com/<num>"}
  - {key_prefix: "INC-", url_template: "https://inc.example.com/<num>"}
webhooks:
  - {url: "https://hooks.example.com/a", events: [push, pull_request]}
  - {url: "https://hooks.example.com/old", events: [push], absent: true}
secrets:
  - {name: FIRST_SECRET, value_from_env: FIRST_SECRET}
  - {name: second_secret, value_from_env: SECOND_SECRET}
  - {name: OLD_SECRET, absent: true}
variables:
  - {name: VAR_A, value: "1"}
  - {name: var_b, value: "2"}
codeowners:
  - {pattern: "*", owners: ["@org/core"]}
  - {pattern: "/docs/", owners: ["@org/docs"]}
rulesets:
  - name: main-guard
    bypass_actors:
      - {actor_type: Team, actor_slug: core, bypass_mode: always}
      - {actor_type: OrganizationAdmin, actor_id: 1, bypass_mode: exempt}
    conditions:
      ref_name:
        include: ["~DEFAULT_BRANCH", "refs/heads/release/*"]
        exclude: ["refs/heads/tmp/*"]
    rules:
      - {type: deletion}
      - type: pull_request
        parameters: {required_approving_review_count: 1, allowed_merge_methods: [squash, rebase]}
      - {type: required_status_checks, parameters: {required_status_checks: [lint, test]}}
      - type: required_deployments
        parameters: {required_deployment_environments: [staging, prod]}
      - type: workflows
        parameters:
          workflows:
            - {repository_id: 1, path: ".github/workflows/a.yml"}
            - {repository_id: 2, path: ".github/workflows/b.yml"}
      - {type: code_scanning, parameters: {code_scanning_tools: [{tool: CodeQL}, {tool: Semgrep}]}}
  - name: push-guard
    target: push
    rules:
      - {type: file_path_restriction, parameters: {restricted_file_paths: ["secrets/", ".env"]}}
      - type: file_extension_restriction
        parameters: {restricted_file_extensions: [".pem", ".key"]}
  - {name: old-ruleset, absent: true}
environments:
  - name: production
    reviewers: [{type: User, login: Alice}, {type: Team, slug: core}]
    deployment_branch_policy:
      custom_branch_policies: true
      patterns: [{name: main, type: branch}, {name: "v*", type: tag}]
    secrets: [{name: ENV_A, value_from_env: ENV_A}]
    variables: [{name: E_VAR_1, value: x}, {name: e_var_2, value: y}]
  - {name: staging}
""")


def test_canonical_diff_ignores_reordering_and_catches_real_changes(tmp_path: Path) -> None:
    """Reordering unordered lists + normalizing identity casing/comments produces zero diff."""
    base_dir, curr_dir = tmp_path / "base", tmp_path / "curr"
    _write(base_dir / "fleet.yml", yaml.safe_dump(_FULL_CONFIG))

    equiv: Any = _reverse_unordered(_FULL_CONFIG)
    equiv["labels"][0]["name"] = "STALE"
    equiv["labels"][1]["color"] = "#CCCCCC"
    equiv["collaborators"][1]["username"] = "alice"
    equiv["teams"][1]["slug"] = "core"
    equiv["deploy_keys"][1]["key"] = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKEY1 new@host"
    equiv["secrets"][2]["name"] = "first_secret"
    equiv["variables"][0]["name"] = "VAR_B"
    equiv["rulesets"][2]["bypass_actors"][0].pop("actor_id")
    equiv["environments"][1]["name"] = "Production"
    _write(curr_dir / "fleet.yml", yaml.safe_dump(equiv))

    base, curr = load_fleet(base_dir), load_fleet(curr_dir)
    diff = diff_fleets(curr, base)
    assert diff.targets == []
    assert diff.unchanged_count == 1

    forced = diff_fleets(curr, base, force_secrets=True)
    assert forced.sections_by_repo == {"org/alpha": frozenset({"secrets", "environments"})}

    # Reordering CODEOWNERS rules IS semantically significant (last pattern wins)
    co_changed = copy.deepcopy(equiv)
    co_changed["codeowners"].reverse()
    _write(curr_dir / "fleet.yml", yaml.safe_dump(co_changed))
    assert diff_fleets(load_fleet(curr_dir), base).sections_by_repo == {
        "org/alpha": frozenset({"codeowners"})
    }

    # Label casing rename IS a real change (LabelsManager renames the label)
    label_changed = copy.deepcopy(equiv)
    label_changed["labels"][2]["name"] = "Bug"
    _write(curr_dir / "fleet.yml", yaml.safe_dump(label_changed))
    assert diff_fleets(load_fleet(curr_dir), base).sections_by_repo == {
        "org/alpha": frozenset({"labels"})
    }


def test_canonical_diff_semantic_edge_cases(tmp_path: Path) -> None:
    """Verify UpdateRule fields_set, pages disabled, visibility, modes, and force-secrets."""
    base_dir, curr_dir = tmp_path / "base", tmp_path / "curr"
    base_data = {
        "repos": ["org/alpha", "org/removed"],
        "settings": {"private": False},
        "pages": {"enabled": False, "cname": "old.example.com"},
        "rulesets": [{"name": "upd", "rules": [{"type": "update"}]}],
        "webhooks": [
            {"url": "https://hooks.example.com/h", "events": ["push"], "secret_from_env": "H"}
        ],
    }
    _write(base_dir / "fleet.yml", yaml.safe_dump(base_data))

    # private: false == visibility: public; pages.enabled: false ignores cname;
    # empty add-only labels == None; removed repo omitted; new repo gets sections=None.
    equiv_plus_new = {
        **base_data,
        "repos": ["org/alpha", "org/brand-new"],
        "settings": {"visibility": "public"},
        "pages": {"enabled": False, "cname": "new.example.com"},
        "labels": [],
    }
    _write(curr_dir / "fleet.yml", yaml.safe_dump(equiv_plus_new))
    diff = diff_fleets(load_fleet(curr_dir), load_fleet(base_dir))
    assert [name for name, _ in diff.targets] == ["org/brand-new"]
    assert diff.sections_by_repo == {"org/brand-new": None}
    assert diff.unchanged_count == 1
    assert not needs_source_timestamps(diff.targets, diff.sections_by_repo)

    forced = diff_fleets(load_fleet(curr_dir), load_fleet(base_dir), force_secrets=True)
    assert forced.sections_by_repo is not None
    assert forced.sections_by_repo["org/alpha"] == frozenset({"webhooks"})

    # Explicit `update_allows_fetch_and_merge: false` differs from bare `{type: update}`
    # AND switching labels_mode to authoritative with `labels: []` is a real change.
    edited = {
        **equiv_plus_new,
        "repos": ["org/alpha"],
        "labels_mode": "authoritative",
        "rulesets": [
            {
                "name": "upd",
                "rules": [
                    {"type": "update", "parameters": {"update_allows_fetch_and_merge": False}}
                ],
            }
        ],
    }
    _write(curr_dir / "fleet.yml", yaml.safe_dump(edited))
    changed = diff_fleets(load_fleet(curr_dir), load_fleet(base_dir))
    assert changed.sections_by_repo == {"org/alpha": frozenset({"rulesets", "labels"})}


def test_git_e2e_refactor_scoping_and_drift(
    tmp_path: Path, fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refactor makes 0 API calls; 1-section base edit scopes calls; --drift checks all."""
    repo = _init_repo(tmp_path)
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
    base_sha = _commit_all(repo, "initial fleet")
    for name in ("org/alpha", "org/beta", "org/gamma"):
        fake_gh.add_repo(name, description="out-of-band-drift")
    monkeypatch.setattr(cli, "get_client", lambda _token=None, **_kw: fake_gh.new_client())

    # Split a.yml without altering resolved configs -> 0 API calls for plan/apply/list-repos
    _write(cfg / "a.yml", "extends: base.yml\nrepos: [org/alpha]\n")
    _write(cfg / "beta.yml", "extends: base.yml\nrepos: [org/beta]\n")
    assert (
        "0 change(s) across 0 repo(s). (3 unchanged, skipped)"
        in runner.invoke(cli.app, ["plan", "--config-dir", str(cfg)]).stdout
    )
    assert (
        "nothing to do (3 unchanged, skipped)"
        in runner.invoke(cli.app, ["apply", "--config-dir", str(cfg), "--yes"]).stdout
    )
    assert (
        runner.invoke(
            cli.app, ["list-repos", "--config-dir", str(cfg), "--changed", "--format", "names"]
        ).stdout
        == ""
    )
    assert fake_gh.calls == []

    # Edit ONLY `labels` in shared/common.yml; org/gamma overrides `bug` so only alpha & beta
    # change — and ONLY `/labels` (not `/rulesets` or settings) is queried on GitHub.
    _write(
        repo / "shared" / "common.yml",
        'settings:\n  description: Shared\nlabels:\n  - {name: bug, color: "111111"}\n'
        "rulesets:\n  - {name: guard, rules: [{type: deletion}]}\n",
    )
    assert (
        runner.invoke(
            cli.app, ["list-repos", "--config-dir", str(cfg), "--changed", "--format", "names"]
        ).stdout.strip()
        == "alpha,beta"
    )
    assert runner.invoke(
        cli.app, ["list-repos", "--config-dir", str(cfg), "--changed"]
    ).stdout.splitlines() == ["org/alpha", "org/beta"]
    # --repo + --base filters to that repo (unchanged -> 0 calls, unknown -> error)
    assert (
        "1 unchanged, skipped"
        in runner.invoke(
            cli.app, ["plan", "--config-dir", str(cfg), "--repo", "org/gamma", "--base", "main"]
        ).stdout
    )
    assert fake_gh.calls == []
    assert (
        runner.invoke(
            cli.app, ["plan", "--config-dir", str(cfg), "--repo", "org/nope", "--base", "main"]
        ).exit_code
        == 1
    )

    plan_res = runner.invoke(cli.app, ["plan", "--config-dir", str(cfg)])
    assert plan_res.exit_code == 0, plan_res.stdout + plan_res.stderr
    assert "1 unchanged, skipped" in plan_res.stdout
    assert {call.path for call in fake_gh.calls} == {
        "/repos/org/alpha",
        "/repos/org/alpha/labels",
        "/repos/org/beta",
        "/repos/org/beta/labels",
    }

    # Post-merge apply with --base <before_sha> writes only labels; --drift fixes description drift
    _commit_all(repo, "update bug label color")
    fake_gh.calls.clear()
    apply_res = runner.invoke(
        cli.app, ["apply", "--config-dir", str(cfg), "--base", base_sha, "--yes"]
    )
    assert apply_res.exit_code == 0, apply_res.stdout + apply_res.stderr
    assert fake_gh.repos["org/alpha"].labels["bug"]["color"] == "111111"
    assert fake_gh.repos["org/beta"].labels["bug"]["color"] == "111111"
    assert "bug" not in fake_gh.repos["org/gamma"].labels
    assert fake_gh.repos["org/alpha"].payload["description"] == "out-of-band-drift"

    drift_res = runner.invoke(cli.app, ["apply", "--drift", "--config-dir", str(cfg), "--yes"])
    assert drift_res.exit_code == 0, drift_res.stdout + drift_res.stderr
    assert all(
        fake_gh.repos[n].payload["description"] == "Shared"
        for n in ("org/alpha", "org/beta", "org/gamma")
    )


def test_git_baseline_edge_cases_and_errors(tmp_path: Path) -> None:
    """Verify NULL_GIT_SHA, absent baseline config, and fail-closed error guards."""
    non_git = tmp_path / "plain"
    _write(non_git / "fleet.yml", "repos: [org/a]\n")
    assert "--drift" in runner.invoke(cli.app, ["plan", "--config-dir", str(non_git)]).stderr
    assert (
        "cannot be used together"
        in runner.invoke(
            cli.app, ["plan", "--drift", "--base", "main", "--config-dir", str(non_git)]
        ).stderr
    )

    repo = _init_repo(tmp_path / "repo")
    _write(repo / "README.md", "hello\n")
    before_config = _commit_all(repo, "before config")
    cfg = repo / "config"
    _write(cfg / "fleet.yml", "repos: [org/a]\n")
    _commit_all(repo, "add config")
    assert load_fleet_at_ref(cfg, NULL_GIT_SHA) == []
    assert load_fleet_at_ref(cfg, before_config) == []

    # Corrupt baseline config surfaces a clear error with --drift guidance
    _write(cfg / "fleet.yml", "repos: [not-a-valid-repo]\n")
    bad_sha = _commit_all(repo, "bad baseline")
    with pytest.raises(ConfigError, match="--drift"):
        load_fleet_at_ref(cfg, bad_sha)

    # Multi-owner fleet rejects --changed --format names
    _write(cfg / "fleet.yml", "repos: [org/a, other/b]\n")
    assert (
        "single-owner"
        in runner.invoke(
            cli.app,
            ["list-repos", "--config-dir", str(cfg), "--base", before_config, "--format", "names"],
        ).stderr
    )

    for bad_ref, pattern in (
        ("does-not-exist", "not found"),
        ("--all", "invalid baseline git ref"),
        ("main\0bad", "invalid baseline git ref"),
    ):
        with pytest.raises(ConfigError, match=pattern):
            load_fleet_at_ref(cfg, bad_ref)

    # Baseline extends escaping repo root and symlinks fail closed
    _write(cfg / "fleet.yml", "extends: ../../../../etc/passwd\nrepos: [org/a]\n")
    escape_sha = _commit_all(repo, "escape attempt")
    with pytest.raises(ConfigError, match="escapes repository root"):
        load_fleet_at_ref(cfg, escape_sha)

    (cfg / "link.yml").symlink_to("/etc/passwd")
    symlink_sha = _commit_all(repo, "symlink in config")
    with pytest.raises(ConfigError, match="not a regular file"):
        load_fleet_at_ref(cfg, symlink_sha)
