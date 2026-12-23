# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for config loading, schema validation, extends/merge, fleet discovery, and rulesets."""

import warnings
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from repo_management.config import (
    ActionsConfig,
    Autolink,
    CodeownersEntry,
    Config,
    ConfigError,
    DeploymentBranchPattern,
    DeploymentBranchPolicy,
    Label,
    Pages,
    PagesSource,
    ProjectField,
    ProjectFieldOption,
    ProjectsConfig,
    Reviewer,
    Secret,
    SelectedActions,
    Settings,
    SharedConfig,
    TeamAccess,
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
from repo_management.ruleset import BypassActor, Conditions, CopilotCodeReviewRule, Rule, Ruleset

_RULE: TypeAdapter[Rule] = TypeAdapter(Rule)

_DATE_FIELD = [{"name": "Target", "data_type": "date"}]

_VALID_BOARD = """\
owner: nivintw
number: 2
fields:
  - name: Status
    data_type: single_select
    options:
      - {name: Todo, color: GRAY}
      - {name: Done, color: GREEN, description: Completed}
  - name: Target
    data_type: date
"""


def _write(directory: Path, text: str, name: str = "config.yaml") -> Path:
    """Write ``text`` to a file in ``directory`` and return its path."""
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Config loading & env_sources
# ---------------------------------------------------------------------------


def test_load_minimal_and_full_config(tmp_path: Path) -> None:
    """Minimal and full configs load into typed models with add-only defaults."""
    minimal = load_config(_write(tmp_path, "repos: [owner/repo]\n", name="min.yaml"))
    assert isinstance(minimal, Config)
    assert minimal.repos == ["owner/repo"]
    assert minimal.settings is None
    for section in ("collaborators", "teams", "deploy_keys", "labels", "autolinks", "rulesets"):
        assert getattr(minimal, f"{section}_mode") == "add-only"

    full = load_config(
        _write(
            tmp_path,
            """\
repos: [owner/repo, owner/other]
settings: {description: hello, topics: [a, b]}
rulesets:
  - name: main protection
    enforcement: active
    conditions: {ref_name: {include: ["~DEFAULT_BRANCH"], exclude: []}}
    rules:
      - {type: pull_request, parameters: {required_approving_review_count: 1}}
      - {type: required_linear_history}
labels: [{name: bug, color: ff0000}]
collaborators: [{username: alice, permission: admin}]
webhooks: [{url: https://e.x/hook, events: [push]}]
secrets: [{name: TOK, value: shhh}]
""",
            name="full.yaml",
        )
    )
    assert full.repos == ["owner/repo", "owner/other"]
    assert full.settings is not None
    assert full.rulesets is not None
    assert full.rulesets[0].rules[0].type == "pull_request"
    assert full.labels is not None
    assert full.labels[0].name == "bug"


_LOAD_ERRORS: dict[str, tuple[str | bytes | None, str]] = {
    "missing-file": (None, "cannot read"),
    "non-utf8": (b"\xff\xfe repos: []", "not valid UTF-8"),
    "invalid-yaml": ("repos: [unterminated\n", "invalid YAML"),
    "non-mapping-root": ("- a\n- b\n", "must be a mapping"),
    "repos-required": ("settings: {description: x}\n", "repos"),
    "empty-repos": ("repos: []\n", "repos"),
    "bad-repo-name": ("repos: [justname]\n", "owner/repo"),
    "dot-segment-repo": ("repos: [../repo]\n", "invalid path characters"),
    "query-char-repo": ('repos: ["owner/r?x=1"]\n', "invalid path characters"),
    "unknown-key": ("repos: [owner/repo]\nbogus: 1\n", "bogus"),
    "unknown-mode": ("repos: [o/r]\nteams_mode: authoritatve\n", "teams_mode"),
    "absent-string": (
        'repos: [o/r]\nsecrets: [{name: X, value_from_env: E, absent: "true"}]\n',
        "absent",
    ),
    "absent-int": ("repos: [o/r]\nsecrets: [{name: X, value_from_env: E, absent: 1}]\n", "absent"),
}


@pytest.mark.parametrize(("content", "match"), _LOAD_ERRORS.values(), ids=_LOAD_ERRORS)
def test_load_config_errors(tmp_path: Path, content: str | bytes | None, match: str) -> None:
    """Malformed files, bad schemas, and bad repo names raise ConfigError."""
    path = tmp_path / "config.yaml"
    if isinstance(content, bytes):
        path.write_bytes(content)
    elif isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_config(path)


def test_env_sources_and_variable_subset(tmp_path: Path) -> None:
    """env_sources() unions repo and environment env vars, skipping inline and absent entries."""
    config = load_config(
        _write(
            tmp_path,
            """\
repos: [owner/repo]
secrets: [{name: TOK, value_from_env: TOK_ENV}, {name: INLINE, value: literal}]
variables: [{name: VAR, value_from_env: VAR_ENV}]
webhooks: [{url: https://e.x/hook, secret_from_env: HOOK_ENV}]
environments:
  - name: prod
    secrets: [{name: ENV_S, value_from_env: ENV_TOK}, {name: OLD, absent: true}]
    variables: [{name: ENV_V, value_from_env: ENV_VAR}]
""",
        )
    )
    assert config.env_sources() == {"TOK_ENV", "VAR_ENV", "HOOK_ENV", "ENV_TOK", "ENV_VAR"}
    assert config.variable_env_sources() == {"VAR_ENV", "ENV_VAR"}

    with pytest.warns(UserWarning, match="absent: true"):
        absent_only = load_config(
            _write(
                tmp_path,
                """\
repos: [owner/repo]
secrets: [{name: INLINE, value: literal}, {name: TOK, value_from_env: TOK_ENV, absent: true}]
variables: [{name: VAR, value_from_env: VAR_ENV, absent: true}]
webhooks: [{url: https://e.x/hook, events: [push], secret_from_env: HOOK_ENV, absent: true}]
""",
                name="absent.yaml",
            )
        )
    assert absent_only.env_sources() == set()
    assert absent_only.variable_env_sources() == set()


# ---------------------------------------------------------------------------
# Model validation, normalization, absent handling, and env resolution
# ---------------------------------------------------------------------------

_MODEL_ERRORS: dict[str, tuple[type[BaseModel], dict[str, Any], str]] = {
    "secret-no-source": (Secret, {"name": "X"}, "exactly one"),
    "secret-both": (Secret, {"name": "X", "value": "a", "value_from_env": "B"}, "exactly one"),
    "secret-absent-typo": (
        Secret,
        {"name": "X", "absent": True, "not_a_field": "x"},
        "not_a_field",
    ),
    "var-no-source": (Variable, {"name": "X"}, "exactly one"),
    "var-both": (Variable, {"name": "X", "value": "a", "value_from_env": "B"}, "exactly one"),
    "actions-no-policy": (ActionsConfig, {"selected_actions": {}}, "selected"),
    "actions-all-policy": (
        ActionsConfig,
        {"allowed_actions": "all", "selected_actions": {}},
        "selected",
    ),
    "actions-retention": (ActionsConfig, {"artifact_and_log_retention_days": 0}, "greater than 0"),
    "reviewer-user-slug": (Reviewer, {"type": "User", "slug": "team"}, "'User' reviewer"),
    "reviewer-team-login": (Reviewer, {"type": "Team", "login": "octocat"}, "'Team' reviewer"),
    "reviewer-traversal": (
        Reviewer,
        {"type": "Team", "slug": "../../orgs/x"},
        "not a valid GitHub",
    ),
    "reviewer-slash": (Reviewer, {"type": "User", "login": "a/b"}, "not a valid GitHub"),
    "reviewer-hyphen": (Reviewer, {"type": "User", "login": "-lead"}, "not a valid GitHub"),
    "team-slash": (TeamAccess, {"slug": "bad/slug"}, "not a valid team slug"),
    "team-dot": (TeamAccess, {"slug": ".dot"}, "not a valid team slug"),
    "policy-both-true": (
        DeploymentBranchPolicy,
        {"protected_branches": True, "custom_branch_policies": True},
        "cannot both be true",
    ),
    "policy-patterns-without-custom": (
        DeploymentBranchPolicy,
        {"patterns": [{"name": "v*", "type": "tag"}]},
        "requires 'custom_branch_policies: true'",
    ),
    "policy-duplicate-patterns": (
        DeploymentBranchPolicy,
        {"custom_branch_policies": True, "patterns": [{"name": "v*", "type": "tag"}] * 2},
        "duplicate",
    ),
    "pattern-blank": (DeploymentBranchPattern, {"name": "  "}, "non-empty"),
    "codeowners-empty": (CodeownersEntry, {"pattern": "*", "owners": []}, "owners"),
    "autolink-no-num": (Autolink, {"key_prefix": "T-", "url_template": "https://x/t"}, "'<num>'"),
    "autolink-no-url": (Autolink, {"key_prefix": "T-"}, "set 'url_template'"),
    "squash-msg-no-title": (
        Settings,
        {"squash_merge_commit_message": "BLANK"},
        "squash_merge_commit_title",
    ),
    "merge-msg-no-title": (Settings, {"merge_commit_message": "BLANK"}, "merge_commit_title"),
    "private-and-visibility": (
        Settings,
        {"private": True, "visibility": "internal"},
        "set only one",
    ),
    "pages-no-build-type": (Pages, {}, "'build_type' is required"),
    "pages-legacy-no-src": (Pages, {"build_type": "legacy"}, "'source' is required"),
    "pages-workflow-src": (
        Pages,
        {"build_type": "workflow", "source": {"branch": "m"}},
        "must not",
    ),
    "pages-empty-branch": (PagesSource, {"branch": ""}, r"'source\.branch'"),
    "pages-blank-branch": (PagesSource, {"branch": "   "}, r"'source\.branch'"),
    "hook-absent-no-events": (
        Webhook,
        {"url": "https://h", "absent": True},
        r"must list.*\['\*'\]",
    ),
    "hook-empty-events": (Webhook, {"url": "https://h", "events": []}, "at least 1"),
    "hook-absent-empty": (
        Webhook,
        {"url": "https://h", "events": [], "absent": True},
        "at least 1",
    ),
}


@pytest.mark.parametrize(("model", "payload", "match"), _MODEL_ERRORS.values(), ids=_MODEL_ERRORS)
def test_model_validation_errors(
    model: type[BaseModel], payload: dict[str, Any], match: str
) -> None:
    """Invalid field values and cross-field combinations fail validation."""
    with pytest.raises(ValidationError, match=match):
        model.model_validate(payload)


def test_model_valid_edge_cases_and_normalization() -> None:
    """Valid model combinations and field normalizations succeed."""
    assert Label(name="bug", color="#FF00AA").color == "ff00aa"
    assert (
        ActionsConfig(allowed_actions="selected", selected_actions=SelectedActions()).enabled
        is None
    )
    assert ActionsConfig(artifact_and_log_retention_days=1).artifact_and_log_retention_days == 1
    assert Reviewer(type="User", login="octocat").login == "octocat"
    assert Reviewer(type="Team", slug="team").slug == "team"
    assert TeamAccess(slug="core_team.1").slug == "core_team.1"
    assert DeploymentBranchPolicy().protected_branches is False
    assert DeploymentBranchPolicy(protected_branches=True).protected_branches is True
    assert DeploymentBranchPolicy(custom_branch_policies=True, patterns=[]).patterns == []
    # Same pattern name with different types (tag vs branch) is distinct and allowed.
    policy = DeploymentBranchPolicy(
        custom_branch_policies=True,
        patterns=[
            DeploymentBranchPattern(name="release", type="tag"),
            DeploymentBranchPattern(name="release", type="branch"),
        ],
    )
    assert len(policy.patterns or []) == 2
    assert CodeownersEntry(pattern="*", owners=["@a"]).owners == ["@a"]
    assert Autolink(key_prefix="T-", url_template="https://example.com/<num>").is_alphanumeric
    assert Autolink(key_prefix="T-", absent=True).url_template is None
    assert Settings(squash_merge_commit_title="PR_TITLE").squash_merge_commit_message is None
    squash = Settings(squash_merge_commit_title="PR_TITLE", squash_merge_commit_message="BLANK")
    assert squash.private is None
    assert Settings(visibility="internal").visibility == "internal"
    assert Settings(private=True).private is True
    assert Pages(build_type="workflow").enabled is True
    assert Pages(enabled=False).build_type is None
    assert Pages(build_type="legacy", source=PagesSource(branch="gh-pages")).source is not None


@pytest.mark.parametrize("model", [Secret, Variable])
def test_absent_env_valued_needs_no_source_and_warns(model: type[Secret | Variable]) -> None:
    """``absent: true`` lifts the source rule and warns only when ignored fields are set."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert model(name="X", absent=True).absent

    kind = model.__name__.lower()
    expected = rf"{kind} 'X' has 'absent: true', so \['value', 'value_from_env'\] are ignored"
    with pytest.warns(UserWarning, match=expected):
        item = model(name="X", value="a", value_from_env="B", absent=True)
    assert (item.value, item.value_from_env) == (None, None)


def test_absent_warnings_for_webhook_ruleset_and_revalidation(tmp_path: Path) -> None:
    """Absent webhooks/rulesets strip ignored fields; revalidating models does not re-warn."""
    with pytest.warns(UserWarning, match=r"webhook 'https://e\.x/hook'.*\['secret_from_env'\] is"):
        hook = Webhook(
            url="https://e.x/hook", events=["push"], secret_from_env="HOOK_ENV", absent=True
        )
    assert hook.secret_from_env is None

    with pytest.warns(UserWarning, match=r"\['rules'\] is ignored"):
        ruleset = Ruleset.model_validate(
            {"name": "old", "absent": True, "rules": [{"type": "deletion"}]}
        )
    assert ruleset.rules == []

    path = _write(
        tmp_path,
        "repos: [o/r]\nsecrets:\n"
        "  - {name: OLD, value_from_env: OLD, absent: true}\n"
        "  - {name: GONE, absent: true}\n",
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        config = load_config(path)
        SharedConfig(secrets=config.secrets)

    expected = (
        "secret 'OLD' has 'absent: true', so ['value_from_env'] is ignored: it will only be "
        "deleted if it exists, never created or updated"
    )
    assert [str(w.message) for w in caught] == [expected]


@pytest.mark.parametrize("model", [Secret, Variable])
def test_secret_and_variable_resolve(
    monkeypatch: pytest.MonkeyPatch, model: type[Secret | Variable]
) -> None:
    """Secrets and variables resolve literals or non-empty env vars and reject missing/empty env."""
    assert model(name="X", value="abc").resolve() == "abc"
    monkeypatch.setenv("VAL_ENV", "fromenv")
    assert model(name="X", value_from_env="VAL_ENV").resolve() == "fromenv"

    monkeypatch.delenv("MISSING_ENV", raising=False)
    with pytest.raises(ConfigError, match="not set"):
        model(name="X", value_from_env="MISSING_ENV").resolve()

    monkeypatch.setenv("EMPTY_ENV", "")
    with pytest.raises(ConfigError, match="not set or is empty"):
        model(name="X", value_from_env="EMPTY_ENV").resolve()


def test_webhook_resolve_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Webhook secret resolves from env, returns None when unset, and rejects empty env."""
    assert Webhook(url="https://e.x").resolve_secret() is None
    monkeypatch.setenv("HOOK_SECRET", "s3cr3t")
    assert Webhook(url="https://e.x", secret_from_env="HOOK_SECRET").resolve_secret() == "s3cr3t"
    monkeypatch.setenv("EMPTY_HOOK", "")
    with pytest.raises(ConfigError, match="not set or is empty"):
        Webhook(url="https://e.x", secret_from_env="EMPTY_HOOK").resolve_secret()


# ---------------------------------------------------------------------------
# extends / merge semantics & duplicate detection
# ---------------------------------------------------------------------------


def test_extends_scalars_modes_and_topology(tmp_path: Path) -> None:
    """Extends merges scalars, modes, multi-base lists, nested chains, diamonds, and empty bases."""
    _write(tmp_path, "", name="empty.yml")
    assert load_config(_write(tmp_path, "extends: empty.yml\nrepos: [o/r]\n")).repos == ["o/r"]

    _write(
        tmp_path,
        "settings: {private: true, has_projects: true}\n"
        "collaborators_mode: authoritative\nteams_mode: authoritative\n",
        name="grand.yaml",
    )
    _write(
        tmp_path,
        "extends: grand.yaml\nsettings: {has_wiki: false}\n"
        "rulesets: [{name: main, enforcement: active}]\n",
        name="left.yaml",
    )
    _write(
        tmp_path,
        "extends: grand.yaml\nsettings: {has_issues: true}\n"
        "rulesets: [{name: main, enforcement: disabled}]\n",
        name="right.yaml",
    )
    child = _write(
        tmp_path,
        "extends: [left.yaml, right.yaml]\nrepos: [o/r]\n"
        "settings: {has_projects: false}\nteams_mode: add-only\n",
        name="child.yaml",
    )
    config = load_config(child)
    assert config.settings is not None
    assert (
        config.settings.private,
        config.settings.has_projects,
        config.settings.has_wiki,
        config.settings.has_issues,
    ) == (True, False, False, True)
    assert (config.collaborators_mode, config.teams_mode, config.deploy_keys_mode) == (
        "authoritative",
        "add-only",
        "add-only",
    )
    assert [(r.name, r.enforcement) for r in config.rulesets or []] == [("main", "disabled")]


def test_extends_keyed_list_merges(tmp_path: Path) -> None:
    """Keyed lists merge by their normalized identity, preserving order and appending new items."""
    _write(
        tmp_path,
        """\
rulesets: [{name: main, enforcement: active}, {name: tags, enforcement: active, target: tag}]
deploy_keys: [{title: old, key: "ssh-ed25519 AAA old@host", read_only: true}]
autolinks: [{key_prefix: "TICKET-", url_template: "https://old.example/<num>"}]
collaborators: [{username: alice, permission: admin}]
teams: [{slug: core, permission: admin}]
""",
        name="base.yml",
    )
    config = load_config(
        _write(
            tmp_path,
            """\
extends: base.yml
repos: [o/r]
rulesets: [{name: main, enforcement: evaluate}, {name: release, enforcement: active}]
deploy_keys:
  - {title: new, key: "ssh-ed25519 AAA new@host", read_only: false}
  - {title: deploy, key: "ssh-ed25519 BBB"}
autolinks: [{key_prefix: "TICKET-", url_template: "https://new.example/<num>"}]
collaborators: [{username: Alice, permission: pull}]
teams: [{slug: Core, permission: pull}]
""",
        )
    )
    assert [(r.name, r.enforcement) for r in config.rulesets or []] == [
        ("main", "evaluate"),
        ("tags", "active"),
        ("release", "active"),
    ]
    assert [(k.title, k.read_only) for k in config.deploy_keys or []] == [
        ("new", False),
        ("deploy", True),
    ]
    assert [a.url_template for a in config.autolinks or []] == ["https://new.example/<num>"]
    assert [(c.username, c.permission) for c in config.collaborators or []] == [("Alice", "pull")]
    assert [(t.slug, t.permission) for t in config.teams or []] == [("Core", "pull")]


def test_extends_environments_merge_field_by_field(tmp_path: Path) -> None:
    """Environments merge field by field, merging nested secrets/variables per item."""
    _write(
        tmp_path,
        """\
environments:
  - name: prod
    wait_timer: 5
    deployment_branch_policy: {protected_branches: true}
    secrets: [{name: OLD, absent: true}, {name: KEEP, value: k}]
    variables: [{name: REGION, value: us}]
""",
        name="base.yml",
    )
    merged = load_config(
        _write(
            tmp_path,
            """\
extends: base.yml
repos: [o/r]
environments:
  - name: prod
    prevent_self_review: true
    secrets: [{name: KEEP, absent: true}, {name: NEW, value: n}]
  - {name: staging, wait_timer: 10}
""",
            name="merged.yaml",
        )
    )
    assert [e.name for e in merged.environments or []] == ["prod", "staging"]
    prod = (merged.environments or [])[0]
    assert (prod.wait_timer, prod.prevent_self_review) == (5, True)
    assert [(s.name, s.absent) for s in prod.secrets or []] == [
        ("OLD", True),
        ("KEEP", True),
        ("NEW", False),
    ]
    assert [v.name for v in prod.variables or []] == ["REGION"]

    # Switching branch-policy mode across extends requires turning the inherited flag off.
    half = _write(
        tmp_path,
        "extends: base.yml\nrepos: [o/r]\nenvironments:\n"
        "  - name: prod\n"
        "    deployment_branch_policy: {custom_branch_policies: true, patterns: [{name: main}]}\n",
        name="half.yaml",
    )
    with pytest.raises(ConfigError, match="protected_branches"):
        load_config(half)

    full = _write(
        tmp_path,
        half.read_text(encoding="utf-8").replace(
            "{custom_branch_policies: true",
            "{protected_branches: false, custom_branch_policies: true",
        ),
        name="full.yaml",
    )
    [env] = load_config(full).environments or []
    assert env.deployment_branch_policy is not None
    assert env.deployment_branch_policy.custom_branch_policies


_ABSENT_LAYERS: dict[str, tuple[str, str, str, str | None]] = {
    "secrets-casefold": (
        "secrets",
        "{name: GIST_PAT, value_from_env: E}",
        "{name: gist_pat, absent: true}",
        "E",
    ),
    "webhooks": (
        "webhooks",
        "{url: https://h, secret_from_env: E}",
        "{url: https://h, events: [push], absent: true}",
        "E",
    ),
    "labels": ("labels", "{name: Bug, color: ffffff}", "{name: bug, absent: true}", None),
    "autolinks": (
        "autolinks",
        "{key_prefix: T-, url_template: 'https://x/<num>'}",
        "{key_prefix: T-, absent: true}",
        None,
    ),
    "rulesets": ("rulesets", "{name: main}", "{name: main, absent: true}", None),
}


@pytest.mark.parametrize(
    ("section", "present", "child_absent", "env_var"),
    _ABSENT_LAYERS.values(),
    ids=_ABSENT_LAYERS,
)
def test_extends_nearest_layer_wins_for_absent(
    tmp_path: Path, section: str, present: str, child_absent: str, env_var: str | None
) -> None:
    """A child can retire an inherited item or restore an inherited absent item."""
    _write(tmp_path, f"{section}: [{present}]\n", name="present.yaml")
    _write(tmp_path, f"{section}: [{child_absent}]\n", name="absent.yaml")

    retired = load_config(
        _write(
            tmp_path,
            f"extends: present.yaml\nrepos: [o/r]\n{section}: [{child_absent}]\n",
            name="retire.yaml",
        )
    )
    [item] = getattr(retired, section)
    assert item.absent
    assert retired.env_sources() == set()

    restored = load_config(
        _write(
            tmp_path,
            f"extends: absent.yaml\nrepos: [o/r]\n{section}: [{present}]\n",
            name="restore.yaml",
        )
    )
    [item] = getattr(restored, section)
    assert not item.absent
    assert restored.env_sources() == ({env_var} if env_var else set())


def test_extends_non_unique_section_allows_duplicates(tmp_path: Path) -> None:
    """A section that tolerates duplicates standalone (codeowners) also allows them via extends."""
    _write(tmp_path, "codeowners: [{pattern: base, owners: ['@a']}]\n", name="base.yml")
    owners = "codeowners: [{pattern: x, owners: ['@a']}, {pattern: x, owners: ['@b']}]\n"
    load_config(_write(tmp_path, f"repos: [o/r]\n{owners}", name="solo.yaml"))
    load_config(_write(tmp_path, f"extends: base.yml\nrepos: [o/r]\n{owners}"))


_EXTENDS_ERRORS: dict[str, tuple[dict[str, str], str]] = {
    "cycle": (
        {"a.yaml": "extends: b.yaml\nrepos: [o/r]\n", "b.yaml": "extends: a.yaml\n"},
        "circular extends",
    ),
    "missing": ({"a.yaml": "extends: nope.yaml\nrepos: [o/r]\n"}, "cannot read"),
    "bad-type": ({"a.yaml": "extends: 42\nrepos: [o/r]\n"}, "must be a string or list"),
    "unhashable-merge-key": (
        {
            "base.yml": "rulesets: [{name: [a, b], enforcement: active}]\n",
            "a.yaml": (
                "extends: base.yml\nrepos: [o/r]\n"
                "rulesets: [{name: [a, b], enforcement: disabled}]\n"
            ),
        },
        "invalid configuration",
    ),
}


@pytest.mark.parametrize(("files", "match"), _EXTENDS_ERRORS.values(), ids=_EXTENDS_ERRORS)
def test_extends_errors(tmp_path: Path, files: dict[str, str], match: str) -> None:
    """Broken extends chains and unhashable merge keys raise clean ConfigErrors."""
    for name, text in files.items():
        _write(tmp_path, text, name=name)
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path / "a.yaml")


