# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the rulesets manager."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from conftest import FakeGitHub, make_repo

from repo_management.changes import Action
from repo_management.config import ConfigError, SharedConfig
from repo_management.managers.rulesets import RulesetsManager, _resolve_one_slug, _satisfied
from repo_management.ruleset import Ruleset

_URL = "/repos/org/repo/rulesets"


def _status_checks(*contexts: str) -> dict[str, Any]:
    return {
        "type": "required_status_checks",
        "parameters": {"required_status_checks": list(contexts)},
    }


def _ruleset(**overrides: object) -> Ruleset:
    data: dict[str, Any] = {
        "name": "main",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [{"type": "required_linear_history"}],
    }
    data.update(overrides)
    return Ruleset.model_validate(data)


async def test_no_rulesets_is_noop(fake_gh: FakeGitHub) -> None:
    """A config without a rulesets section yields no changes."""
    assert await RulesetsManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []
    assert fake_gh.calls == []


async def test_new_ruleset_is_created(fake_gh: FakeGitHub) -> None:
    """A ruleset absent on the repo yields CREATE POSTing the body."""
    fake_gh.on("GET", _URL, [])
    fake_gh.on("POST", _URL, {}, status=201)
    rs = _ruleset()

    changes = await RulesetsManager().plan(fake_gh.client, make_repo(), SharedConfig(rulesets=[rs]))

    assert len(changes) == 1
    assert (changes[0].action, changes[0].target) == (Action.CREATE, "ruleset:main")
    await changes[0].apply()
    assert fake_gh.calls_to("POST", _URL)[0].json_body == rs.to_api()
    list_call = fake_gh.calls_to("GET", _URL)[0]
    assert list_call.params == {"per_page": "100", "includes_parents": "false"}


async def test_matching_and_reordered_ruleset_is_skipped(fake_gh: FakeGitHub) -> None:
    """Live rulesets matching desired (including reordered lists / server metadata) are in sync."""
    desired = _ruleset(rules=[_status_checks("a", "b")])
    live = {
        "id": 1,
        "source": "Repository",
        "created_at": "2026-01-01T00:00:00Z",
        **_ruleset(rules=[_status_checks("b", "a")]).to_api(),
    }
    fake_gh.on("GET", _URL, [{"id": 1, "name": "main"}])
    fake_gh.on("GET", f"{_URL}/1", live)

    assert (
        await RulesetsManager().plan(fake_gh.client, make_repo(), SharedConfig(rulesets=[desired]))
        == []
    )


async def test_differing_ruleset_and_extra_live_rule_updated(fake_gh: FakeGitHub) -> None:
    """Differing enforcement or extra live rules produce UPDATE PUTting /rulesets/{id}."""
    desired = _ruleset(enforcement="active", rules=[{"type": "required_linear_history"}])
    live = {
        "id": 42,
        **_ruleset(
            enforcement="disabled",
            rules=[{"type": "required_linear_history"}, {"type": "non_fast_forward"}],
        ).to_api(),
    }
    fake_gh.on("GET", _URL, [{"id": 42, "name": "main"}])
    fake_gh.on("GET", f"{_URL}/42", live)
    fake_gh.on("PUT", f"{_URL}/42", {})

    changes = await RulesetsManager().plan(
        fake_gh.client, make_repo(), SharedConfig(rulesets=[desired])
    )

    assert len(changes) == 1
    assert changes[0].action is Action.UPDATE
    assert changes[0].before == {
        "enforcement": "disabled",
        "rules": {"non_fast_forward": {"type": "non_fast_forward"}},
    }
    assert changes[0].after == {
        "enforcement": "active",
        "rules": {"non_fast_forward": None},
    }
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", f"{_URL}/42")[0].json_body == desired.to_api()


async def test_absent_and_authoritative_deletions(fake_gh: FakeGitHub) -> None:
    """absent: true deletes matching rulesets; authoritative mode deletes unlisted ones."""
    desired = _ruleset()
    fake_gh.on(
        "GET",
        _URL,
        [{"id": 1, "name": "main"}, {"id": 2, "name": "legacy"}, {"id": 3, "name": "retired"}],
    )
    fake_gh.on("GET", f"{_URL}/1", {"id": 1, **desired.to_api()})
    fake_gh.on("DELETE", f"{_URL}/2", None, status=204)
    fake_gh.on("DELETE", f"{_URL}/3", None, status=204)

    changes = await RulesetsManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(
            rulesets=[desired, Ruleset.model_validate({"name": "retired", "absent": True})],
            rulesets_mode="authoritative",
        ),
    )

    assert {(c.action, c.target) for c in changes} == {
        (Action.DELETE, "ruleset:legacy"),
        (Action.DELETE, "ruleset:retired"),
    }
    for change in changes:
        await change.apply()
    assert len(fake_gh.calls_to("DELETE", f"{_URL}/2")) == 1
    assert len(fake_gh.calls_to("DELETE", f"{_URL}/3")) == 1


async def test_list_paginates_via_link_header(fake_gh: FakeGitHub) -> None:
    """Ruleset listing follows Link rel=next so repos with >100 rulesets see all pages."""
    page1 = [{"id": i, "name": f"rs-{i}"} for i in range(100)]
    fake_gh.on(
        "GET",
        _URL,
        page1,
        headers={"Link": f'<https://api.github.com{_URL}?page=2>; rel="next"'},
        once=True,
    )
    fake_gh.on("GET", _URL, [{"id": 100, "name": "rs-100"}], once=True)

    changes = await RulesetsManager().plan(
        fake_gh.client, make_repo(), SharedConfig(rulesets=[], rulesets_mode="authoritative")
    )
    assert len(changes) == 101
    assert all(c.action is Action.DELETE for c in changes)


