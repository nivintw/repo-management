# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the Actions permissions manager."""

from __future__ import annotations

from conftest import FakeGitHub, make_repo

from repo_management.changes import Action
from repo_management.config import (
    ActionsConfig,
    ForkPrWorkflowsPrivateRepos,
    SelectedActions,
    SharedConfig,
)
from repo_management.managers.actions import ActionsManager

_BASE = "/repos/org/repo/actions/permissions"


async def test_no_actions_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without an actions section yields no changes."""
    assert await ActionsManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []
    assert fake_gh.calls == []


async def test_unset_endpoints_are_never_fetched(fake_gh: FakeGitHub) -> None:
    """Only endpoints with at least one declared field are fetched."""
    fake_gh.on(
        "GET",
        f"{_BASE}/workflow",
        {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": True},
    )
    desired = SharedConfig(actions=ActionsConfig(can_approve_pull_request_reviews=True))

    assert await ActionsManager().plan(fake_gh.client, make_repo(), desired) == []
    assert [c.path for c in fake_gh.calls] == [f"{_BASE}/workflow"]


async def test_permissions_change_preserves_unmanaged_fields(fake_gh: FakeGitHub) -> None:
    """Differing permissions fields PUT while writing back unmanaged live fields."""
    fake_gh.on(
        "GET", _BASE, {"enabled": True, "allowed_actions": "all", "sha_pinning_required": False}
    )
    fake_gh.on("PUT", _BASE, None, status=204)
    desired = SharedConfig(
        actions=ActionsConfig(allowed_actions="selected", sha_pinning_required=True)
    )

    changes = await ActionsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    assert changes[0].target == "permissions"
    assert changes[0].before == {"allowed_actions": "all", "sha_pinning_required": False}
    assert changes[0].after == {"allowed_actions": "selected", "sha_pinning_required": True}
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", _BASE)[0].json_body == {
        "enabled": True,
        "allowed_actions": "selected",
        "sha_pinning_required": True,
    }


async def test_workflow_permissions_write_back_omits_missing_key(fake_gh: FakeGitHub) -> None:
    """An unmanaged field the GET omits is dropped from PUT rather than sent as null."""
    fake_gh.on("GET", f"{_BASE}/workflow", {"can_approve_pull_request_reviews": False})
    fake_gh.on("PUT", f"{_BASE}/workflow", None, status=204)
    desired = SharedConfig(actions=ActionsConfig(can_approve_pull_request_reviews=True))

    changes = await ActionsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    assert changes[0].target == "workflow permissions"
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", f"{_BASE}/workflow")[0].json_body == {
        "can_approve_pull_request_reviews": True
    }


async def test_selected_actions_change_and_in_sync(fake_gh: FakeGitHub) -> None:
    """selected_actions PUTs full body on drift and returns empty when in sync."""
    fake_gh.on("GET", _BASE, {"enabled": True, "allowed_actions": "selected"})
    fake_gh.on(
        "GET",
        f"{_BASE}/selected-actions",
        {"github_owned_allowed": True, "verified_allowed": False, "patterns_allowed": []},
    )
    fake_gh.on("PUT", f"{_BASE}/selected-actions", None, status=204)

    desired = SharedConfig(
        actions=ActionsConfig(
            allowed_actions="selected",
            selected_actions=SelectedActions(verified_allowed=True, patterns_allowed=["a/b@*"]),
        )
    )
    changes = await ActionsManager().plan(fake_gh.client, make_repo(), desired)
    assert len(changes) == 1
    assert changes[0].target == "selected actions"
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", f"{_BASE}/selected-actions")[0].json_body == {
        "github_owned_allowed": True,
        "verified_allowed": True,
        "patterns_allowed": ["a/b@*"],
    }

    in_sync = SharedConfig(
        actions=ActionsConfig(allowed_actions="selected", selected_actions=SelectedActions())
    )
    assert await ActionsManager().plan(fake_gh.client, make_repo(), in_sync) == []


async def test_all_seven_actions_endpoints_reconciled(fake_gh: FakeGitHub) -> None:
    """All seven Actions endpoints are diffed concurrently and emit PUT changes."""
    endpoints = {
        _BASE: {"enabled": False, "allowed_actions": "all", "sha_pinning_required": False},
        f"{_BASE}/selected-actions": {
            "github_owned_allowed": False,
            "verified_allowed": False,
            "patterns_allowed": [],
        },
        f"{_BASE}/workflow": {
            "default_workflow_permissions": "write",
            "can_approve_pull_request_reviews": False,
        },
        f"{_BASE}/access": {"access_level": "none"},
        f"{_BASE}/artifact-and-log-retention": {"days": 90},
        f"{_BASE}/fork-pr-contributor-approval": {"approval_policy": "first_time_contributors"},
        f"{_BASE}/fork-pr-workflows-private-repos": {
            "run_workflows_from_fork_pull_requests": False,
            "send_write_tokens_to_workflows": False,
            "send_secrets_and_variables": False,
        },
    }
    for url, body in endpoints.items():
        fake_gh.on("GET", url, body)
        fake_gh.on("PUT", url, None, status=204)

    desired = SharedConfig(
        actions=ActionsConfig(
            enabled=True,
            allowed_actions="selected",
            sha_pinning_required=True,
            selected_actions=SelectedActions(github_owned_allowed=True),
            default_workflow_permissions="read",
            can_approve_pull_request_reviews=True,
            access_level="organization",
            artifact_and_log_retention_days=30,
            fork_pr_contributor_approval="all_external_contributors",
            fork_pr_workflows_private_repos=ForkPrWorkflowsPrivateRepos(
                run_workflows_from_fork_pull_requests=True,
                send_write_tokens_to_workflows=True,
                send_secrets_and_variables=False,
            ),
        )
    )

    changes = await ActionsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 7
    assert all(c.action is Action.UPDATE for c in changes)
    for change in changes:
        await change.apply()
    for url in endpoints:
        assert len(fake_gh.calls_to("PUT", url)) == 1