def test_webhooks_events_overlap_and_extends(tmp_path: Path) -> None:
    """Webhooks share a URL when events are disjoint and merge by overlapping events."""
    disjoint = load_config(
        _write(
            tmp_path,
            "repos: [o/r]\nwebhooks:\n"
            "  - {url: https://h, events: [push]}\n  - {url: https://h, events: [issues]}\n",
            name="disjoint.yaml",
        )
    )
    assert [h.events for h in disjoint.webhooks or []] == [["push"], ["issues"]]

    # Malformed non-list events gets a schema error, not a duplicate error.
    malformed = _write(
        tmp_path,
        "repos: [o/r]\nwebhooks: [{url: https://h}, {url: https://h, events: issues}]\n",
        name="malformed.yaml",
    )
    with pytest.raises(ConfigError, match="valid list") as excinfo:
        load_config(malformed)
    assert "more than once" not in str(excinfo.value)

    # Extends replaces overlapping base hooks and preserves disjoint ones; '*' collapses both.
    _write(
        tmp_path,
        "webhooks: [{url: https://h, events: [push]}, {url: https://h, events: [issues]}]\n",
        name="base.yml",
    )
    merged = load_config(
        _write(
            tmp_path,
            "extends: base.yml\nrepos: [o/r]\n"
            "webhooks: [{url: https://h, events: [push, pull_request], active: false}]\n",
            name="merged.yaml",
        )
    )
    assert [(h.events, h.active) for h in merged.webhooks or []] == [
        (["push", "pull_request"], False),
        (["issues"], True),
    ]

    collapsed = load_config(
        _write(
            tmp_path,
            "extends: base.yml\nrepos: [o/r]\n"
            "webhooks: [{url: https://h, events: ['*'], active: false}]\n",
            name="collapsed.yaml",
        )
    )
    assert [(h.events, h.active) for h in collapsed.webhooks or []] == [(["*"], False)]


