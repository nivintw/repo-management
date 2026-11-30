# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for config loading, validation, and extends/merge."""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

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
    Reviewer,
    Secret,
    SelectedActions,
    Settings,
    SharedConfig,
    Variable,
    Webhook,
    load_config,
)
from repo_management.ruleset import Ruleset


def write(tmp_path: Path, text: str, name: str = "config.yaml") -> Path:
    """Write ``text`` to a temp file and return its path."""
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_load_minimal(tmp_path: Path) -> None:
    """A minimal config with just a repo list loads and validates."""
    config = load_config(write(tmp_path, "repos:\n  - owner/repo\n"))
    assert isinstance(config, Config)
    assert config.repos == ["owner/repo"]
    assert config.settings is None


def test_load_full(tmp_path: Path) -> None:
    """A config exercising every section validates into typed models."""
    path = write(
        tmp_path,
        """
repos:
  - owner/repo
  - owner/other
settings:
  description: hello
  topics: [a, b]
rulesets:
  - name: main protection
    enforcement: active
    conditions:
      ref_name: {include: ["~DEFAULT_BRANCH"], exclude: []}
    rules:
      - {type: pull_request, parameters: {required_approving_review_count: 1}}
      - {type: required_linear_history}
labels:
  - {name: bug, color: ff0000}
collaborators:
  - {username: alice, permission: admin}
webhooks:
  - {url: https://e.x/hook, events: [push]}
secrets:
  - {name: TOK, value: shhh}
""",
    )
    config = load_config(path)
    assert config.repos == ["owner/repo", "owner/other"]
    assert config.settings is not None
    assert config.rulesets is not None
    assert config.rulesets[0].rules[0].type == "pull_request"
    assert config.labels is not None
    assert config.labels[0].name == "bug"


def test_env_sources_unions_secret_variable_and_webhook_names(tmp_path: Path) -> None:
    """env_sources() returns every value_from_env / secret_from_env across all sections."""
    config = load_config(
        write(
            tmp_path,
            """
repos:
  - owner/repo
secrets:
  - {name: TOK, value_from_env: TOK_ENV}
  - {name: INLINE, value: literal}
variables:
  - {name: VAR, value_from_env: VAR_ENV}
webhooks:
  - {url: https://e.x/hook, secret_from_env: HOOK_ENV}
""",
        )
    )
    # Only env-backed values appear; the inline-valued secret contributes nothing.
    assert config.env_sources() == {"TOK_ENV", "VAR_ENV", "HOOK_ENV"}
    # variable_env_sources is the plan-side subset: variable value_from_env only (no secrets).
    assert config.variable_env_sources() == {"VAR_ENV"}


def test_env_sources_skip_absent_items(tmp_path: Path) -> None:
    """An ``absent`` item ignores its value fields, so it requires no env var."""
    with pytest.warns(UserWarning, match="absent: true"):
        config = load_config(
            write(
                tmp_path,
                """
repos:
  - owner/repo
secrets:
  - {name: TOK, value_from_env: TOK_ENV, absent: true}
variables:
  - {name: VAR, value_from_env: VAR_ENV, absent: true}
webhooks:
  - {url: https://e.x/hook, events: [push], secret_from_env: HOOK_ENV, absent: true}
""",
            )
        )
    assert config.env_sources() == set()
    assert config.variable_env_sources() == set()


def test_env_sources_empty_without_env_backed_values(tmp_path: Path) -> None:
    """A config whose values are all inline (or absent) has an empty env_sources set."""
    config = load_config(
        write(tmp_path, "repos:\n  - owner/repo\nsecrets:\n  - {name: T, value: x}\n")
    )
    assert config.env_sources() == set()


def test_repos_required(tmp_path: Path) -> None:
    """A config with no repos is rejected."""
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, "settings: {description: x}\n"))


def test_empty_repos_rejected(tmp_path: Path) -> None:
    """An empty repo list is rejected (min_length=1)."""
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, "repos: []\n"))


def test_bad_repo_name(tmp_path: Path) -> None:
    """A repo name not in owner/repo form is rejected."""
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, "repos:\n  - justname\n"))


def test_unknown_key_rejected(tmp_path: Path) -> None:
    """Unknown keys are rejected to catch config typos."""
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, "repos:\n  - owner/repo\nbogus: 1\n"))


def test_missing_file(tmp_path: Path) -> None:
    """A missing config file raises ConfigError."""
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "nope.yaml")


def test_invalid_yaml(tmp_path: Path) -> None:
    """Malformed YAML raises ConfigError."""
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(write(tmp_path, "repos: [unterminated\n"))


def test_non_mapping_root(tmp_path: Path) -> None:
    """A non-mapping YAML root raises ConfigError."""
    with pytest.raises(ConfigError, match="must be a mapping"):
        load_config(write(tmp_path, "- a\n- b\n"))


def test_non_utf8_file(tmp_path: Path) -> None:
    """A non-UTF-8 file raises ConfigError, not an uncaught UnicodeDecodeError."""
    path = tmp_path / "config.yaml"
    path.write_bytes(b"\xff\xfe repos: []")
    with pytest.raises(ConfigError, match="not valid UTF-8"):
        load_config(path)


def test_label_color_normalized() -> None:
    """Label color is lowercased and stripped of a leading '#'."""
    assert Label(name="bug", color="#FF00AA").color == "ff00aa"


def test_secret_requires_exactly_one_source() -> None:
    """A secret with neither or both value sources is rejected."""
    with pytest.raises(ValueError, match="exactly one"):
        Secret(name="X")
    with pytest.raises(ValueError, match="exactly one"):
        Secret(name="X", value="a", value_from_env="B")


