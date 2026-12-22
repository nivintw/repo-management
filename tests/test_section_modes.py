# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""How a mode and an empty or omitted section interact, across the access-granting managers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from conftest import FakeGitHub, make_repo

from repo_management.changes import Action
from repo_management.config import SharedConfig
from repo_management.managers.collaborators import CollaboratorsManager
from repo_management.managers.deploy_keys import DeployKeysManager
from repo_management.managers.teams import TeamsManager

if TYPE_CHECKING:
    from collections.abc import Callable


def _setup_collaborator(fake: FakeGitHub) -> None:
    fake.on(
        "GET",
        "/repos/org/repo/collaborators",
        [{"login": "Rogue", "role_name": "push"}],
        params={"affiliation": "direct"},
    )
    fake.on(
        "GET",
        "/repos/org/repo/collaborators",
        [{"login": "Rogue", "role_name": "push"}],
        params={"affiliation": "all"},
    )


def _setup_team(fake: FakeGitHub) -> None:
    fake.on(
        "GET",
        "/repos/org/repo/teams",
        [{"slug": "Rogue", "permissions": {"push": True}}],
    )


def _setup_deploy_key(fake: FakeGitHub) -> None:
    fake.on(
        "GET",
        "/repos/org/repo/keys",
        [{"id": 1, "title": "Rogue", "key": "ssh-ed25519 ROGUE", "read_only": True}],
    )


_SECTIONS = pytest.mark.parametrize(
    ("section", "manager", "setup", "target"),
    [
        ("collaborators", CollaboratorsManager, _setup_collaborator, "collaborator:Rogue"),
        ("teams", TeamsManager, _setup_team, "team:Rogue"),
        ("deploy_keys", DeployKeysManager, _setup_deploy_key, "deploy_key:Rogue"),
    ],
    ids=["collaborators", "teams", "deploy_keys"],
)


@_SECTIONS
async def test_mode_without_section_is_unmanaged(
    section: str, manager: type[Any], setup: Callable[[FakeGitHub], None], target: str
) -> None:
    """An omitted section outranks its mode, even though modes merge through extends separately."""
    del target
    fake = FakeGitHub()
    setup(fake)
    desired = SharedConfig.model_validate({f"{section}_mode": "authoritative"})

    assert await manager().plan(fake.client, make_repo(), desired) == []


@_SECTIONS
async def test_empty_section_is_a_noop_under_add_only(
    section: str, manager: type[Any], setup: Callable[[FakeGitHub], None], target: str
) -> None:
    """An empty section removed everything in 1.x, and removes nothing now."""
    del target
    fake = FakeGitHub()
    setup(fake)
    desired = SharedConfig.model_validate({section: []})

    assert await manager().plan(fake.client, make_repo(), desired) == []


@_SECTIONS
async def test_empty_section_removes_everything_when_authoritative(
    section: str, manager: type[Any], setup: Callable[[FakeGitHub], None], target: str
) -> None:
    """An empty authoritative section is the way to remove everyone, and must keep working."""
    fake = FakeGitHub()
    setup(fake)
    desired = SharedConfig.model_validate({section: [], f"{section}_mode": "authoritative"})

    changes = await manager().plan(fake.client, make_repo(), desired)

    assert [(change.action, change.target) for change in changes] == [(Action.DELETE, target)]