async def test_fork_sync_on_non_fork_emits_diagnostic(fake_gh: FakeGitHub) -> None:
    """Declaring update_allows_fetch_and_merge on a non-fork emits a diagnostic."""
    fake_gh.on("GET", _URL, [])
    rs = _ruleset(rules=[{"type": "update", "parameters": {"update_allows_fetch_and_merge": True}}])

    [diag] = await RulesetsManager().plan(
        fake_gh.client, make_repo(fork=False), SharedConfig(rulesets=[rs])
    )
    assert diag.unresolved
    assert "not a fork" in (diag.error or "")

    # On a fork it succeeds normally
    changes = await RulesetsManager().plan(
        fake_gh.client, make_repo(fork=True), SharedConfig(rulesets=[rs])
    )
    assert [(c.action, c.unresolved) for c in changes] == [(Action.CREATE, False)]


async def test_bypass_actor_slugs_cached_fleet_wide_across_repos(fake_gh: FakeGitHub) -> None:
    """Two repos sharing app/team/custom-role slugs resolve each slug only ONCE across the fleet."""
    fake_gh.on("GET", "/repos/org/r1/rulesets", [])
    fake_gh.on("GET", "/repos/org/r2/rulesets", [])
    fake_gh.on("GET", "/apps/my-app", {"id": 999})
    fake_gh.on("GET", "/orgs/org/teams/platform", {"id": 77})
    fake_gh.on(
        "GET",
        "/orgs/org/custom-repository-roles",
        {"custom_roles": [{"id": 55, "name": "Release Manager"}]},
    )
    fake_gh.on("POST", "/repos/org/r1/rulesets", {}, status=201)
    rs = _ruleset(
        bypass_actors=[
            {"actor_type": "Integration", "actor_slug": "my-app", "bypass_mode": "always"},
            {"actor_type": "Team", "actor_slug": "platform", "bypass_mode": "always"},
            {
                "actor_type": "RepositoryRole",
                "actor_slug": "release manager",
                "bypass_mode": "always",
            },
        ]
    )
    desired = SharedConfig(rulesets=[rs])

    c1, c2 = await asyncio.gather(
        RulesetsManager().plan(fake_gh.client, make_repo("org/r1"), desired),
        RulesetsManager().plan(fake_gh.client, make_repo("org/r2"), desired),
    )
    assert len(c1) == 1
    assert len(c2) == 1
    assert len(fake_gh.calls_to("GET", "/apps/my-app")) == 1
    assert len(fake_gh.calls_to("GET", "/orgs/org/teams/platform")) == 1
    assert len(fake_gh.calls_to("GET", "/orgs/org/custom-repository-roles")) == 1

    await c1[0].apply()
    actors = fake_gh.calls_to("POST", "/repos/org/r1/rulesets")[0].json_body["bypass_actors"]
    assert [(a["actor_type"], a["actor_id"]) for a in actors] == [
        ("Integration", 999),
        ("Team", 77),
        ("RepositoryRole", 55),
    ]


async def test_slug_resolver_error_paths(fake_gh: FakeGitHub) -> None:
    """Missing apps/teams/roles, ambiguous roles, and malformed responses raise clear errors."""
    with pytest.raises(ConfigError, match="no GitHub App"):
        await _resolve_one_slug(fake_gh.client, "org", "Integration", "ghost")
    with pytest.raises(ConfigError, match="no team"):
        await _resolve_one_slug(fake_gh.client, "org", "Team", "ghost")
    with pytest.raises(ConfigError, match="cannot list custom repository roles"):
        await _resolve_one_slug(fake_gh.client, "org", "RepositoryRole", "ghost")

    fake_gh.on(
        "GET",
        "/orgs/dup/custom-repository-roles",
        {"custom_roles": [{"id": 1, "name": "Deploy"}, {"id": 2, "name": "deploy"}]},
    )
    with pytest.raises(ConfigError, match="ambiguous"):
        await _resolve_one_slug(fake_gh.client, "dup", "RepositoryRole", "DEPLOY")

    fake_gh.on("GET", "/orgs/empty/custom-repository-roles", {"custom_roles": []})
    with pytest.raises(ConfigError, match="no custom repository role"):
        await _resolve_one_slug(fake_gh.client, "empty", "RepositoryRole", "missing")

    fake_gh.on("GET", "/orgs/bad/custom-repository-roles", {"oops": []})
    with pytest.raises(ValueError, match="missing 'custom_roles'"):
        await _resolve_one_slug(fake_gh.client, "bad", "RepositoryRole", "x")

    with pytest.raises(ValueError, match="does not support slug"):
        await _resolve_one_slug(fake_gh.client, "org", "OrganizationAdmin", "x")


def test_satisfied_helper_edges() -> None:
    """_satisfied handles subset dicts, exact order-insensitive lists, and type mismatches."""
    assert _satisfied({"a": 1}, {"a": 1, "extra": 2}) is True
    assert _satisfied({"a": 1}, "not-a-dict") is False
    assert _satisfied([1, 2], [2, 1]) is True
    assert _satisfied([1, 2], [1, 2, 3]) is False
    assert _satisfied([1, 2], "not-a-list") is False