@pytest.mark.parametrize("second", ["[push, issues]", "['*']"], ids=["overlap", "wildcard"])
def test_webhooks_overlapping_events_rejected(tmp_path: Path, second: str) -> None:
    """Two webhooks on one URL with overlapping events are rejected."""
    path = _write(
        tmp_path,
        "repos: [o/r]\nwebhooks:\n"
        f"  - {{url: https://h, events: [push]}}\n  - {{url: https://h, events: {second}}}\n",
    )
    with pytest.raises(ConfigError, match="more than once with overlapping events"):
        load_config(path)


_WEBHOOK_RESTORE_CASES: dict[str, tuple[str, str, str | None]] = {
    "partial-from-wildcard": ('["*"]', "[push]", "restores only part"),
    "partial-from-list": ("[push, issues]", "[push]", "restores only part"),
    "full-via-wildcard": ("[push, issues]", '["*"]', None),
    "full-exact": ("[push, issues]", "[push, issues]", None),
    "full-superset": ("[push, issues]", "[push, issues, release]", None),
}


@pytest.mark.parametrize(
    ("absent_events", "child_events", "error_match"),
    _WEBHOOK_RESTORE_CASES.values(),
    ids=_WEBHOOK_RESTORE_CASES,
)
def test_extends_webhook_restore_of_inherited_absent(
    tmp_path: Path, absent_events: str, child_events: str, error_match: str | None
) -> None:
    """Restoring only part of an inherited absent webhook is rejected; full restore replaces it."""
    _write(
        tmp_path,
        f"webhooks: [{{url: https://h, events: {absent_events}, absent: true}}]\n",
        name="base.yml",
    )
    child = _write(
        tmp_path,
        "extends: base.yml\nrepos: [o/r]\n"
        f"webhooks: [{{url: https://h, events: {child_events}}}]\n",
    )
    if error_match is None:
        config = load_config(child)
        assert [hook.absent for hook in config.webhooks or []] == [False]
    else:
        with pytest.raises(ConfigError, match=error_match):
            load_config(child)


