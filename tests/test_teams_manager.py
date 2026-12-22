# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the team-grants manager."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import FakeGitHub, make_repo
from pydantic import ValidationError

from repo_management.changes import Action
from repo_management.config import ConfigError, SectionMode, SharedConfig, TeamAccess
from repo_management.managers.teams import TeamsManager, _role

_URL = "/repos/acme/widget/teams"


def _team(slug: str, permission: str) -> dict[str, Any]:
    order = ["pull", "triage", "push", "maintain", "admin"]
    perms = {role: order.index(role) <= order.index(permission) for role in order}
    return {"slug": slug, "permission": permission, "permissions": perms}


async def test_no_teams_is_noop(fake_gh: FakeGitHub) -> None:
    """A config without a teams section yields no changes."""
    assert await TeamsManager().plan(fake_gh.client, make_repo("acme/widget"), SharedConfig()) == []
    assert fake_gh.calls == []


async def test_teams_on_non_org_repo_raises(fake_gh: FakeGitHub) -> None:
    """Teams are org-scoped: declaring them on a personal-account repo is a config error."""
    repo = make_repo("alice/widget", is_org=False)
    desired = SharedConfig(teams=[TeamAccess(slug="sre", permission="push")])
    with pytest.raises(ConfigError, match="org-owned"):
        await TeamsManager().plan(fake_gh.client, repo, desired)


async def test_new_team_grant_is_created(fake_gh: FakeGitHub) -> None:
    """A team with no current access yields a CREATE that PUTs the org-scoped grant."""
    fake_gh.on("GET", _URL, [])
    fake_gh.on("PUT", "/orgs/acme/teams/sre/repos/acme/widget", None, status=204)
    desired = SharedConfig(teams=[TeamAccess(slug="sre", permission="admin")])

    changes = await TeamsManager().plan(fake_gh.client, make_repo("acme/widget"), desired)

    assert len(changes) == 1
    assert (changes[0].action, changes[0].target, changes[0].before, changes[0].after) == (
        Action.CREATE,
        "team:sre",
        None,
        "admin",
    )
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", "/orgs/acme/teams/sre/repos/acme/widget")[0].json_body == {
        "permission": "admin"
    }


async def test_matching_grant_is_noop(fake_gh: FakeGitHub) -> None:
    """A team already at the desired permission yields no change."""
    fake_gh.on("GET", _URL, [_team("sre", "push")])
    desired = SharedConfig(teams=[TeamAccess(slug="sre", permission="push")])
    assert await TeamsManager().plan(fake_gh.client, make_repo("acme/widget"), desired) == []


async def test_differing_grant_is_updated(fake_gh: FakeGitHub) -> None:
    """A team at a different permission yields an UPDATE."""
    fake_gh.on("GET", _URL, [_team("sre", "pull")])
    fake_gh.on("PUT", "/orgs/acme/teams/sre/repos/acme/widget", None, status=204)
    desired = SharedConfig(teams=[TeamAccess(slug="sre", permission="maintain")])

    changes = await TeamsManager().plan(fake_gh.client, make_repo("acme/widget"), desired)

    assert (changes[0].action, changes[0].before, changes[0].after) == (
        Action.UPDATE,
        "pull",
        "maintain",
    )
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", "/orgs/acme/teams/sre/repos/acme/widget")[0].json_body == {
        "permission": "maintain"
    }


async def test_unlisted_team_is_left_alone_by_default(fake_gh: FakeGitHub) -> None:
    """teams_mode defaults to add-only: unlisted grants are left untouched."""
    fake_gh.on("GET", _URL, [_team("sre", "push"), _team("legacy", "admin")])
    desired = SharedConfig(teams=[TeamAccess(slug="sre", permission="push")])
    assert await TeamsManager().plan(fake_gh.client, make_repo("acme/widget"), desired) == []


