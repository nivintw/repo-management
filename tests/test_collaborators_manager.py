# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the collaborators manager."""

from __future__ import annotations

import pytest
from conftest import FakeGitHub, make_repo

from repo_management.changes import Action
from repo_management.config import Collaborator, Permission, SectionMode, SharedConfig
from repo_management.managers.collaborators import CollaboratorsManager

_URL = "/repos/org/repo/collaborators"


def _collab(login: str, role_name: str) -> dict[str, object]:
    return {"login": login, "role_name": role_name}


def _register_user(fake_gh: FakeGitHub, login: str, role_name: str | None) -> None:
    """Stub GET /collaborators/{login} (204/404) and /permission for a point lookup."""
    if role_name is None:
        fake_gh.on("GET", f"{_URL}/{login}", {"message": "Not Found"}, status=404)
        return
    fake_gh.on("GET", f"{_URL}/{login}", None, status=204)
    fake_gh.on("GET", f"{_URL}/{login}/permission", {"role_name": role_name})


async def test_no_collaborators_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without collaborators yields no changes."""
    assert await CollaboratorsManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []
    assert fake_gh.calls == []


async def test_new_collaborator_produces_create(fake_gh: FakeGitHub) -> None:
    """A non-collaborator yields a CREATE that PUTs /collaborators/{username}."""
    _register_user(fake_gh, "alice", None)
    fake_gh.on("PUT", f"{_URL}/alice", {}, status=201)
    desired = SharedConfig(collaborators=[Collaborator(username="alice", permission="push")])

    changes = await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "collaborator:alice"
    assert (change.before, change.after) == (None, "push")
    await change.apply()
    assert fake_gh.calls_to("PUT", f"{_URL}/alice")[0].json_body == {"permission": "push"}


@pytest.mark.parametrize("permission", ["pull", "push"])
async def test_non_collaborator_is_created(fake_gh: FakeGitHub, permission: Permission) -> None:
    """Someone returning 404 on collaborator membership is always planned as CREATE."""
    _register_user(fake_gh, "alice", None)
    desired = SharedConfig(collaborators=[Collaborator(username="alice", permission=permission)])

    changes = await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired)
    assert [(c.action, c.before, c.after) for c in changes] == [(Action.CREATE, None, permission)]


async def test_existing_write_and_desired_push_produces_no_change(fake_gh: FakeGitHub) -> None:
    """An existing 'write' role with desired 'push' yields no change."""
    _register_user(fake_gh, "alice", "write")
    desired = SharedConfig(collaborators=[Collaborator(username="alice", permission="push")])
    assert await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_existing_read_and_desired_push_produces_update(fake_gh: FakeGitHub) -> None:
    """An existing 'read' role with desired 'push' yields one update change."""
    _register_user(fake_gh, "alice", "read")
    fake_gh.on("PUT", f"{_URL}/alice", {})
    desired = SharedConfig(collaborators=[Collaborator(username="alice", permission="push")])

    changes = await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    assert changes[0].action is Action.UPDATE
    assert (changes[0].before, changes[0].after) == ("pull", "push")
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", f"{_URL}/alice")[0].json_body == {"permission": "push"}


async def test_existing_admin_and_desired_admin_produces_no_change(fake_gh: FakeGitHub) -> None:
    """An existing 'admin' role with desired 'admin' yields no change."""
    _register_user(fake_gh, "alice", "admin")
    desired = SharedConfig(collaborators=[Collaborator(username="alice", permission="admin")])
    assert await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_maintain_converges(fake_gh: FakeGitHub) -> None:
    """'maintain' converges via role_name."""
    _register_user(fake_gh, "alice", "maintain")
    desired = SharedConfig(collaborators=[Collaborator(username="alice", permission="maintain")])
    assert await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_existing_triage_and_desired_maintain_produces_update(fake_gh: FakeGitHub) -> None:
    """'triage' -> 'maintain' yields one UPDATE."""
    _register_user(fake_gh, "alice", "triage")
    fake_gh.on("PUT", f"{_URL}/alice", {})
    desired = SharedConfig(collaborators=[Collaborator(username="alice", permission="maintain")])

    changes = await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired)
    assert (changes[0].before, changes[0].after) == ("triage", "maintain")
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", f"{_URL}/alice")[0].json_body == {"permission": "maintain"}


async def test_unlisted_direct_collaborator_is_left_alone_by_default(
    fake_gh: FakeGitHub,
) -> None:
    """add-only uses point lookups and never paginates /collaborators."""
    _register_user(fake_gh, "alice", "write")
    desired = SharedConfig(collaborators=[Collaborator(username="alice", permission="push")])

    assert await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired) == []
    assert fake_gh.calls_to("GET", _URL) == []


async def test_unlisted_direct_collaborator_is_removed_when_authoritative(
    fake_gh: FakeGitHub,
) -> None:
    """Authoritative mode lists direct collaborators once and removes unlisted ones."""
    fake_gh.on(
        "GET",
        _URL,
        [_collab("alice", "write"), _collab("mallory", "write")],
        params={"affiliation": "direct"},
    )
    fake_gh.on("DELETE", f"{_URL}/mallory", None, status=204)
    desired = SharedConfig(
        collaborators=[Collaborator(username="alice", permission="push")],
        collaborators_mode="authoritative",
    )

    changes = await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    assert changes[0].action is Action.DELETE
    assert changes[0].target == "collaborator:mallory"
    # alice was found in direct_users — no redundant point lookup or affiliation=all call.
    assert len(fake_gh.calls_to("GET", _URL)) == 1
    assert fake_gh.calls_to("GET", f"{_URL}/alice") == []
    await changes[0].apply()
    assert len(fake_gh.calls_to("DELETE", f"{_URL}/mallory")) == 1


@pytest.mark.parametrize("mode", ["add-only", "authoritative"])
async def test_listed_collaborator_is_downgraded(fake_gh: FakeGitHub, mode: SectionMode) -> None:
    """A listed collaborator escalated to admin is downgraded in both modes."""
    _register_user(fake_gh, "alice", "admin")
    fake_gh.on("GET", _URL, [_collab("alice", "admin")], params={"affiliation": "direct"})
    fake_gh.on("PUT", f"{_URL}/alice", {})
    desired = SharedConfig(
        collaborators=[Collaborator(username="alice", permission="pull")],
        collaborators_mode=mode,
    )

    changes = await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    assert (changes[0].action, changes[0].before, changes[0].after) == (
        Action.UPDATE,
        "admin",
        "pull",
    )
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", f"{_URL}/alice")[0].json_body == {"permission": "pull"}


async def test_authoritative_reuses_direct_roles_and_checks_non_direct_concurrently(
    fake_gh: FakeGitHub,
) -> None:
    """Direct collaborators skip point lookups; non-direct declared users fall back to lookup."""
    fake_gh.on(
        "GET",
        _URL,
        [
            {"login": "bob", "permissions": {"push": True, "pull": True}},
            _collab("charlie", "read"),
        ],
        params={"affiliation": "direct"},
    )
    _register_user(fake_gh, "alice", None)
    _register_user(fake_gh, "dave", "admin")
    desired = SharedConfig(
        collaborators=[
            Collaborator(username="alice", permission="push"),
            Collaborator(username="bob", permission="push"),
            Collaborator(username="charlie", permission="push"),
            Collaborator(username="dave", permission="admin"),
        ],
        collaborators_mode="authoritative",
    )

    changes = await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(fake_gh.calls_to("GET", _URL)) == 1
    assert fake_gh.calls_to("GET", f"{_URL}/bob") == []
    assert fake_gh.calls_to("GET", f"{_URL}/charlie") == []
    change_alice, change_charlie = sorted(changes, key=lambda c: c.target)
    assert (change_alice.action, change_alice.target) == (Action.CREATE, "collaborator:alice")
    assert (change_charlie.action, change_charlie.before, change_charlie.after) == (
        Action.UPDATE,
        "pull",
        "push",
    )


@pytest.mark.parametrize(("listed", "live"), [("Alice", "alice"), ("alice", "Alice")])
async def test_listed_collaborator_with_different_case_is_not_removed(
    fake_gh: FakeGitHub, listed: str, live: str
) -> None:
    """GitHub logins are case-insensitive, so casing never causes churn or removal."""
    fake_gh.on("GET", _URL, [_collab(live, "write")], params={"affiliation": "direct"})
    desired = SharedConfig(
        collaborators=[Collaborator(username=listed, permission="push")],
        collaborators_mode="authoritative",
    )
    assert await CollaboratorsManager().plan(fake_gh.client, make_repo(), desired) == []