_DUPLICATE_CASES: dict[str, tuple[str, str]] = {
    "collaborators-case": (
        "collaborators: [{username: alice, permission: admin}, {username: Alice}]\n",
        "more than once",
    ),
    "teams-case": ("teams: [{slug: core, permission: admin}, {slug: Core}]\n", "more than once"),
    "deploy-keys-comment": (
        (
            "deploy_keys:\n"
            "  - {title: reader, key: ssh-ed25519 AAAA one}\n"
            "  - {title: writer, key: ssh-ed25519 AAAA two}\n"
        ),
        r"deploy_keys lists \['reader', 'writer'\]",
    ),
    "secrets-case": ("secrets: [{name: D, value: x}, {name: d, absent: true}]\n", "more than once"),
    "variables-case": ("variables: [{name: V, value: a}, {name: v, value: b}]\n", "more than once"),
    "webhooks": (
        "webhooks: [{url: https://h}, {url: https://h, events: [push], absent: true}]\n",
        "more than once",
    ),
    "labels-case": ("labels: [{name: Bug}, {name: bug, absent: true}]\n", "more than once"),
    "autolinks": (
        (
            "autolinks:\n"
            "  - {key_prefix: T-, url_template: 'https://x/<num>'}\n"
            "  - {key_prefix: T-, absent: true}\n"
        ),
        "more than once",
    ),
    "rulesets": ("rulesets: [{name: main}, {name: main, absent: true}]\n", "more than once"),
    "environments-case": ("environments: [{name: Prod}, {name: prod}]\n", "more than once"),
    "environment-secrets": (
        (
            "environments:\n  - name: prod\n"
            "    secrets: [{name: D, value: x}, {name: D, absent: true}]\n"
        ),
        "more than once",
    ),
}


