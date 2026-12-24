# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Focused tests for config merging, fleet discovery, custom validators, rulesets, and Change."""

from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import ValidationError

from repo_management.changes import REDACTED, Action, Change
from repo_management.config import (
    ActionsConfig,
    Autolink,
    CodeownersEntry,
    ConfigError,
    DeploymentBranchPolicy,
    Label,
    Pages,
    PagesSource,
    ProjectField,
    ProjectsConfig,
    Reviewer,
    Secret,
    SelectedActions,
    Settings,
    Variable,
    Webhook,
    fleet_env_sources,
    fleet_repo_names,
    fleet_repos,
    fleet_variable_env_sources,
    load_config,
    load_fleet,
    load_projects_config,
)
from repo_management.ruleset import BypassActor, Conditions, CopilotCodeReviewRule, Ruleset


def _write(directory: Path, name: str, text: str) -> Path:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def test_extends_merge_semantics_and_cycles(tmp_path: Path) -> None:
    """Extends merges scalars, keyed lists, absent overrides, modes, and rejects cycles."""
    _write(
        tmp_path,
        "base.yml",
        """\
settings: {has_wiki: false, description: base}
labels_mode: authoritative
labels:
  - {name: bug, color: ff0000}
  - {name: old, color: 000000}
secrets:
  - {name: S1, value_from_env: S1_ENV}
  - {name: DROP_ME, value_from_env: DROP_ENV}
webhooks:
  - {url: https://e.x/h, events: [push], secret_from_env: WH_ENV}
deploy_keys:
  - {title: ci, key: "ssh-ed25519 AAAA"}
autolinks:
  - {key_prefix: "BUG-", url_template: "https://e.x/<num>"}
environments:
  - name: prod
    wait_timer: 5
    secrets: [{name: ES, value_from_env: ES_ENV}]
""",
    )
    child = _write(
        tmp_path,
        "child.yml",
        """\
extends: base.yml
repos: [org/app]
settings: {description: child}
labels:
  - {name: bug, color: "#00FF00"}
  - {name: old, absent: true}
secrets:
  - {name: DROP_ME, absent: true}
variables:
  - {name: V1, value_from_env: V1_ENV}
deploy_keys:
  - {title: ci, key: "ssh-ed25519 BBBB"}
autolinks:
  - {key_prefix: "BUG-", url_template: "https://e.x/issues/<num>"}
environments:
  - name: prod
    wait_timer: 10
""",
    )
    cfg = load_config(child)
    assert cfg.settings is not None
    assert cfg.settings.has_wiki is False
    assert cfg.settings.description == "child"
    assert cfg.labels_mode == "authoritative"
    assert cfg.labels is not None
    by_label = {lbl.name: lbl for lbl in cfg.labels}
    assert by_label["bug"].color == "00ff00"
    assert by_label["old"].absent is True
    assert cfg.env_sources() == {"S1_ENV", "WH_ENV", "ES_ENV", "V1_ENV"}
    assert cfg.variable_env_sources() == {"V1_ENV"}
    assert cfg.environments is not None
    assert next(iter(cfg.environments)).wait_timer == 10

    # Cycles and missing parents raise ConfigError
    _write(tmp_path, "cyc_a.yml", "extends: cyc_b.yml\nrepos: [o/a]\n")
    _write(tmp_path, "cyc_b.yml", "extends: cyc_a.yml\nrepos: [o/b]\n")
    with pytest.raises(ConfigError, match="circular extends"):
        load_config(tmp_path / "cyc_a.yml")


def test_fleet_discovery_duplicates_orphan_bases_and_projects_coexistence(tmp_path: Path) -> None:
    """load_fleet discovers applied files, allows projects.yml, and rejects duplicates/orphans."""
    _write(tmp_path, "base.yml", "settings: {has_wiki: false}\n")
    _write(
        tmp_path,
        "a.yml",
        "extends: base.yml\nrepos: [org/one]\nsecrets: [{name: S, value_from_env: S_ENV}]\n",
    )
    _write(tmp_path, "b.yaml", "repos: [org/two]\nvariables: [{name: V, value_from_env: V_ENV}]\n")
    _write(
        tmp_path,
        "projects.yml",
        "owner: org\nnumber: 1\nfields:\n  - {name: Target, data_type: date}\n",
    )

    fleet = load_fleet(tmp_path)
    assert [f.path.name for f in fleet] == ["a.yml", "b.yaml"]
    assert fleet_repos(tmp_path) == ["org/one", "org/two"]
    assert fleet_repo_names(tmp_path) == ["one", "two"]
    assert fleet_env_sources(tmp_path) == {"S_ENV", "V_ENV"}
    assert fleet_variable_env_sources(tmp_path) == {"V_ENV"}

    # Case-insensitive duplicate repo across files
    _write(tmp_path, "dup.yml", "repos: [ORG/ONE]\n")
    with pytest.raises(ConfigError, match="listed in both"):
        load_fleet(tmp_path)
    (tmp_path / "dup.yml").unlink()

    # Unextended orphan base file
    _write(tmp_path, "orphan.yml", "settings: {has_wiki: false}\n")
    with pytest.raises(ConfigError, match="declares no repos"):
        load_fleet(tmp_path)
    (tmp_path / "orphan.yml").unlink()

    # Multi-owner fleet rejects owner-stripped token scoping
    _write(tmp_path, "other.yml", "repos: [other/svc]\n")
    with pytest.raises(ConfigError, match="single-owner"):
        fleet_repo_names(tmp_path)