async def test_unlisted_team_is_revoked_when_authoritative(fake_gh: FakeGitHub) -> None:
    """teams_mode=authoritative revokes unlisted team grants."""
    fake_gh.on("GET", _URL, [_team("sre", "push"), _team("legacy", "admin")])
    fake_gh.on("DELETE", "/orgs/acme/teams/legacy/repos/acme/widget", None, status=204)
    desired = SharedConfig(
        teams=[TeamAccess(slug="sre", permission="push")], teams_mode="authoritative"
    )

    changes = await TeamsManager().plan(fake_gh.client, make_repo("acme/widget"), desired)

    assert [(c.action, c.target) for c in changes] == [(Action.DELETE, "team:legacy")]
    await changes[0].apply()
    assert len(fake_gh.calls_to("DELETE", "/orgs/acme/teams/legacy/repos/acme/widget")) == 1


@pytest.mark.parametrize("mode", ["add-only", "authoritative"])
async def test_listed_team_is_repermissioned(fake_gh: FakeGitHub, mode: SectionMode) -> None:
    """A listed team escalated to admin is brought back to push in both modes."""
    fake_gh.on("GET", _URL, [_team("sre", "admin")])
    desired = SharedConfig(teams=[TeamAccess(slug="sre", permission="push")], teams_mode=mode)

    changes = await TeamsManager().plan(fake_gh.client, make_repo("acme/widget"), desired)
    assert [(c.action, c.before, c.after) for c in changes] == [(Action.UPDATE, "admin", "push")]


async def test_list_paginates_via_link_header(fake_gh: FakeGitHub) -> None:
    """Teams pagination walks Link rel=next so repos with >100 grants see every team."""
    page1 = [_team(f"t{i}", "pull") for i in range(100)]
    fake_gh.on(
        "GET",
        _URL,
        page1,
        headers={"Link": f'<https://api.github.com{_URL}?page=2>; rel="next"'},
        once=True,
    )
    fake_gh.on("GET", _URL, [_team("t100", "pull")], once=True)

    changes = await TeamsManager().plan(
        fake_gh.client,
        make_repo("acme/widget"),
        SharedConfig(teams=[TeamAccess(slug="t100", permission="admin")]),
    )
    assert len(changes) == 1
    assert (changes[0].action, changes[0].before, changes[0].after) == (
        Action.UPDATE,
        "pull",
        "admin",
    )


def test_role_falls_back_to_legacy_permission() -> None:
    """When permissions is absent, the legacy scalar permission is used."""
    assert _role({"slug": "x", "permission": "push"}) == "push"
    assert _role({"slug": "x"}) == "pull"
    assert _role({"slug": "x", "permissions": {"admin": True, "push": True}}) == "admin"


@pytest.mark.parametrize("mode", ["add-only", "authoritative"])
@pytest.mark.parametrize(("listed", "live"), [("Platform", "platform"), ("platform", "Platform")])
async def test_listed_team_with_different_case_is_in_sync(
    fake_gh: FakeGitHub, mode: SectionMode, listed: str, live: str
) -> None:
    """Team slugs match case-insensitively."""
    fake_gh.on("GET", _URL, [_team(live, "push")])
    desired = SharedConfig(teams=[TeamAccess(slug=listed, permission="push")], teams_mode=mode)
    assert await TeamsManager().plan(fake_gh.client, make_repo("acme/widget"), desired) == []


@pytest.mark.parametrize(
    "slug", ["../../repos/o/other/collaborators/evil?", "..", "a/b", "a b", ""]
)
def test_team_slug_that_could_redirect_the_request_is_rejected(slug: str) -> None:
    """A path-escaping slug fails validation at load."""
    with pytest.raises(ValidationError, match="not a valid team slug"):
        TeamAccess(slug=slug)


@pytest.mark.parametrize("slug", ["platform", "Platform", "my_team", "team-1", "a.b"])
def test_real_team_slugs_are_accepted(slug: str) -> None:
    """Ordinary slugs load cleanly."""
    assert TeamAccess(slug=slug).slug == slug