@pytest.mark.parametrize(("entries", "match"), _DUPLICATE_CASES.values(), ids=_DUPLICATE_CASES)
def test_duplicate_entries_rejected_standalone_and_via_extends(
    tmp_path: Path, entries: str, match: str
) -> None:
    """Duplicate items in any unique section fail both standalone and inherited via extends."""
    with pytest.raises(ConfigError, match=match):
        load_config(_write(tmp_path, f"repos: [o/r]\n{entries}", name="solo.yaml"))

    _write(tmp_path, entries, name="base.yml")
    with pytest.raises(ConfigError, match=match):
        load_config(_write(tmp_path, "extends: base.yml\nrepos: [o/r]\n", name="child.yaml"))


_MERGE_DUP_CASES: dict[str, tuple[str, str, str]] = {
    "base-dup-with-child": (
        "secrets: [{name: D, value: x}, {name: D, absent: true}]\n",
        "secrets: [{name: Z, value: z}]\n",
        r"name \['D'\] listed more than once",
    ),
    "child-dup-on-merge": (
        "collaborators: [{username: zed, permission: pull}]\n",
        "collaborators: [{username: Alice, permission: pull}, {username: alice}]\n",
        "more than once",
    ),
    "base-team-dup-on-merge": (
        "teams: [{slug: Alpha, permission: pull}, {slug: alpha, permission: admin}]\n",
        "teams: [{slug: zed, permission: pull}]\n",
        "more than once",
    ),
}


@pytest.mark.parametrize(
    ("base", "child", "match"), _MERGE_DUP_CASES.values(), ids=_MERGE_DUP_CASES
)
def test_merge_does_not_collapse_duplicates(
    tmp_path: Path, base: str, child: str, match: str
) -> None:
    """Merging two lists must reject duplicates on either side instead of silently picking one."""
    _write(tmp_path, base, name="base.yml")
    with pytest.raises(ConfigError, match=match):
        load_config(_write(tmp_path, f"extends: base.yml\nrepos: [o/r]\n{child}"))


# ---------------------------------------------------------------------------
# Fleet loading & discovery
# ---------------------------------------------------------------------------


def test_load_fleet_and_helpers(tmp_path: Path) -> None:
    """Fleet discovery loads repo configs, skips bases/boards/non-YAML, and exposes helpers."""
    _write(tmp_path, "settings: {has_wiki: false}\n", name="base.yml")
    _write(
        tmp_path,
        "extends: base.yml\nrepos: [o/a]\n"
        "secrets: [{name: S, value_from_env: SECRET_ENV}]\n"
        "variables: [{name: V, value_from_env: VAR_ENV}]\n",
        name="a.yaml",
    )
    # Extending an applied file takes its settings, not its repos.
    _write(tmp_path, "extends: a.yaml\nrepos: [o/b]\n", name="b.yml")
    _write(tmp_path, _VALID_BOARD, name="projects.yml")
    _write(tmp_path, "repos: [o/ignored]\n", name="notes.txt")

    fleet = load_fleet(tmp_path)
    assert [(item.path.name, item.config.repos) for item in fleet] == [
        ("a.yaml", ["o/a"]),
        ("b.yml", ["o/b"]),
    ]
    assert fleet[0].config.settings is not None
    assert fleet[0].config.settings.has_wiki is False
    assert fleet[1].config.settings is not None
    assert fleet[1].config.settings.has_wiki is False

    assert fleet_repos(tmp_path) == ["o/a", "o/b"]
    assert fleet_repo_names(tmp_path) == ["a", "b"]
    assert fleet_env_sources(tmp_path) == {"SECRET_ENV", "VAR_ENV"}
    assert fleet_variable_env_sources(tmp_path) == {"VAR_ENV"}