@pytest.mark.parametrize(
    ("fn", "match"),
    [
        (lambda: Settings(visibility="public", private=True), "only one of"),
        (lambda: Settings(squash_merge_commit_message="BLANK"), "squash_merge_commit_title"),
        (lambda: Settings(merge_commit_message="PR_BODY"), "merge_commit_title"),
        (lambda: Secret(name="X"), "exactly one"),
        (lambda: Secret(name="X", value="a", value_from_env="B"), "exactly one"),
        (lambda: Variable(name="X"), "exactly one"),
        (
            lambda: ActionsConfig(allowed_actions="all", selected_actions=SelectedActions()),
            "selected",
        ),
        (lambda: Pages(enabled=True), "build_type"),
        (lambda: Pages(enabled=True, build_type="legacy"), "source"),
        (
            lambda: Pages(enabled=True, build_type="workflow", source=PagesSource(branch="main")),
            "must not be set",
        ),
        (lambda: Autolink(key_prefix="X-", url_template="https://e.x/no-placeholder"), "<num>"),
        (lambda: CodeownersEntry(pattern="*", owners=[]), "owners"),
        (lambda: Reviewer(type="User", slug="team"), "login"),
        (lambda: Reviewer(type="Team", login="alice"), "slug"),
        (lambda: Reviewer(type="User", login="../bad"), "valid"),
        (
            lambda: DeploymentBranchPolicy(protected_branches=True, custom_branch_policies=True),
            "both",
        ),
        (
            lambda: DeploymentBranchPolicy(protected_branches=True, patterns=[{"name": "main"}]),
            "custom",
        ),
        (lambda: ProjectField(name="Status", data_type="single_select"), "options"),
        (
            lambda: ProjectsConfig.model_validate(
                {"owner": "o", "fields": [{"name": "T", "data_type": "date"}]}
            ),
            "exactly one",
        ),
        (
            lambda: ProjectsConfig.model_validate(
                {
                    "owner": "o",
                    "number": 1,
                    "title": "X",
                    "fields": [{"name": "T", "data_type": "date"}],
                }
            ),
            "exactly one",
        ),
        (lambda: BypassActor(actor_type="Team", bypass_mode="always"), "actor_slug"),
        (
            lambda: BypassActor(
                actor_type="Team", actor_id=1, actor_slug="core", bypass_mode="always"
            ),
            "exactly one",
        ),
    ],
)
def test_custom_cross_field_validators(fn: Callable[[], object], match: str) -> None:
    """Custom cross-field and invariant validators reject contradictory config combinations."""
    with pytest.raises((ValidationError, ValueError), match=match):
        fn()


def test_config_errors_and_env_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Repo path safety, invalid YAML/projects files, absent warnings, and env resolution."""
    for bad in ("repos: [../repo]\n", 'repos: ["o/r?x=1"]\n', "repos: [unterminated\n", "- list\n"):
        with pytest.raises(ConfigError):
            load_config(_write(tmp_path, "bad.yml", bad))
    with pytest.raises(ConfigError):
        load_projects_config(tmp_path / "missing.yml")

    with pytest.warns(UserWarning, match="ignored"):
        lbl = Label.model_validate({"name": "x", "absent": True, "color": 123})
    assert lbl.absent

    monkeypatch.setenv("MY_TOK", "val")
    assert Secret(name="S", value_from_env="MY_TOK").resolve() == "val"
    assert (
        Webhook(url="https://e.x/h", events=["push"], secret_from_env="MY_TOK").resolve_secret()
        == "val"
    )
    monkeypatch.delenv("MY_TOK")
    with pytest.raises(ConfigError):
        Secret(name="S", value_from_env="MY_TOK").resolve()


def test_ruleset_api_translation_and_change_invariants() -> None:
    """Ruleset translates to API payloads; Change renders, redacts, and guards diagnostics."""
    rs = Ruleset(
        name="main",
        enforcement="active",
        conditions=Conditions(ref_name={"include": ["~DEFAULT_BRANCH"], "exclude": []}),
        bypass_actors=[
            BypassActor(actor_type="OrganizationAdmin", bypass_mode="exempt"),
        ],
        rules=[
            {"type": "deletion"},
            CopilotCodeReviewRule(type="copilot_code_review"),
        ],
    )
    payload = rs.to_api()
    assert payload["name"] == "main"
    assert payload["target"] == "branch"
    assert payload["bypass_actors"] == [
        {"actor_type": "OrganizationAdmin", "bypass_mode": "exempt"}
    ]
    assert len(payload["rules"]) == 2
    assert Ruleset.model_validate({"name": "old", "absent": True}).absent is True

    async def _noop() -> None:
        pass

    assert (
        Change("labels", Action.CREATE, "bug", None, "red", _noop)
        .describe()
        .startswith("+ [labels]")
    )
    assert (
        Change("settings", Action.UPDATE, "desc", "a", "b", _noop).describe()
        == "~ [settings] desc: 'a' -> 'b'"
    )
    assert (
        Change("labels", Action.DELETE, "old", "red", None, _noop)
        .describe()
        .startswith("- [labels]")
    )
    assert (
        REDACTED
        in Change("secrets", Action.UPDATE, "TOK", "old", "new", _noop, secret=True).describe()
    )
    diag = Change.diagnostic("vars", "V", "missing")
    assert diag.unresolved
    assert diag.describe() == "! [vars] V: missing"
    with pytest.raises(ValueError, match="diagnostic"):
        Change("vars", Action.UPDATE, "V", "old", None, _noop, error="bad")
