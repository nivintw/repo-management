# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the DeployKeysManager."""

from __future__ import annotations

import pytest
from conftest import FakeGitHub, make_repo

from repo_management.changes import WAVE_FOLLOW_UP, Action
from repo_management.config import DeployKey, SectionMode, SharedConfig
from repo_management.managers.deploy_keys import DeployKeysManager

_DRIFT = (
    ("title", "read_only"),
    [("new-name", True), ("old-name", False), ("new-name", False)],
)


def _key(title: str, key: str, *, read_only: bool = True, key_id: int = 1) -> dict[str, object]:
    return {"id": key_id, "title": title, "key": key, "read_only": read_only}


async def test_no_deploy_keys_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without a deploy_keys section yields no changes."""
    assert await DeployKeysManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []


async def test_new_deploy_key_creates_change(fake_gh: FakeGitHub) -> None:
    """A deploy key in config not present on repo yields one CREATE change."""
    fake_gh.on("GET", "/repos/org/repo/keys", [])
    fake_gh.on("POST", "/repos/org/repo/keys", {}, status=201)
    desired = SharedConfig(
        deploy_keys=[DeployKey(title="ci", key="ssh-ed25519 AAAA...", read_only=True)]
    )

    changes = await DeployKeysManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "deploy_key:ci"
    assert change.after == {"title": "ci", "read_only": True}
    await change.apply()
    assert fake_gh.calls_to("POST", "/repos/org/repo/keys")[0].json_body == {
        "title": "ci",
        "key": "ssh-ed25519 AAAA...",
        "read_only": True,
    }


async def test_create_strips_ambient_whitespace(fake_gh: FakeGitHub) -> None:
    """A YAML block scalar's trailing newline is stripped before the API call."""
    fake_gh.on("GET", "/repos/org/repo/keys", [])
    fake_gh.on("POST", "/repos/org/repo/keys", {}, status=201)
    desired = SharedConfig(
        deploy_keys=[DeployKey(title="ci", key="ssh-ed25519 AAAA... deploy@ci\n", read_only=True)]
    )

    changes = await DeployKeysManager().plan(fake_gh.client, make_repo(), desired)
    await changes[0].apply()
    assert fake_gh.calls_to("POST", "/repos/org/repo/keys")[0].json_body == {
        "title": "ci",
        "key": "ssh-ed25519 AAAA... deploy@ci",
        "read_only": True,
    }


async def test_existing_deploy_key_matches_exactly(fake_gh: FakeGitHub) -> None:
    """An existing deploy key that matches yields no change."""
    fake_gh.on("GET", "/repos/org/repo/keys", [_key("ci", "ssh-ed25519 AAAA...")])
    desired = SharedConfig(
        deploy_keys=[DeployKey(title="ci", key="ssh-ed25519 AAAA...", read_only=True)]
    )
    assert await DeployKeysManager().plan(fake_gh.client, make_repo(), desired) == []


@pytest.mark.parametrize("mode", ["add-only", "authoritative"])
async def test_matching_ignores_trailing_comment(fake_gh: FakeGitHub, mode: SectionMode) -> None:
    """A key differing only by an ssh-keygen comment is not spuriously recreated."""
    fake_gh.on("GET", "/repos/org/repo/keys", [_key("ci", "ssh-ed25519 AAAA...")])
    desired = SharedConfig(
        deploy_keys=[DeployKey(title="ci", key="ssh-ed25519 AAAA... deploy@ci", read_only=True)],
        deploy_keys_mode=mode,
    )
    assert await DeployKeysManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_unlisted_deploy_key_is_left_alone_by_default(fake_gh: FakeGitHub) -> None:
    """deploy_keys_mode defaults to add-only: unlisted keys are not deleted."""
    fake_gh.on("GET", "/repos/org/repo/keys", [_key("stale", "ssh-ed25519 STALE...")])
    desired = SharedConfig(
        deploy_keys=[DeployKey(title="ci", key="ssh-ed25519 AAAA...", read_only=True)]
    )
    changes = await DeployKeysManager().plan(fake_gh.client, make_repo(), desired)
    assert {c.target: c.action for c in changes} == {"deploy_key:ci": Action.CREATE}


async def test_unlisted_deploy_key_is_deleted_when_authoritative(fake_gh: FakeGitHub) -> None:
    """deploy_keys_mode=authoritative prunes unlisted keys."""
    fake_gh.on("GET", "/repos/org/repo/keys", [_key("stale", "ssh-ed25519 STALE...", key_id=5)])
    fake_gh.on("DELETE", "/repos/org/repo/keys/5", None, status=204)
    desired = SharedConfig(
        deploy_keys=[DeployKey(title="ci", key="ssh-ed25519 AAAA...", read_only=True)],
        deploy_keys_mode="authoritative",
    )

    changes = await DeployKeysManager().plan(fake_gh.client, make_repo(), desired)

    assert {c.target: c.action for c in changes} == {
        "deploy_key:ci": Action.CREATE,
        "deploy_key:stale": Action.DELETE,
    }
    delete = next(c for c in changes if c.action is Action.DELETE)
    await delete.apply()
    assert len(fake_gh.calls_to("DELETE", "/repos/org/repo/keys/5")) == 1


@pytest.mark.parametrize("mode", ["add-only", "authoritative"])
@pytest.mark.parametrize(*_DRIFT)
async def test_listed_key_still_delete_recreates(
    fake_gh: FakeGitHub, mode: SectionMode, title: str, *, read_only: bool
) -> None:
    """Title/read_only drift on a listed key emits DELETE (wave 0) + CREATE (WAVE_FOLLOW_UP)."""
    fake_gh.on("GET", "/repos/org/repo/keys", [_key("old-name", "ssh-ed25519 AAAA...", key_id=8)])
    fake_gh.on("DELETE", "/repos/org/repo/keys/8", None, status=204)
    fake_gh.on("POST", "/repos/org/repo/keys", {}, status=201)
    desired = SharedConfig(
        deploy_keys=[DeployKey(title=title, key="ssh-ed25519 AAAA...", read_only=read_only)],
        deploy_keys_mode=mode,
    )

    changes = await DeployKeysManager().plan(fake_gh.client, make_repo(), desired)

    assert [(c.action, c.target, c.wave) for c in changes] == [
        (Action.DELETE, "deploy_key:old-name", 0),
        (Action.CREATE, f"deploy_key:{title}", WAVE_FOLLOW_UP),
    ]
    await changes[0].apply()
    await changes[1].apply()
    assert len(fake_gh.calls_to("DELETE", "/repos/org/repo/keys/8")) == 1
    assert fake_gh.calls_to("POST", "/repos/org/repo/keys")[0].json_body == {
        "title": title,
        "key": "ssh-ed25519 AAAA...",
        "read_only": read_only,
    }