_FLEET_ERRORS: dict[str, tuple[dict[str, str], str]] = {
    "empty-dir": ({}, "declares repos"),
    "only-bases": ({"base.yml": "settings: {has_wiki: false}\n"}, "declares repos"),
    "repo-in-two-files": (
        {"a.yml": "repos: [o/x]\n", "b.yml": "repos: [o/x]\n"},
        r"o/x is listed in both .*a\.yml and .*b\.yml",
    ),
    "repo-case-duplicate": (
        {"a.yml": "repos: [Owner/Repo]\n", "b.yml": "repos: [owner/repo]\n"},
        r"owner/repo is listed in both .*a\.yml and .*b\.yml",
    ),
    "repo-twice": ({"a.yml": "repos: [o/x, o/x]\n"}, r"o/x is listed twice in .*a\.yml"),
    "broken-yaml": ({"a.yml": "repos: [o/a]\n", "broken.yml": "repos: [o/b\n"}, r"broken\.yml"),
    "orphan-file": (
        {"a.yml": "repos: [o/a]\n", "new.yml": "repo: [o/b]\n"},
        r"new\.yml declares no repos:, no applied config",
    ),
    "inherits-without-repos": (
        {
            "fleet.yml": "repos: [o/a]\n",
            "hardening.yml": "extends: fleet.yml\nsettings: {has_wiki: false}\n",
        },
        r"hardening\.yml declares no repos:",
    ),
    "invalid-board": (
        {"a.yml": "repos: [o/a]\n", "projects.yml": _VALID_BOARD.replace("fields:", "fieldz:")},
        r"fieldz",
    ),
    "commented-repos": ({"a.yml": "repos: [o/a]\n", "b.yml": "repos:\n#  - o/b\n"}, r"b\.yml"),
}


@pytest.mark.parametrize(("files", "match"), _FLEET_ERRORS.values(), ids=_FLEET_ERRORS)
def test_load_fleet_errors(tmp_path: Path, files: dict[str, str], match: str) -> None:
    """Fleet loading rejects missing repos, duplicate repos, broken files, and orphans."""
    for name, text in files.items():
        _write(tmp_path, text, name=name)
    with pytest.raises(ConfigError, match=match):
        load_fleet(tmp_path)


def test_fleet_missing_dir_and_multi_owner_names(tmp_path: Path) -> None:
    """Missing config dirs and multi-owner fleets for bare names raise ConfigError."""
    with pytest.raises(ConfigError, match="cannot read config directory"):
        load_fleet(tmp_path / "nope")
    with pytest.raises(ConfigError, match="declares repos"):
        fleet_repos(tmp_path)

    _write(tmp_path, "repos: [alice/svc]\n", name="a.yml")
    _write(tmp_path, "repos: [bob/svc]\n", name="b.yml")
    with pytest.raises(ConfigError, match="single-owner fleet"):
        fleet_repo_names(tmp_path)


# ---------------------------------------------------------------------------
# Projects v2 board config
# ---------------------------------------------------------------------------


def test_projects_config_valid_and_labels(tmp_path: Path) -> None:
    """Number-addressed and title-addressed board configs load with expected defaults and labels."""
    by_num = load_projects_config(_write(tmp_path, _VALID_BOARD, name="num.yml"))
    assert (by_num.owner, by_num.owner_type, by_num.title, by_num.label) == (
        "nivintw",
        "user",
        None,
        "nivintw/#2",
    )
    assert [f.name for f in by_num.fields] == ["Status", "Target"]
    assert by_num.fields[0].options is not None
    assert by_num.fields[0].options[1].description == "Completed"

    by_title = load_projects_config(
        _write(
            tmp_path,
            "owner: nivintw\ntitle: ' Fleet Roadmap '\nfields: [{name: Target, data_type: date}]\n",
            name="title.yml",
        )
    )
    assert (by_title.number, by_title.title, by_title.label) == (
        None,
        "Fleet Roadmap",
        "nivintw/'Fleet Roadmap'",
    )


_PROJECTS_ERRORS: dict[str, tuple[type[BaseModel], dict[str, Any], str]] = {
    "blank-option": (ProjectFieldOption, {"name": "  "}, "option 'name'"),
    "blank-field": (ProjectField, {"name": "  ", "data_type": "date"}, "field 'name'"),
    "single-select-no-options": (
        ProjectField,
        {"name": "Status", "data_type": "single_select"},
        "non-empty 'options'",
    ),
    "non-single-select-with-options": (
        ProjectField,
        {"name": "T", "data_type": "date", "options": [{"name": "x"}]},
        "only valid",
    ),
    "duplicate-options": (
        ProjectField,
        {"name": "S", "data_type": "single_select", "options": [{"name": "A"}] * 2},
        "duplicate option",
    ),
    "bad-color": (
        ProjectField,
        {"name": "S", "data_type": "single_select", "options": [{"name": "A", "color": "MAUVE"}]},
        "color",
    ),
    "duplicate-fields": (
        ProjectsConfig,
        {"owner": "nivintw", "number": 2, "fields": _DATE_FIELD * 2},
        "duplicate field",
    ),
    "invalid-owner": (
        ProjectsConfig,
        {"owner": "not/valid", "number": 2, "fields": _DATE_FIELD},
        "not a valid GitHub owner",
    ),
    "neither-addr": (
        ProjectsConfig,
        {"owner": "nivintw", "fields": _DATE_FIELD},
        "exactly one of 'number'",
    ),
    "both-addrs": (
        ProjectsConfig,
        {"owner": "nivintw", "number": 2, "title": "R", "fields": _DATE_FIELD},
        "exactly one of 'number'",
    ),
    "blank-title": (
        ProjectsConfig,
        {"owner": "nivintw", "title": "  ", "fields": _DATE_FIELD},
        "'title' must be non-empty",
    ),
}


@pytest.mark.parametrize(
    ("model", "payload", "match"), _PROJECTS_ERRORS.values(), ids=_PROJECTS_ERRORS
)
def test_projects_config_validation_errors(
    model: type[BaseModel], payload: dict[str, Any], match: str
) -> None:
    """Invalid board, field, and option schemas raise ValidationError."""
    with pytest.raises(ValidationError, match=match):
        model.model_validate(payload)