@pytest.mark.parametrize("model", [Secret, Variable])
def test_absent_needs_no_source_and_ignores_others(model: type[Secret | Variable]) -> None:
    """``absent: true`` lifts the exactly-one-source rule; any value fields are just ignored."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # a bare `absent: true` ignores nothing, so no warning
        assert model(name="X", absent=True).absent
    kind = model.__name__.lower()
    expected = rf"{kind} 'X' has 'absent: true', so \['value', 'value_from_env'\] are ignored"
    with pytest.warns(UserWarning, match=expected):
        item = model(name="X", value="a", value_from_env="B", absent=True)
    assert (item.value, item.value_from_env) == (None, None)


def test_absent_warning_fires_once_per_entry_through_load(tmp_path: Path) -> None:
    """Revalidating a nested model mustn't mistake the cleared fields for user-set ones."""
    path = write(
        tmp_path,
        "repos: [o/r]\nsecrets:\n"
        "  - {name: OLD, value_from_env: OLD, absent: true}\n"
        "  - {name: GONE, absent: true}\n",
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        config = load_config(path)
        SharedConfig(secrets=config.secrets)  # revalidate the already-built entries

    expected = (
        "secret 'OLD' has 'absent: true', so ['value_from_env'] is ignored: it will only be "
        "deleted if it exists, never created or updated"
    )
    assert [str(w.message) for w in caught] == [expected]


def test_absent_webhook_drops_its_secret_source() -> None:
    """An absent webhook reads no env var: its ``secret_from_env`` is ignored, with a warning."""
    expected = r"webhook 'https://e.x/hook' has 'absent: true', so \['secret_from_env'\] is"
    with pytest.warns(UserWarning, match=expected):
        hook = Webhook(
            url="https://e.x/hook", events=["push"], secret_from_env="HOOK_ENV", absent=True
        )
    assert hook.secret_from_env is None


def test_secret_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    """A secret resolves from a literal or the environment."""
    assert Secret(name="X", value="abc").resolve() == "abc"
    monkeypatch.setenv("MY_SECRET", "fromenv")
    assert Secret(name="X", value_from_env="MY_SECRET").resolve() == "fromenv"


def test_secret_resolve_missing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing environment variable raises ConfigError."""
    monkeypatch.delenv("MISSING", raising=False)
    with pytest.raises(ConfigError, match="not set"):
        Secret(name="X", value_from_env="MISSING").resolve()


def test_secret_resolve_empty_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty environment variable is treated as unset (Actions expands unset secrets to '')."""
    monkeypatch.setenv("EMPTY", "")
    with pytest.raises(ConfigError, match="not set or is empty"):
        Secret(name="X", value_from_env="EMPTY").resolve()


def test_selected_actions_requires_selected_policy() -> None:
    """selected_actions is rejected unless allowed_actions is 'selected'."""
    with pytest.raises(ValueError, match="requires 'allowed_actions: selected'"):
        ActionsConfig(selected_actions=SelectedActions())
    with pytest.raises(ValueError, match="requires 'allowed_actions: selected'"):
        ActionsConfig(allowed_actions="all", selected_actions=SelectedActions())
    ActionsConfig(allowed_actions="selected", selected_actions=SelectedActions())


def test_retention_days_must_be_positive() -> None:
    """A non-positive artifact/log retention period is rejected at load, never sent to GitHub."""
    with pytest.raises(ValueError, match="greater than 0"):
        ActionsConfig(artifact_and_log_retention_days=0)
    ActionsConfig(artifact_and_log_retention_days=1)


def test_reviewer_requires_matching_identifier() -> None:
    """A User reviewer needs login (not slug); a Team reviewer needs slug (not login)."""
    with pytest.raises(ValueError, match="'User' reviewer requires 'login'"):
        Reviewer(type="User", slug="team")
    with pytest.raises(ValueError, match="'Team' reviewer requires 'slug'"):
        Reviewer(type="Team", login="octocat")
    Reviewer(type="User", login="octocat")
    Reviewer(type="Team", slug="team")


def test_reviewer_rejects_unsafe_identifier() -> None:
    """A login/slug outside GitHub's identifier charset is rejected.

    login/slug are interpolated directly into a raw REST path (managers/environments.py),
    so a value containing '/' or other path-breaking characters must be rejected at the
    config layer rather than reaching an API call.
    """
    with pytest.raises(ValueError, match="not a valid GitHub login"):
        Reviewer(type="Team", slug="../../repos/other-org/private")
    with pytest.raises(ValueError, match="not a valid GitHub login"):
        Reviewer(type="User", login="a/b")
    with pytest.raises(ValueError, match="not a valid GitHub login"):
        Reviewer(type="User", login="-leading-hyphen")


def test_deployment_branch_policy_rejects_both_true() -> None:
    """protected_branches and custom_branch_policies are mutually exclusive on GitHub's API."""
    with pytest.raises(ValueError, match="cannot both be true"):
        DeploymentBranchPolicy(protected_branches=True, custom_branch_policies=True)
    DeploymentBranchPolicy(protected_branches=True)
    DeploymentBranchPolicy(custom_branch_policies=True)
    DeploymentBranchPolicy()


def test_deployment_branch_policy_patterns_require_custom() -> None:
    """Declaring patterns requires custom_branch_policies: true (they are its mechanism)."""
    with pytest.raises(ValueError, match="requires 'custom_branch_policies: true'"):
        DeploymentBranchPolicy(patterns=[DeploymentBranchPattern(name="v*", type="tag")])
    # custom_branch_policies with patterns (including an authoritative-empty list) loads.
    DeploymentBranchPolicy(
        custom_branch_policies=True, patterns=[DeploymentBranchPattern(name="v*", type="tag")]
    )
    DeploymentBranchPolicy(custom_branch_policies=True, patterns=[])


def test_deployment_branch_policy_patterns_reject_duplicates() -> None:
    """Duplicate (name, type) patterns are rejected at load — they'd 422 as double CREATEs."""
    with pytest.raises(ValueError, match="duplicate"):
        DeploymentBranchPolicy(
            custom_branch_policies=True,
            patterns=[
                DeploymentBranchPattern(name="v*", type="tag"),
                DeploymentBranchPattern(name="v*", type="tag"),
            ],
        )
    # Same name, different type is a distinct pattern and is allowed.
    DeploymentBranchPolicy(
        custom_branch_policies=True,
        patterns=[
            DeploymentBranchPattern(name="release", type="tag"),
            DeploymentBranchPattern(name="release", type="branch"),
        ],
    )


def test_deployment_branch_pattern_name_non_empty() -> None:
    """A pattern name must be a non-empty string."""
    with pytest.raises(ValueError, match="non-empty"):
        DeploymentBranchPattern(name="  ")
    assert DeploymentBranchPattern(name="v*", type="tag").type == "tag"


def test_codeowners_entry_requires_owners() -> None:
    """A CODEOWNERS entry must name at least one owner."""
    with pytest.raises(ValueError, match="owners"):
        CodeownersEntry(pattern="*", owners=[])
    assert CodeownersEntry(pattern="*", owners=["@a"]).owners == ["@a"]


def test_autolink_requires_num_placeholder() -> None:
    """A url_template missing '<num>' would validate but never actually link anything.

    GitHub substitutes the reference number into '<num>' -- a template without it is
    accepted by the API but produces a non-functional autolink, so it's rejected here
    instead, at config-validation time.
    """
    with pytest.raises(ValueError, match="must contain the '<num>' placeholder"):
        Autolink(key_prefix="TICKET-", url_template="https://example.com/ticket")
    Autolink(key_prefix="TICKET-", url_template="https://example.com/TICKET-<num>")


def test_settings_requires_title_when_message_is_set() -> None:
    """GitHub rejects a *_message field without its *_title counterpart in the same PATCH.

    A title alone is fine (it just sets a preference for later); the reverse pairing isn't
    required.
    """
    with pytest.raises(ValueError, match="'squash_merge_commit_title' is required"):
        Settings(squash_merge_commit_message="BLANK")
    with pytest.raises(ValueError, match="'merge_commit_title' is required"):
        Settings(merge_commit_message="BLANK")
    Settings(squash_merge_commit_title="PR_TITLE")
    Settings(squash_merge_commit_title="PR_TITLE", squash_merge_commit_message="BLANK")


def test_pages_requires_build_type_when_enabled() -> None:
    """Pages requires build_type unless explicitly disabled."""
    with pytest.raises(ValueError, match="'build_type' is required"):
        Pages()
    Pages(build_type="workflow")
    Pages(enabled=False)


def test_pages_legacy_requires_source() -> None:
    """A legacy (classic-branch) build requires a source; GitHub 422s without one."""
    with pytest.raises(ValueError, match="'source' is required when 'build_type' is 'legacy'"):
        Pages(build_type="legacy")
    Pages(build_type="legacy", source=PagesSource(branch="gh-pages"))


def test_pages_workflow_forbids_source() -> None:
    """A workflow build must not carry a source; GitHub 422s when one is set."""
    with pytest.raises(
        ValueError, match="'source' must not be set when 'build_type' is 'workflow'"
    ):
        Pages(build_type="workflow", source=PagesSource(branch="main"))
    Pages(build_type="workflow")


def test_pages_source_branch_non_empty() -> None:
    """An empty or whitespace-only source branch is rejected at load."""
    with pytest.raises(ValueError, match=r"'source\.branch' must be a non-empty branch name"):
        PagesSource(branch="")
    with pytest.raises(ValueError, match=r"'source\.branch' must be a non-empty branch name"):
        PagesSource(branch="   ")
    assert PagesSource(branch="main").branch == "main"


def test_settings_visibility_xor_private() -> None:
    """'private' and 'visibility' are mutually exclusive; either alone (or neither) loads."""
    with pytest.raises(ValueError, match="set only one of 'private' or 'visibility'"):
        Settings(private=True, visibility="internal")
    assert Settings(visibility="internal").visibility == "internal"
    assert Settings(private=True).private is True
    assert Settings().visibility is None


def test_variable_requires_exactly_one_source() -> None:
    """A variable with neither or both value sources is rejected."""
    with pytest.raises(ValueError, match="exactly one"):
        Variable(name="X")
    with pytest.raises(ValueError, match="exactly one"):
        Variable(name="X", value="a", value_from_env="B")


def test_variable_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    """A variable resolves from a literal or the environment."""
    assert Variable(name="X", value="abc").resolve() == "abc"
    monkeypatch.setenv("MY_VAR", "fromenv")
    assert Variable(name="X", value_from_env="MY_VAR").resolve() == "fromenv"


def test_variable_resolve_empty_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A variable sourced from an empty env var is treated as unset (shared _require_env)."""
    monkeypatch.setenv("EMPTY", "")
    with pytest.raises(ConfigError, match="not set or is empty"):
        Variable(name="X", value_from_env="EMPTY").resolve()


def test_webhook_resolve_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """A webhook secret resolves from the environment, or None when unset."""
    assert Webhook(url="https://e.x").resolve_secret() is None
    monkeypatch.setenv("HOOK_SECRET", "s3cr3t")
    assert Webhook(url="https://e.x", secret_from_env="HOOK_SECRET").resolve_secret() == "s3cr3t"


def test_webhook_resolve_empty_secret_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A webhook secret sourced from an empty env var is treated as unset (shared _require_env)."""
    monkeypatch.setenv("EMPTY", "")
    with pytest.raises(ConfigError, match="not set or is empty"):
        Webhook(url="https://e.x", secret_from_env="EMPTY").resolve_secret()


# --- extends / merge ---------------------------------------------------------------


def test_extends_scalar_override_wins(tmp_path: Path) -> None:
    """An override file's scalar settings win over the base."""
    write(tmp_path, "settings:\n  private: true\n  has_wiki: true\n", name="base.yaml")
    override = write(
        tmp_path,
        "extends: base.yaml\nrepos: [o/r]\nsettings:\n  has_wiki: false\n",
    )
    config = load_config(override)
    assert config.settings is not None
    assert config.settings.private is True  # inherited
    assert config.settings.has_wiki is False  # overridden


def test_extends_lists_merge_by_key(tmp_path: Path) -> None:
    """Override list items replace same-key base items and append new ones."""
    write(
        tmp_path,
        """
rulesets:
  - {name: main, enforcement: active}
  - {name: tags, enforcement: active, target: tag}
""",
        name="base.yaml",
    )
    override = write(
        tmp_path,
        """
extends: base.yaml
repos: [o/r]
rulesets:
  - {name: main, enforcement: evaluate}
  - {name: release, enforcement: active}
""",
    )
    config = load_config(override)
    assert config.rulesets is not None
    by_name = {r.name: r for r in config.rulesets}
    assert by_name["main"].enforcement == "evaluate"  # replaced
    assert by_name["tags"].enforcement == "active"  # preserved
    assert "release" in by_name  # appended
    assert [r.name for r in config.rulesets] == ["main", "tags", "release"]


def test_extends_lists_merge_by_key_deploy_keys_and_autolinks(tmp_path: Path) -> None:
    """deploy_keys/autolinks merge by their own natural key, same as rulesets/labels."""
    write(
        tmp_path,
        """
deploy_keys:
  - {title: ci, key: "ssh-ed25519 AAA", read_only: true}
autolinks:
  - {key_prefix: "TICKET-", url_template: "https://old.example/<num>"}
""",
        name="base.yaml",
    )
    override = write(
        tmp_path,
        """
extends: base.yaml
repos: [o/r]
deploy_keys:
  - {title: ci, key: "ssh-ed25519 AAA", read_only: false}
  - {title: deploy, key: "ssh-ed25519 BBB"}
autolinks:
  - {key_prefix: "TICKET-", url_template: "https://new.example/<num>"}
""",
    )
    config = load_config(override)
    assert config.deploy_keys is not None
    by_key = {k.key: k for k in config.deploy_keys}
    assert by_key["ssh-ed25519 AAA"].read_only is False  # replaced
    assert "ssh-ed25519 BBB" in by_key  # appended
    assert config.autolinks is not None
    assert config.autolinks[0].url_template == "https://new.example/<num>"  # replaced


def test_extends_merge_deploy_keys_matches_by_normalized_key(tmp_path: Path) -> None:
    """deploy_keys merges by the same normalized identity DeployKeysManager diffs by.

    A base and override entry for the same key material but a different comment (or
    YAML-introduced trailing whitespace) must be treated as the *same* entry during the
    merge -- not as two, which would otherwise produce two desired deploy keys for one
    underlying live key.
    """
    write(
        tmp_path,
        'deploy_keys:\n  - {title: old, key: "ssh-ed25519 AAA old@host", read_only: true}\n',
        name="base.yaml",
    )
    override = write(
        tmp_path,
        """
extends: base.yaml
repos: [o/r]
deploy_keys:
  - {title: new, key: "ssh-ed25519 AAA new@host", read_only: false}
""",
    )
    config = load_config(override)
    assert config.deploy_keys is not None
    assert len(config.deploy_keys) == 1
    assert config.deploy_keys[0].title == "new"  # override wins, not appended alongside base


def test_extends_lists_merge_by_key_environments(tmp_path: Path) -> None:
    """Environments merges by name, same as every other keyed-list section."""
    write(tmp_path, "environments:\n  - {name: staging, wait_timer: 5}\n", name="base.yaml")
    override = write(
        tmp_path,
        """
extends: base.yaml
repos: [o/r]
environments:
  - {name: staging, wait_timer: 30}
  - {name: prod, wait_timer: 60}
""",
    )
    config = load_config(override)
    assert config.environments is not None
    by_name = {e.name: e for e in config.environments}
    assert by_name["staging"].wait_timer == 30  # replaced
    assert "prod" in by_name  # appended


def test_extends_list_of_bases(tmp_path: Path) -> None:
    """Extends accepts a list of bases merged in order."""
    write(tmp_path, "settings: {private: true}\n", name="a.yaml")
    write(tmp_path, "settings: {has_wiki: false}\n", name="b.yaml")
    override = write(tmp_path, "extends: [a.yaml, b.yaml]\nrepos: [o/r]\n")
    config = load_config(override)
    assert config.settings is not None
    assert config.settings.private is True
    assert config.settings.has_wiki is False


def test_extends_nested(tmp_path: Path) -> None:
    """A base may itself extend another base (recursive resolution)."""
    write(tmp_path, "settings: {private: true}\n", name="grand.yaml")
    write(tmp_path, "extends: grand.yaml\nsettings: {has_wiki: false}\n", name="base.yaml")
    override = write(tmp_path, "extends: base.yaml\nrepos: [o/r]\n")
    config = load_config(override)
    assert config.settings is not None
    assert config.settings.private is True
    assert config.settings.has_wiki is False


def test_extends_cycle_detected(tmp_path: Path) -> None:
    """A circular extends chain raises ConfigError instead of recursing forever."""
    write(tmp_path, "extends: b.yaml\nrepos: [o/r]\n", name="a.yaml")
    write(tmp_path, "extends: a.yaml\n", name="b.yaml")
    with pytest.raises(ConfigError, match="circular extends"):
        load_config(tmp_path / "a.yaml")


def test_extends_missing_base(tmp_path: Path) -> None:
    """A missing base file raises ConfigError."""
    override = write(tmp_path, "extends: nope.yaml\nrepos: [o/r]\n")
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(override)


def test_extends_bad_type(tmp_path: Path) -> None:
    """A non-string extends value raises ConfigError."""
    override = write(tmp_path, "extends: 42\nrepos: [o/r]\n")
    with pytest.raises(ConfigError, match="must be a string or list"):
        load_config(override)


def test_extends_empty_base(tmp_path: Path) -> None:
    """An empty base file resolves to an empty mapping and merges cleanly."""
    write(tmp_path, "", name="base.yaml")
    override = write(tmp_path, "extends: base.yaml\nrepos: [o/r]\n")
    config = load_config(override)
    assert config.repos == ["o/r"]


def test_extends_diamond(tmp_path: Path) -> None:
    """A shared base reached via two branches resolves once and merges cleanly."""
    write(tmp_path, "settings: {private: true}\n", name="grand.yaml")
    write(tmp_path, "extends: grand.yaml\nsettings: {has_wiki: false}\n", name="left.yaml")
    write(tmp_path, "extends: grand.yaml\nsettings: {has_issues: true}\n", name="right.yaml")
    override = write(tmp_path, "extends: [left.yaml, right.yaml]\nrepos: [o/r]\n")
    config = load_config(override)
    assert config.settings is not None
    assert config.settings.private is True  # from the shared grandparent
    assert config.settings.has_wiki is False  # from left
    assert config.settings.has_issues is True  # from right


def test_extends_multi_base_same_key_last_wins(tmp_path: Path) -> None:
    """When two bases set the same keyed-list item, the later base wins."""
    write(tmp_path, "rulesets: [{name: main, enforcement: active}]\n", name="a.yaml")
    write(tmp_path, "rulesets: [{name: main, enforcement: disabled}]\n", name="b.yaml")
    override = write(tmp_path, "extends: [a.yaml, b.yaml]\nrepos: [o/r]\n")
    config = load_config(override)
    assert config.rulesets is not None
    assert len(config.rulesets) == 1
    assert config.rulesets[0].enforcement == "disabled"  # b, merged after a


def test_extends_unhashable_merge_key_clean_error(tmp_path: Path) -> None:
    """A malformed (non-string) merge key fails schema validation, not with a TypeError."""
    write(tmp_path, "rulesets: [{name: [a, b], enforcement: active}]\n", name="base.yaml")
    override = write(
        tmp_path,
        "extends: base.yaml\nrepos: [o/r]\nrulesets: [{name: [a, b], enforcement: disabled}]\n",
    )
    with pytest.raises(ConfigError):
        load_config(override)


def test_section_modes_default_to_add_only(tmp_path: Path) -> None:
    """The three access-granting sections never remove anyone unless asked to."""
    config = load_config(write(tmp_path, "repos:\n  - o/r\n"))

    assert config.collaborators_mode == "add-only"
    assert config.teams_mode == "add-only"
    assert config.deploy_keys_mode == "add-only"


def test_section_mode_rejects_an_unknown_value(tmp_path: Path) -> None:
    """A typo'd mode is a load error, not a silent fallback to the permissive default.

    Getting this wrong the other way would be the dangerous direction: `authoritatve` quietly
    reading as add-only would leave an operator believing pruning is on when it isn't.
    """
    path = write(tmp_path, "repos:\n  - o/r\nteams_mode: authoritatve\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_section_mode_overrides_through_extends(tmp_path: Path) -> None:
    """A child can opt one section back into pruning without restating the others."""
    (tmp_path / "base.yaml").write_text(
        "repos:\n  - o/r\ncollaborators_mode: authoritative\nteams_mode: authoritative\n",
        encoding="utf-8",
    )
    child = write(tmp_path, "extends: base.yaml\nteams_mode: add-only\n", name="child.yaml")

    config = load_config(child)

    assert config.teams_mode == "add-only"  # the child's override wins...
    assert config.collaborators_mode == "authoritative"  # ...and leaves its sibling alone
    assert config.deploy_keys_mode == "add-only"  # untouched by either file


@pytest.mark.parametrize(("section", "key"), [("collaborators", "username"), ("teams", "slug")])
def test_extends_override_with_different_case_replaces_the_base_entry(
    tmp_path: Path, section: str, key: str
) -> None:
    """A case-variant override must replace the base entry, or both survive and fight."""
    write(tmp_path, f"{section}:\n  - {{{key}: alice, permission: admin}}\n", name="base.yaml")
    path = write(
        tmp_path,
        f"extends: base.yaml\nrepos: [o/r]\n{section}:\n  - {{{key}: Alice, permission: pull}}\n",
    )

    entries = getattr(load_config(path), section)

    assert [(getattr(entry, key), entry.permission) for entry in entries] == [("Alice", "pull")]


@pytest.mark.parametrize(("section", "key"), [("collaborators", "username"), ("teams", "slug")])
def test_case_insensitive_duplicate_access_entries_are_rejected(
    tmp_path: Path, section: str, key: str
) -> None:
    """Two entries for one principal would flip their permission on every apply."""
    path = write(
        tmp_path,
        f"repos: [o/r]\n{section}:\n"
        f"  - {{{key}: alice, permission: admin}}\n"
        f"  - {{{key}: Alice, permission: pull}}\n",
    )

    with pytest.raises(ConfigError, match="more than once"):
        load_config(path)


@pytest.mark.parametrize(("section", "key"), [("collaborators", "username"), ("teams", "slug")])
def test_case_duplicates_in_an_extending_config_are_rejected(
    tmp_path: Path, section: str, key: str
) -> None:
    """Merging keeps one entry per name, so it must not silently pick a winner among duplicates."""
    write(tmp_path, f"{section}:\n  - {{{key}: zed, permission: pull}}\n", name="base.yaml")
    path = write(
        tmp_path,
        f"extends: base.yaml\nrepos: [o/r]\n{section}:\n"
        f"  - {{{key}: Alice, permission: pull}}\n"
        f"  - {{{key}: alice, permission: admin}}\n",
    )

    with pytest.raises(ConfigError, match="more than once"):
        load_config(path)


@pytest.mark.parametrize(("section", "key"), [("collaborators", "username"), ("teams", "slug")])
def test_case_duplicates_in_a_base_config_are_rejected_when_merged(
    tmp_path: Path, section: str, key: str
) -> None:
    """A child declaring the section mustn't hide a duplicate pair in its base."""
    write(
        tmp_path,
        f"{section}:\n  - {{{key}: Alice, permission: pull}}\n"
        f"  - {{{key}: alice, permission: admin}}\n",
        name="base.yaml",
    )
    path = write(
        tmp_path,
        f"extends: base.yaml\nrepos: [o/r]\n{section}:\n  - {{{key}: zed, permission: pull}}\n",
    )

    with pytest.raises(ConfigError, match="more than once"):
        load_config(path)


_PER_ITEM_DUPLICATES = pytest.mark.parametrize(
    "entries",
    [
        "secrets:\n  - {name: D, value: x}\n  - {name: D, absent: true}\n",
        "variables:\n  - {name: V, value: a}\n  - {name: V, value: b}\n",
        "webhooks:\n  - {url: https://h}\n  - {url: https://h, events: [push], absent: true}\n",
        (
            "environments:\n  - name: prod\n    secrets:\n"
            "      - {name: D, value: x}\n      - {name: D, absent: true}\n"
        ),
        (
            "environments:\n"
            "  - {name: prod, secrets: [{name: D, value: x}]}\n"
            "  - {name: prod, secrets: [{name: D, absent: true}]}\n"
        ),
    ],
    ids=["secrets", "variables", "webhooks", "environment-secrets", "environments"],
)


@_PER_ITEM_DUPLICATES
def test_per_item_duplicates_are_rejected(tmp_path: Path, entries: str) -> None:
    """One item listed present and absent would be deleted and recreated on alternate applies."""
    path = write(tmp_path, f"repos: [o/r]\n{entries}")

    with pytest.raises(ConfigError, match="more than once"):
        load_config(path)


@_PER_ITEM_DUPLICATES
def test_per_item_duplicates_are_rejected_through_extends(tmp_path: Path, entries: str) -> None:
    """Merging keeps one entry per key, so a duplicate pair in a base must not collapse silently."""
    write(tmp_path, entries, name="base.yaml")
    path = write(tmp_path, "extends: base.yaml\nrepos: [o/r]\n")

    with pytest.raises(ConfigError, match="more than once"):
        load_config(path)


def test_merge_rejects_a_base_duplicate_the_child_section_would_collapse(tmp_path: Path) -> None:
    """With the child declaring the section too, the merge itself must catch the base's pair."""
    write(
        tmp_path,
        "secrets:\n  - {name: D, value: x}\n  - {name: D, absent: true}\n",
        name="base.yaml",
    )
    path = write(tmp_path, "extends: base.yaml\nrepos: [o/r]\nsecrets:\n  - {name: Z, value: z}\n")

    with pytest.raises(ConfigError, match=r"name \['D'\] listed more than once"):
        load_config(path)


def test_merge_only_rejects_duplicates_the_schema_rejects(tmp_path: Path) -> None:
    """A section that tolerates duplicates standalone mustn't start rejecting them via extends."""
    write(tmp_path, "codeowners:\n  - {pattern: base, owners: ['@a']}\n", name="base.yaml")
    owners = "codeowners:\n  - {pattern: x, owners: ['@a']}\n  - {pattern: x, owners: ['@b']}\n"

    load_config(write(tmp_path, f"repos: [o/r]\n{owners}", name="solo.yaml"))
    load_config(write(tmp_path, f"extends: base.yaml\nrepos: [o/r]\n{owners}"))


def test_deploy_keys_differing_only_by_comment_are_rejected(tmp_path: Path) -> None:
    """Both entries name one key, so each apply would swap its title and read_only."""
    path = write(
        tmp_path,
        "repos: [o/r]\ndeploy_keys:\n"
        "  - {title: reader, key: ssh-ed25519 AAAA one, read_only: true}\n"
        "  - {title: writer, key: ssh-ed25519 AAAA two, read_only: false}\n",
    )

    with pytest.raises(ConfigError, match=r"deploy_keys lists \['reader', 'writer'\]"):
        load_config(path)


@pytest.mark.parametrize(
    ("section", "present", "child_absent"),
    [
        ("secrets", "{name: X, value_from_env: E}", "{name: X, absent: true}"),
        (
            "webhooks",
            "{url: https://h, secret_from_env: E}",
            "{url: https://h, events: [push], absent: true}",
        ),
    ],
    ids=["secrets", "webhooks"],
)
def test_nearest_layer_wins_for_absent_in_both_directions(
    tmp_path: Path, section: str, present: str, child_absent: str
) -> None:
    """A child's entry replaces the base's for that key, whichever side carries ``absent``."""
    write(tmp_path, f"{section}:\n  - {present}\n", name="present.yaml")
    write(tmp_path, f"{section}:\n  - {child_absent}\n", name="absent.yaml")

    retired = load_config(
        write(
            tmp_path,
            f"extends: present.yaml\nrepos: [o/r]\n{section}:\n  - {child_absent}\n",
            name="retire.yaml",
        )
    )
    [item] = getattr(retired, section)
    assert item.absent
    assert retired.env_sources() == set()

    restored = load_config(
        write(
            tmp_path,
            f"extends: absent.yaml\nrepos: [o/r]\n{section}:\n  - {present}\n",
            name="restore.yaml",
        )
    )
    [item] = getattr(restored, section)
    assert not item.absent
    assert restored.env_sources() == {"E"}


def test_environments_merge_field_by_field_and_their_secrets_per_item(tmp_path: Path) -> None:
    """A child that redeclares an environment keeps the base's other settings and items."""
    write(
        tmp_path,
        "environments:\n"
        "  - name: prod\n"
        "    wait_timer: 5\n"
        "    secrets: [{name: OLD, absent: true}, {name: KEEP, value: k}]\n"
        "    variables: [{name: REGION, value: us}]\n",
        name="base.yaml",
    )
    path = write(
        tmp_path,
        "extends: base.yaml\nrepos: [o/r]\nenvironments:\n"
        "  - name: prod\n"
        "    prevent_self_review: true\n"
        "    secrets: [{name: KEEP, absent: true}, {name: NEW, value: n}]\n",
    )

    [env] = load_config(path).environments or []

    assert (env.wait_timer, env.prevent_self_review) == (5, True)
    assert [(s.name, s.absent) for s in env.secrets or []] == [
        ("OLD", True),
        ("KEEP", True),
        ("NEW", False),
    ]
    assert [v.name for v in env.variables or []] == ["REGION"]


@pytest.mark.parametrize(
    "entries",
    [
        "secrets:\n  - {name: TOKEN, value: x}\n  - {name: token, absent: true}\n",
        "variables:\n  - {name: REGION, value: a}\n  - {name: region, value: b}\n",
        "environments:\n  - {name: Prod}\n  - {name: prod}\n",
    ],
    ids=["secrets", "variables", "environments"],
)
def test_duplicates_differing_only_by_case_are_rejected(tmp_path: Path, entries: str) -> None:
    """GitHub matches these names case-insensitively, so the two entries name one item."""
    with pytest.raises(ConfigError, match="more than once"):
        load_config(write(tmp_path, f"repos: [o/r]\n{entries}"))


def test_child_absent_overrides_base_entry_of_different_case(tmp_path: Path) -> None:
    """``gist_pat`` in a child is the base's ``GIST_PAT``, so it replaces it rather than adding."""
    write(tmp_path, "secrets:\n  - {name: GIST_PAT, value_from_env: GIST_PAT}\n", name="base.yaml")
    path = write(
        tmp_path, "extends: base.yaml\nrepos: [o/r]\nsecrets:\n  - {name: gist_pat, absent: true}\n"
    )

    config = load_config(path)

    assert [(s.name, s.absent) for s in config.secrets or []] == [("gist_pat", True)]
    assert config.env_sources() == set()


def test_misspelt_key_next_to_absent_is_still_rejected() -> None:
    """Dropping ignored fields must not swallow a typo that ``extra="forbid"`` should catch."""
    with pytest.raises(ValueError, match="not_a_field"):
        Secret.model_validate({"name": "X", "absent": True, "not_a_field": "x"})


@pytest.mark.parametrize("raw", ['"true"', "1"])
def test_absent_must_be_a_real_boolean(tmp_path: Path, raw: str) -> None:
    """A coercible stand-in for true would skip the ignored-field handling, so it's rejected."""
    path = write(
        tmp_path, f"repos: [o/r]\nsecrets:\n  - {{name: X, value_from_env: E, absent: {raw}}}\n"
    )

    with pytest.raises(ConfigError, match="absent"):
        load_config(path)


def test_switching_branch_policy_mode_through_extends_needs_the_other_flag_off(
    tmp_path: Path,
) -> None:
    """Environments merge field by field, so a child switching modes turns the old one off."""
    write(
        tmp_path,
        "environments:\n  - {name: prod, deployment_branch_policy: {protected_branches: true}}\n",
        name="base.yaml",
    )
    switch = (
        "extends: base.yaml\nrepos: [o/r]\nenvironments:\n"
        "  - name: prod\n    deployment_branch_policy:\n"
        "      {custom_branch_policies: true, patterns: [{name: main}]}\n"
    )
    with pytest.raises(ConfigError, match="protected_branches"):
        load_config(write(tmp_path, switch, name="half.yaml"))

    explicit = switch.replace(
        "{custom_branch_policies: true", "{protected_branches: false, custom_branch_policies: true"
    )
    [env] = load_config(write(tmp_path, explicit, name="full.yaml")).environments or []
    assert env.deployment_branch_policy is not None
    assert env.deployment_branch_policy.custom_branch_policies


def test_env_sources_include_environment_scoped_values(tmp_path: Path) -> None:
    """Environment-scoped secrets and variables read env vars too, which workflows must export."""
    config = load_config(
        write(
            tmp_path,
            "repos: [o/r]\nenvironments:\n  - name: prod\n"
            "    secrets: [{name: TOK, value_from_env: ENV_TOK}, {name: OLD, absent: true}]\n"
            "    variables: [{name: REGION, value_from_env: ENV_REGION}]\n",
        )
    )

    assert config.env_sources() == {"ENV_TOK", "ENV_REGION"}
    assert config.variable_env_sources() == {"ENV_REGION"}


def test_webhooks_share_a_url_when_their_events_do_not_overlap(tmp_path: Path) -> None:
    """GitHub allows hooks on one URL with disjoint events, so the config allows them too."""
    config = load_config(
        write(
            tmp_path,
            "repos: [o/r]\nwebhooks:\n"
            "  - {url: https://h, events: [push]}\n  - {url: https://h, events: [issues]}\n",
        )
    )

    assert [hook.events for hook in config.webhooks or []] == [["push"], ["issues"]]


@pytest.mark.parametrize("second", ["[push, issues]", "['*']"])
def test_webhooks_on_one_url_with_overlapping_events_are_rejected(
    tmp_path: Path, second: str
) -> None:
    """Overlapping events on one URL would name the same hook twice (``*`` overlaps everything)."""
    path = write(
        tmp_path,
        f"repos: [o/r]\nwebhooks:\n  - {{url: https://h, events: [push]}}\n"
        f"  - {{url: https://h, events: {second}}}\n",
    )

    with pytest.raises(ConfigError, match="more than once with overlapping events"):
        load_config(path)


def test_absent_webhook_must_name_its_events(tmp_path: Path) -> None:
    """An absent webhook without events can't say which hook on its URL to delete."""
    path = write(tmp_path, "repos: [o/r]\nwebhooks:\n  - {url: https://h, absent: true}\n")

    with pytest.raises(ConfigError, match=r"must list the events.*\['\*'\]"):
        load_config(path)


@pytest.mark.parametrize("flag", ["", ", absent: true"])
def test_webhook_events_must_not_be_empty(tmp_path: Path, flag: str) -> None:
    """An entry with no events overlaps no hook, so it could neither match nor delete one."""
    path = write(tmp_path, f"repos: [o/r]\nwebhooks:\n  - {{url: https://h, events: []{flag}}}\n")

    with pytest.raises(ConfigError, match="at least 1 item"):
        load_config(path)


def test_malformed_webhook_events_get_the_schema_error(tmp_path: Path) -> None:
    """A non-list ``events`` is reported as a type error, not as a duplicate of a default entry."""
    path = write(
        tmp_path,
        "repos: [o/r]\nwebhooks:\n  - {url: https://h}\n  - {url: https://h, events: issues}\n",
    )

    with pytest.raises(ConfigError, match="valid list") as excinfo:
        load_config(path)
    assert "more than once" not in str(excinfo.value)


def test_extends_merges_webhooks_by_url_and_overlapping_events(tmp_path: Path) -> None:
    """A child hook replaces the base hook its events overlap and keeps a disjoint one."""
    write(
        tmp_path,
        "webhooks:\n  - {url: https://h, events: [push]}\n  - {url: https://h, events: [issues]}\n",
        name="base.yaml",
    )
    config = load_config(
        write(
            tmp_path,
            "extends: base.yaml\nrepos: [o/r]\n"
            "webhooks:\n  - {url: https://h, events: [push, pull_request], active: false}\n",
        )
    )

    assert [(hook.events, hook.active) for hook in config.webhooks or []] == [
        (["push", "pull_request"], False),
        (["issues"], True),
    ]


@pytest.mark.parametrize("absent_events", ['["*"]', "[push, issues]"])
def test_extends_rejects_restoring_part_of_an_inherited_absent(
    tmp_path: Path, absent_events: str
) -> None:
    """Deleting every listed hook and also keeping one of them is a contradiction, not a merge."""
    write(tmp_path, "webhooks:\n  - {url: https://h, events: [push]}\n", name="grand.yaml")
    write(
        tmp_path,
        f"extends: grand.yaml\nwebhooks:\n  - {{url: https://h, events: {absent_events}, "
        "absent: true}\n",
        name="parent.yaml",
    )
    child = write(
        tmp_path,
        "extends: parent.yaml\nrepos: [o/r]\nwebhooks:\n  - {url: https://h, events: [push]}\n",
    )

    with pytest.raises(ConfigError, match=r"restores only part of an inherited absent"):
        load_config(child)


@pytest.mark.parametrize("restored", ['["*"]', "[push, issues]", "[push, issues, release]"])
def test_extends_allows_restoring_all_of_an_inherited_absent(tmp_path: Path, restored: str) -> None:
    """A child whose events cover the inherited absent entry's replaces it whole."""
    write(
        tmp_path,
        "webhooks:\n  - {url: https://h, events: [push, issues], absent: true}\n",
        name="base.yaml",
    )
    config = load_config(
        write(
            tmp_path,
            "extends: base.yaml\nrepos: [o/r]\n"
            f"webhooks:\n  - {{url: https://h, events: {restored}}}\n",
        )
    )

    assert [hook.absent for hook in config.webhooks or []] == [False]


@pytest.mark.parametrize(
    ("section", "first", "second"),
    [
        ("labels", "{name: Bug}", "{name: bug, absent: true}"),
        (
            "autolinks",
            "{key_prefix: T-, url_template: 'https://x/<num>'}",
            "{key_prefix: T-, absent: true}",
        ),
        ("rulesets", "{name: main}", "{name: main, absent: true}"),
    ],
)
def test_per_item_sections_reject_an_item_listed_twice(
    tmp_path: Path, section: str, first: str, second: str
) -> None:
    """Present and absent entries for one item would undo each other on every apply."""
    path = write(tmp_path, f"repos: [o/r]\n{section}:\n  - {first}\n  - {second}\n")

    with pytest.raises(ConfigError, match="more than once"):
        load_config(path)


@pytest.mark.parametrize("section", ["labels", "autolinks", "rulesets"])
def test_per_item_sections_default_to_add_only(section: str) -> None:
    """Unlisted labels, autolinks and rulesets are left alone unless the mode says otherwise."""
    assert getattr(SharedConfig(), f"{section}_mode") == "add-only"


def test_absent_ruleset_ignores_its_other_fields() -> None:
    """An absent ruleset keeps only its name, warning about the fields it ignores."""
    with pytest.warns(UserWarning, match=r"\['rules'\] is ignored"):
        ruleset = Ruleset.model_validate(
            {"name": "old", "absent": True, "rules": [{"type": "deletion"}]}
        )

    assert ruleset.rules == []


@pytest.mark.parametrize(
    ("section", "present", "child_absent"),
    [
        ("labels", "{name: Bug, color: ffffff}", "{name: bug, absent: true}"),
        (
            "autolinks",
            "{key_prefix: T-, url_template: 'https://x/<num>'}",
            "{key_prefix: T-, absent: true}",
        ),
        ("rulesets", "{name: main}", "{name: main, absent: true}"),
    ],
    ids=["labels", "autolinks", "rulesets"],
)
def test_child_can_retire_an_inherited_item(
    tmp_path: Path, section: str, present: str, child_absent: str
) -> None:
    """A child's ``absent`` entry replaces the base's item with the same key."""
    write(tmp_path, f"{section}:\n  - {present}\n", name="base.yaml")

    config = load_config(
        write(tmp_path, f"extends: base.yaml\nrepos: [o/r]\n{section}:\n  - {child_absent}\n")
    )

    [item] = getattr(config, section)
    assert item.absent
