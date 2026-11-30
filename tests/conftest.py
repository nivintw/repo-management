# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Shared pytest fixtures and helpers for the test suite."""

from __future__ import annotations

import itertools
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

if TYPE_CHECKING:
    from datetime import datetime


@pytest.fixture(autouse=True)
def _hermetic_source_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite independent of ambient CI env.

    GitHub Actions sets ``GITHUB_REPOSITORY``, which would make the reconciler's source-secret
    lookup fire against a mock client. Clear it so tests only exercise that path when they set
    it deliberately.
    """
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)


@pytest.fixture
def repo() -> MagicMock:
    """Return a mock standing in for a PyGithub ``Repository``.

    ``get_collaborators`` defaults to empty so an authoritative-mode prune pass has nothing to
    remove unless a test populates it.
    """
    mock = MagicMock(name="Repository")
    mock.get_collaborators.return_value = []
    return mock


def make_user(login: str) -> MagicMock:
    """Build a mock PyGithub ``NamedUser`` exposing only its login."""
    user = MagicMock(name=f"NamedUser({login})")
    user.login = login
    return user


def make_label(name: str, color: str, description: str | None) -> MagicMock:
    """Build a mock PyGithub label with the given attributes."""
    label = MagicMock(name=f"Label({name})")
    label.name = name
    label.color = color
    label.description = description
    return label


def make_autolink(
    key_prefix: str, url_template: str, *, is_alphanumeric: bool = True, autolink_id: int = 1
) -> MagicMock:
    """Build a mock PyGithub autolink with the given attributes."""
    autolink = MagicMock(name=f"Autolink({key_prefix})")
    autolink.id = autolink_id
    autolink.key_prefix = key_prefix
    autolink.url_template = url_template
    autolink.is_alphanumeric = is_alphanumeric
    return autolink


_HOOK_IDS = itertools.count(1)


def make_hook(
    url: str,
    events: list[str],
    *,
    active: bool,
    content_type: str = "json",
    insecure_ssl: str = "0",
    hook_id: int | None = None,
) -> MagicMock:
    """Build a mock PyGithub webhook with the given config (and a unique id unless given)."""
    hook = MagicMock(name=f"Hook({url})")
    hook.id = next(_HOOK_IDS) if hook_id is None else hook_id
    hook.events = events
    hook.active = active
    hook.config = {"url": url, "content_type": content_type, "insecure_ssl": insecure_ssl}
    return hook


def make_secret(name: str, updated_at: datetime | None = None) -> MagicMock:
    """Build a mock PyGithub secret exposing its name and last-updated time."""
    secret = MagicMock(name=f"Secret({name})")
    secret.name = name
    secret.updated_at = updated_at
    return secret


def make_variable(name: str, value: str) -> MagicMock:
    """Build a mock PyGithub variable exposing its name and (readable) value."""
    variable = MagicMock(name=f"Variable({name})")
    variable.name = name
    variable.value = value
    return variable


def make_deploy_key(title: str, key: str, *, read_only: bool = True) -> MagicMock:
    """Build a mock PyGithub ``RepositoryKey`` with the given attributes."""
    deploy_key = MagicMock(name=f"RepositoryKey({title})")
    deploy_key.title = title
    deploy_key.key = key
    deploy_key.read_only = read_only
    return deploy_key


def make_rule(rule_type: str, **attrs: object) -> MagicMock:
    """Build a mock environment protection rule of ``rule_type``."""
    rule = MagicMock(name=f"ProtectionRule({rule_type})")
    rule.type = rule_type
    for key, value in attrs.items():
        setattr(rule, key, value)
    return rule


def make_environment(
    name: str,
    *,
    wait_timer: int | None = None,
    reviewers: list[MagicMock] | None = None,
    prevent_self_review: bool | None = None,
    branch_policy: dict[str, bool] | None = None,
) -> MagicMock:
    """Build a mock PyGithub environment with the given protection rules and no secrets."""
    env = MagicMock(name=f"Environment({name})")
    env.name = name
    rules = []
    if wait_timer is not None:
        rules.append(make_rule("wait_timer", wait_timer=wait_timer))
    if reviewers is not None or prevent_self_review is not None:
        rules.append(
            make_rule(
                "required_reviewers",
                prevent_self_review=prevent_self_review or False,
                reviewers=reviewers or [],
            )
        )
    env.protection_rules = rules
    if branch_policy is not None:
        policy = MagicMock(name="BranchPolicy")
        policy.protected_branches = branch_policy["protected_branches"]
        policy.custom_branch_policies = branch_policy["custom_branch_policies"]
        env.deployment_branch_policy = policy
    else:
        env.deployment_branch_policy = None
    env.get_secrets.return_value = []
    env.get_variables.return_value = []
    return env