def test_load_projects_config_errors(tmp_path: Path) -> None:
    """Missing files and schema errors surface as ConfigError."""
    with pytest.raises(ConfigError, match="cannot read config file"):
        load_projects_config(tmp_path / "nope.yaml")

    bad = _write(tmp_path, "owner: nivintw\nnumber: 2\nfields: []\n", name="bad.yml")
    with pytest.raises(ConfigError, match="invalid projects configuration"):
        load_projects_config(bad)


# ---------------------------------------------------------------------------
# Ruleset schema & API translation
# ---------------------------------------------------------------------------

_RULE_API_CASES: dict[str, tuple[str, dict[str, Any] | None, dict[str, Any] | None]] = {
    "simple": ("required_linear_history", None, None),
    "pattern-unnamed": (
        "branch_name_pattern",
        {"operator": "starts_with", "pattern": "rel/"},
        {"operator": "starts_with", "pattern": "rel/", "negate": False},
    ),
    "pattern-named": (
        "commit_message_pattern",
        {"operator": "regex", "pattern": "x", "name": "n"},
        {"operator": "regex", "pattern": "x", "name": "n", "negate": False},
    ),
    "update": ("update", None, {"update_allows_fetch_and_merge": False}),
    "pull-request": (
        "pull_request",
        {"required_approving_review_count": 2, "allowed_merge_methods": ["squash"]},
        {
            "required_approving_review_count": 2,
            "require_code_owner_review": False,
            "allowed_merge_methods": ["squash"],
        },
    ),
    "status-checks-coercion": (
        "required_status_checks",
        {"required_status_checks": ["ci", {"context": "lint", "integration_id": 7}]},
        {"required_status_checks": [{"context": "ci"}, {"context": "lint", "integration_id": 7}]},
    ),
    "required-deployments": (
        "required_deployments",
        {"required_deployment_environments": ["prod"]},
        {"required_deployment_environments": ["prod"]},
    ),
    "merge-queue": (
        "merge_queue",
        {"merge_method": "SQUASH"},
        {"merge_method": "SQUASH", "grouping_strategy": "ALLGREEN"},
    ),
    "file-path": (
        "file_path_restriction",
        {"restricted_file_paths": ["secrets/*"]},
        {"restricted_file_paths": ["secrets/*"]},
    ),
    "max-path-len": (
        "max_file_path_length",
        {"max_file_path_length": 200},
        {"max_file_path_length": 200},
    ),
    "file-ext": (
        "file_extension_restriction",
        {"restricted_file_extensions": [".exe"]},
        {"restricted_file_extensions": [".exe"]},
    ),
    "max-file-size": ("max_file_size", {"max_file_size": 100}, {"max_file_size": 100}),
    "workflows": (
        "workflows",
        {
            "workflows": [
                {"repository_id": 1, "path": "ci.yml"},
                {"repository_id": 2, "path": "r.yml", "ref": "refs/heads/main", "sha": "abc"},
            ]
        },
        {
            "workflows": [
                {"repository_id": 1, "path": "ci.yml"},
                {"repository_id": 2, "path": "r.yml", "ref": "refs/heads/main", "sha": "abc"},
            ]
        },
    ),
    "code-scanning": (
        "code_scanning",
        {"code_scanning_tools": [{"tool": "CodeQL"}]},
        {
            "code_scanning_tools": [
                {
                    "tool": "CodeQL",
                    "security_alerts_threshold": "high_or_higher",
                    "alerts_threshold": "errors",
                }
            ]
        },
    ),
    "copilot-review": (
        "copilot_code_review",
        {"review_on_push": True, "review_draft_pull_requests": True},
        {"review_on_push": True, "review_draft_pull_requests": True},
    ),
}


@pytest.mark.parametrize(
    ("rule_type", "params", "expected_params"),
    _RULE_API_CASES.values(),
    ids=_RULE_API_CASES,
)
def test_rule_to_api(
    rule_type: str, params: dict[str, Any] | None, expected_params: dict[str, Any] | None
) -> None:
    """Every rule variant validates via the Rule union and renders its API payload."""
    raw: dict[str, Any] = {"type": rule_type}
    if params is not None:
        raw["parameters"] = params
    rule = _RULE.validate_python(raw)
    body = rule.to_api()
    assert body["type"] == rule_type
    if expected_params is None:
        assert "parameters" not in body
    else:
        for key, value in expected_params.items():
            assert body["parameters"][key] == value
        if rule_type == "branch_name_pattern":
            assert "name" not in body["parameters"]
    if rule_type == "copilot_code_review":
        assert isinstance(rule, CopilotCodeReviewRule)


@pytest.mark.parametrize(
    "rule_type",
    [
        "update",
        "pull_request",
        "required_status_checks",
        "required_deployments",
        "merge_queue",
        "file_path_restriction",
        "file_extension_restriction",
        "workflows",
        "code_scanning",
        "copilot_code_review",
    ],
)
def test_rule_with_all_defaults_may_omit_parameters(rule_type: str) -> None:
    """Omitting ``parameters`` renders default parameters whenever every field has a default."""
    assert "parameters" in _RULE.validate_python({"type": rule_type}).to_api()


@pytest.mark.parametrize(
    ("rule_type", "field", "value"),
    [
        ("branch_name_pattern", "pattern", "rel/"),
        ("update", "update_allows_fetch_and_merge", True),
        ("pull_request", "required_approving_review_count", 1),
        ("required_status_checks", "required_status_checks", ["ci"]),
        ("required_deployments", "required_deployment_environments", ["prod"]),
        ("merge_queue", "merge_method", "SQUASH"),
        ("file_path_restriction", "restricted_file_paths", ["a"]),
        ("max_file_path_length", "max_file_path_length", 200),
        ("file_extension_restriction", "restricted_file_extensions", [".exe"]),
        ("max_file_size", "max_file_size", 100),
        ("workflows", "workflows", []),
        ("code_scanning", "code_scanning_tools", []),
        ("copilot_code_review", "review_on_push", True),
    ],
)
def test_flat_rule_field_rejected(rule_type: str, field: str, value: object) -> None:
    """A field outside ``parameters`` is a load error so it cannot be silently ignored."""
    with pytest.raises(ValidationError, match=field):
        _RULE.validate_python({"type": rule_type, field: value})


_RULE_ERRORS: dict[str, tuple[dict[str, Any], str]] = {
    "wrong-status-checks-key": (
        {"type": "required_status_checks", "parameters": {"required_checks": ["ci"]}},
        "required_checks",
    ),
    "non-list-status-checks": (
        {"type": "required_status_checks", "parameters": {"required_status_checks": "ci"}},
        "required_status_checks",
    ),
    "missing-pattern-params": ({"type": "branch_name_pattern"}, "parameters"),
    "missing-path-len-params": ({"type": "max_file_path_length"}, "parameters"),
    "missing-file-size-params": ({"type": "max_file_size"}, "parameters"),
    "extra-params": ({"type": "deletion", "parameters": {}}, "parameters"),
    "unknown-rule-type": ({"type": "made_up_rule"}, "made_up_rule"),
}


@pytest.mark.parametrize(("raw", "match"), _RULE_ERRORS.values(), ids=_RULE_ERRORS)
def test_rule_validation_errors(raw: dict[str, Any], match: str) -> None:
    """Missing/extra parameters, wrong parameter keys, and unknown rule types are rejected."""
    with pytest.raises(ValidationError, match=match):
        _RULE.validate_python(raw)


def test_bypass_actor_rendering_and_resolution() -> None:
    """Bypass actors render actor_id directly or resolve actor_slug via the supplied callback."""
    assert BypassActor(actor_type="OrganizationAdmin").to_api() == {
        "actor_type": "OrganizationAdmin",
        "bypass_mode": "always",
    }
    assert BypassActor(actor_type="OrganizationAdmin", actor_id=1).actor_id == 1
    assert BypassActor(actor_type="DeployKey").to_api() == {
        "actor_type": "DeployKey",
        "bypass_mode": "always",
    }
    assert BypassActor(actor_type="RepositoryRole", actor_slug="Security Team Lead").actor_slug == (
        "Security Team Lead"
    )

    def fail_resolver(_actor_type: str, _slug: str) -> int:  # pragma: no cover
        msg = "resolver must not be called for a literal actor_id"
        raise AssertionError(msg)

    assert BypassActor(actor_type="Team", actor_id=5, bypass_mode="pull_request").to_api(
        fail_resolver
    ) == {"actor_type": "Team", "bypass_mode": "pull_request", "actor_id": 5}

    calls: list[tuple[str, str]] = []

    def resolve(actor_type: str, slug: str) -> int:
        calls.append((actor_type, slug))
        return 42

    slug_actor = BypassActor(actor_type="Integration", actor_slug="my-ci-app")
    assert slug_actor.to_api(resolve) == {
        "actor_type": "Integration",
        "bypass_mode": "always",
        "actor_id": 42,
    }
    assert calls == [("Integration", "my-ci-app")]

    with pytest.raises(ValueError, match="needs a resolver"):
        slug_actor.to_api()


_BYPASS_ERRORS: dict[str, tuple[dict[str, Any], str]] = {
    "dk-id": ({"actor_type": "DeployKey", "actor_id": 5}, "'DeployKey'"),
    "dk-slug": ({"actor_type": "DeployKey", "actor_slug": "k"}, "'DeployKey'"),
    "org-admin-slug": (
        {"actor_type": "OrganizationAdmin", "actor_slug": "a"},
        "'OrganizationAdmin'",
    ),
    **{
        f"{a.lower()}-neither": ({"actor_type": a}, "requires exactly one")
        for a in ("Integration", "RepositoryRole", "Team")
    },
    **{
        f"{a.lower()}-both": (
            {"actor_type": a, "actor_id": 5, "actor_slug": "x"},
            "requires exactly one",
        )
        for a in ("Integration", "RepositoryRole", "Team")
    },
    "slug-empty": ({"actor_type": "Team", "actor_slug": ""}, "must not be empty"),
    "slug-blank": ({"actor_type": "Team", "actor_slug": "   "}, "must not be empty"),
    "slug-traversal": (
        {"actor_type": "Team", "actor_slug": "../other/teams/admins"},
        "must not contain",
    ),
    "slug-lf": ({"actor_type": "Team", "actor_slug": "a\nb"}, "must not contain"),
    "slug-cr": ({"actor_type": "Team", "actor_slug": "a\rb"}, "must not contain"),
    "slug-slash": ({"actor_type": "Team", "actor_slug": "org/team"}, "must not contain"),
    "slug-dot": ({"actor_type": "Team", "actor_slug": "."}, "must not be"),
    "slug-dotdot": ({"actor_type": "Team", "actor_slug": ".."}, "must not be"),
}


@pytest.mark.parametrize(("payload", "match"), _BYPASS_ERRORS.values(), ids=_BYPASS_ERRORS)
def test_bypass_actor_validation_errors(payload: dict[str, Any], match: str) -> None:
    """Invalid bypass-actor type/id/slug combinations and unsafe slugs are rejected."""
    with pytest.raises(ValidationError, match=match):
        BypassActor.model_validate(payload)


def test_ruleset_to_api_branch_and_push() -> None:
    """Branch and push rulesets render complete API bodies with target-appropriate conditions."""
    assert Conditions().to_api() == {"ref_name": {"include": [], "exclude": []}}

    branch = Ruleset.model_validate(
        {
            "name": "main",
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            "bypass_actors": [{"actor_type": "OrganizationAdmin"}],
            "rules": [{"type": "non_fast_forward"}],
        }
    )
    assert branch.to_api() == {
        "name": "main",
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [{"actor_type": "OrganizationAdmin", "bypass_mode": "always"}],
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [{"type": "non_fast_forward"}],
    }

    push = Ruleset.model_validate(
        {
            "name": "no-binaries",
            "target": "push",
            "rules": [
                {
                    "type": "file_extension_restriction",
                    "parameters": {"restricted_file_extensions": [".exe"]},
                }
            ],
        }
    )
    assert push.to_api() == {
        "name": "no-binaries",
        "target": "push",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {},
        "rules": [
            {
                "type": "file_extension_restriction",
                "parameters": {"restricted_file_extensions": [".exe"]},
            }
        ],
    }


_TARGET_ERRORS: dict[str, tuple[dict[str, Any], str]] = {
    "push-rule-on-branch": (
        {
            "name": "b",
            "target": "branch",
            "rules": [{"type": "max_file_size", "parameters": {"max_file_size": 100}}],
        },
        "require 'target: push'",
    ),
    "branch-rule-on-push": (
        {"name": "b", "target": "push", "rules": [{"type": "non_fast_forward"}]},
        "require a branch/tag target",
    ),
    "push-with-ref-name": (
        {
            "name": "b",
            "target": "push",
            "conditions": {"ref_name": {"include": ["~ALL"], "exclude": []}},
            "rules": [{"type": "max_file_size", "parameters": {"max_file_size": 100}}],
        },
        r"must not set 'conditions\.ref_name'",
    ),
}


@pytest.mark.parametrize(("payload", "match"), _TARGET_ERRORS.values(), ids=_TARGET_ERRORS)
def test_ruleset_target_partition_errors(payload: dict[str, Any], match: str) -> None:
    """Rulesets enforce the branch/tag vs push rule and condition partition at load."""
    with pytest.raises(ValidationError, match=match):
        Ruleset.model_validate(payload)
