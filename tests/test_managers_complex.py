# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Consolidated tests for complex managers (rulesets, environments, secrets, variables)."""

import asyncio
import base64
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from conftest import FakeGitHub, make_environment_item, make_public_key, make_repo, make_secret_item
from nacl import public

from repo_management.changes import WAVE_DEFAULT, WAVE_FOLLOW_UP, Action, Change
from repo_management.client import Repo
from repo_management.config import (
    ConfigError,
    DeploymentBranchPattern,
    DeploymentBranchPolicy,
    Environment,
    Reviewer,
    Secret,
    SharedConfig,
    Variable,
)
from repo_management.managers import Manager
from repo_management.managers.environments import EnvironmentsManager
from repo_management.managers.rulesets import RulesetsManager, _resolve_one_slug, _satisfied
from repo_management.managers.secrets import SecretsManager
from repo_management.managers.variables import VariablesManager
from repo_management.ruleset import Ruleset


async def _plan(
    manager: Manager, fake_gh: FakeGitHub, desired: SharedConfig, repo: Repo | None = None
) -> list[Change]:
    return await manager.plan(fake_gh.client, repo or make_repo(), desired)


# ---------------------------------------------------------------------------
# Shared omitted-section contract for complex managers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "manager_cls",
    [RulesetsManager, EnvironmentsManager, SecretsManager, VariablesManager],
    ids=lambda cls: cls.__name__,
)
async def test_complex_omitted_section_is_noop(fake_gh: FakeGitHub, manager_cls: type[Any]) -> None:
    """Omitting a complex manager's section performs zero API calls."""
    assert await _plan(manager_cls(), fake_gh, SharedConfig()) == []
    assert fake_gh.calls == []


# ---------------------------------------------------------------------------
# RulesetsManager
# ---------------------------------------------------------------------------

_RS_URL = "/repos/org/repo/rulesets"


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


async def test_rulesets_create_sync_update_and_waves(fake_gh: FakeGitHub) -> None:
    """Rulesets create/update in WAVE_FOLLOW_UP, ignore order/metadata, and diff extra rules."""
    mgr, rs = RulesetsManager(), _ruleset()
    fake_gh.on("GET", _RS_URL, [])
    fake_gh.on("POST", _RS_URL, {}, status=201)

    [create] = await _plan(mgr, fake_gh, SharedConfig(rulesets=[rs]))
    assert (create.action, create.target, create.wave) == (
        Action.CREATE,
        "ruleset:main",
        WAVE_FOLLOW_UP,
    )
    await create.apply()
    assert fake_gh.calls_to("POST", _RS_URL)[0].json_body == rs.to_api()
    assert fake_gh.calls_to("GET", _RS_URL)[0].params == {
        "per_page": "100",
        "includes_parents": "false",
    }

    # Matching with reordered lists and server metadata -> noop
    live_checks = {
        "id": 1,
        "source": "Repository",
        "created_at": "2026-01-01T00:00:00Z",
        **_ruleset(rules=[_status_checks("b", "a")]).to_api(),
    }
    fake_gh.on("GET", _RS_URL, [{"id": 1, "name": "main"}])
    fake_gh.on("GET", f"{_RS_URL}/1", live_checks)
    assert (
        await _plan(
            mgr, fake_gh, SharedConfig(rulesets=[_ruleset(rules=[_status_checks("a", "b")])])
        )
        == []
    )

    # Differing enforcement + extra live rule -> UPDATE in WAVE_FOLLOW_UP
    live_drift = {
        "id": 42,
        **_ruleset(
            enforcement="disabled",
            rules=[{"type": "required_linear_history"}, {"type": "non_fast_forward"}],
        ).to_api(),
    }
    fake_gh.on("GET", _RS_URL, [{"id": 42, "name": "main"}])
    fake_gh.on("GET", f"{_RS_URL}/42", live_drift)
    fake_gh.on("PUT", f"{_RS_URL}/42", {})

    [upd] = await _plan(mgr, fake_gh, SharedConfig(rulesets=[rs]))
    assert (upd.action, upd.wave) == (Action.UPDATE, WAVE_FOLLOW_UP)
    assert upd.before == {
        "enforcement": "disabled",
        "rules": {"non_fast_forward": {"type": "non_fast_forward"}},
    }
    assert upd.after == {"enforcement": "active", "rules": {"non_fast_forward": None}}
    await upd.apply()
    assert fake_gh.calls_to("PUT", f"{_RS_URL}/42")[0].json_body == rs.to_api()


async def test_rulesets_absent_authoritative_and_pagination(fake_gh: FakeGitHub) -> None:
    """Rulesets delete absent/unlisted entries in WAVE_DEFAULT and paginate Link rel=next."""
    mgr, desired = RulesetsManager(), _ruleset()
    fake_gh.on(
        "GET",
        _RS_URL,
        [{"id": 1, "name": "main"}, {"id": 2, "name": "legacy"}, {"id": 3, "name": "retired"}],
    )
    fake_gh.on("GET", f"{_RS_URL}/1", {"id": 1, **desired.to_api()})
    fake_gh.on("DELETE", f"{_RS_URL}/2", None, status=204)
    fake_gh.on("DELETE", f"{_RS_URL}/3", None, status=204)

    changes = await _plan(
        mgr,
        fake_gh,
        SharedConfig(
            rulesets=[desired, Ruleset.model_validate({"name": "retired", "absent": True})],
            rulesets_mode="authoritative",
        ),
    )
    assert {(c.action, c.target, c.wave) for c in changes} == {
        (Action.DELETE, "ruleset:legacy", WAVE_DEFAULT),
        (Action.DELETE, "ruleset:retired", WAVE_DEFAULT),
    }
    for change in changes:
        await change.apply()
    assert len(fake_gh.calls_to("DELETE", f"{_RS_URL}/2")) == 1
    assert len(fake_gh.calls_to("DELETE", f"{_RS_URL}/3")) == 1

    pg = FakeGitHub()
    pg.on(
        "GET",
        _RS_URL,
        [{"id": i, "name": f"rs-{i}"} for i in range(100)],
        headers={"Link": f'<https://api.github.com{_RS_URL}?page=2>; rel="next"'},
        once=True,
    )
    pg.on("GET", _RS_URL, [{"id": 100, "name": "rs-100"}], once=True)
    paged = await _plan(mgr, pg, SharedConfig(rulesets=[], rulesets_mode="authoritative"))
    assert len(paged) == 101
    assert all(c.action is Action.DELETE for c in paged)


async def test_rulesets_fork_sync_and_fleet_slug_cache(fake_gh: FakeGitHub) -> None:
    """Fork-sync on non-forks emits a diagnostic; bypass actor slugs cache fleet-wide."""
    mgr = RulesetsManager()
    fake_gh.on("GET", _RS_URL, [])
    fork_rs = _ruleset(
        rules=[{"type": "update", "parameters": {"update_allows_fetch_and_merge": True}}]
    )

    [diag] = await _plan(mgr, fake_gh, SharedConfig(rulesets=[fork_rs]), make_repo(fork=False))
    assert diag.unresolved
    assert "not a fork" in (diag.error or "")

    [on_fork] = await _plan(mgr, fake_gh, SharedConfig(rulesets=[fork_rs]), make_repo(fork=True))
    assert (on_fork.action, on_fork.unresolved) == (Action.CREATE, False)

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
        _plan(mgr, fake_gh, desired, make_repo("org/r1")),
        _plan(mgr, fake_gh, desired, make_repo("org/r2")),
    )
    assert (len(c1), len(c2)) == (1, 1)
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


_SLUG_ERRORS = [
    ("missing_app", "org", "Integration", "ghost", None, ConfigError, "no GitHub App"),
    ("missing_team", "org", "Team", "ghost", None, ConfigError, "no team"),
    (
        "cannot_list_roles",
        "org",
        "RepositoryRole",
        "ghost",
        None,
        ConfigError,
        "cannot list custom repository roles",
    ),
    (
        "ambiguous_role",
        "dup",
        "RepositoryRole",
        "DEPLOY",
        (
            "/orgs/dup/custom-repository-roles",
            {"custom_roles": [{"id": 1, "name": "Deploy"}, {"id": 2, "name": "deploy"}]},
        ),
        ConfigError,
        "ambiguous",
    ),
    (
        "missing_role",
        "empty",
        "RepositoryRole",
        "missing",
        ("/orgs/empty/custom-repository-roles", {"custom_roles": []}),
        ConfigError,
        "no custom repository role",
    ),
    (
        "bad_roles_envelope",
        "bad",
        "RepositoryRole",
        "x",
        ("/orgs/bad/custom-repository-roles", {"oops": []}),
        ValueError,
        "missing 'custom_roles'",
    ),
    (
        "missing_id",
        "noid",
        "Integration",
        "broken",
        ("/apps/broken", {}),
        ValueError,
        "expected an 'id'",
    ),
    (
        "missing_role_name",
        "noname",
        "RepositoryRole",
        "x",
        ("/orgs/noname/custom-repository-roles", {"custom_roles": [{"id": 1}]}),
        ValueError,
        "missing its 'name'",
    ),
    (
        "unsupported_actor",
        "org",
        "OrganizationAdmin",
        "x",
        None,
        ValueError,
        "does not support slug",
    ),
]


@pytest.mark.parametrize(
    ("org", "actor_type", "slug", "stub", "exc_type", "match"),
    [row[1:] for row in _SLUG_ERRORS],
    ids=[row[0] for row in _SLUG_ERRORS],
)
async def test_rulesets_slug_resolver_errors(
    fake_gh: FakeGitHub,
    *,
    org: str,
    actor_type: str,
    slug: str,
    stub: tuple[str, object] | None,
    exc_type: type[Exception],
    match: str,
) -> None:
    """Slug resolution surfaces clear errors for missing, ambiguous, or malformed responses."""
    if stub is not None:
        fake_gh.on("GET", stub[0], stub[1])
    with pytest.raises(exc_type, match=match):
        await _resolve_one_slug(fake_gh.client, org, actor_type, slug)


@pytest.mark.parametrize(
    ("desired", "current", "expected"),
    [
        ({"a": 1}, {"a": 1, "extra": 2}, True),
        ({"a": 1}, "not-a-dict", False),
        ([1, 2], [2, 1], True),
        ([1, 2], [1, 2, 3], False),
        ([1, 2], "not-a-list", False),
    ],
)
def test_rulesets_satisfied_edges(desired: object, current: object, *, expected: bool) -> None:
    """_satisfied handles subset dicts, order-insensitive lists, and type mismatches."""
    assert _satisfied(desired, current) is expected


# ---------------------------------------------------------------------------
# EnvironmentsManager
# ---------------------------------------------------------------------------

_ENVS = "/repos/org/repo/environments"
_PROD = f"{_ENVS}/prod"
_POLICIES = f"{_PROD}/deployment-branch-policies"


def _custom_policy(*patterns: tuple[str, str]) -> DeploymentBranchPolicy:
    return DeploymentBranchPolicy(
        custom_branch_policies=True,
        patterns=[
            DeploymentBranchPattern.model_validate({"name": n, "type": t}) for n, t in patterns
        ],
    )


async def test_environments_create_defaults_and_nested_resources(fake_gh: FakeGitHub) -> None:
    """Creating an environment sets defaults and applies nested secrets, variables, and patterns."""
    mgr = EnvironmentsManager()
    fake_gh.on("GET", _ENVS, {"environments": []})
    fake_gh.on("PUT", _PROD, {"name": "prod"})

    [basic] = await _plan(mgr, fake_gh, SharedConfig(environments=[Environment(name="prod")]))
    assert (basic.action, basic.target) == (Action.CREATE, "environment:prod")
    await basic.apply()
    assert fake_gh.calls_to("PUT", _PROD)[0].json_body == {
        "wait_timer": 0,
        "reviewers": [],
        "prevent_self_review": False,
        "deployment_branch_policy": None,
    }

    priv, pub_payload = make_public_key("ek-1")
    fake_gh.on("GET", f"{_PROD}/secrets", {"secrets": []})
    fake_gh.on("GET", f"{_PROD}/secrets/public-key", pub_payload)
    fake_gh.on("PUT", f"{_PROD}/secrets/API_KEY", None, status=201)
    fake_gh.on("GET", f"{_PROD}/variables", {"variables": []})
    fake_gh.on("POST", f"{_PROD}/variables", None, status=201)
    fake_gh.on("POST", _POLICIES, {"id": 1}, status=201)

    desired = SharedConfig(
        environments=[
            Environment(
                name="prod",
                secrets=[Secret(name="API_KEY", value="s3cr3t")],
                variables=[Variable(name="REGION", value="us-east-1")],
                deployment_branch_policy=_custom_policy(("v*", "tag")),
            )
        ]
    )
    [full] = await _plan(mgr, fake_gh, desired)
    assert full.preflight is not None
    full.preflight()
    await full.apply()
    sent_secret = fake_gh.calls_to("PUT", f"{_PROD}/secrets/API_KEY")[0].json_body
    assert (
        public.SealedBox(priv).decrypt(base64.b64decode(sent_secret["encrypted_value"]))
        == b"s3cr3t"
    )
    assert fake_gh.calls_to("POST", f"{_PROD}/variables")[0].json_body == {
        "name": "REGION",
        "value": "us-east-1",
    }
    assert fake_gh.calls_to("POST", _POLICIES)[0].json_body == {"name": "v*", "type": "tag"}


async def test_environments_reviewers_fleet_cache_and_personal_repo_error(
    fake_gh: FakeGitHub,
) -> None:
    """User & Team reviewers cache fleet-wide across envs/repos; Team reviewer requires org repo."""
    mgr = EnvironmentsManager()
    fake_gh.on("GET", "/repos/org/r1/environments", {"environments": []})
    fake_gh.on("GET", "/repos/org/r2/environments", {"environments": []})
    fake_gh.on("GET", "/users/octocat", {"id": 42})
    fake_gh.on("GET", "/orgs/org/teams/sre", {"id": 7})
    fake_gh.on("PUT", "/repos/org/r1/environments/staging", {})
    fake_gh.on("PUT", "/repos/org/r1/environments/prod", {})
    reviewers = [Reviewer(type="User", login="octocat"), Reviewer(type="Team", slug="sre")]
    desired = SharedConfig(
        environments=[
            Environment(name="staging", reviewers=reviewers),
            Environment(name="prod", reviewers=reviewers),
        ]
    )

    c1, c2 = await asyncio.gather(
        _plan(mgr, fake_gh, desired, make_repo("org/r1")),
        _plan(mgr, fake_gh, desired, make_repo("org/r2")),
    )
    assert (len(c1), len(c2)) == (2, 2)
    assert len(fake_gh.calls_to("GET", "/users/octocat")) == 1
    assert len(fake_gh.calls_to("GET", "/orgs/org/teams/sre")) == 1
    await c1[0].apply()
    assert fake_gh.calls_to("PUT", "/repos/org/r1/environments/staging")[0].json_body[
        "reviewers"
    ] == [
        {"type": "User", "id": 42},
        {"type": "Team", "id": 7},
    ]

    fake_gh.on("GET", "/repos/alice/app/environments", {"environments": []})
    with pytest.raises(ConfigError, match="org-owned"):
        await _plan(
            mgr,
            fake_gh,
            SharedConfig(
                environments=[
                    Environment(name="prod", reviewers=[Reviewer(type="Team", slug="sre")])
                ]
            ),
            make_repo("alice/app", is_org=False),
        )


async def test_environments_unresolvable_and_toctou_variable(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing env var produces diagnostic at plan; vanishing before apply raises ConfigError."""
    mgr = EnvironmentsManager()
    monkeypatch.delenv("REGION_SRC", raising=False)
    fake_gh.on("GET", _ENVS, {"environments": []})
    desired = SharedConfig(
        environments=[
            Environment(
                name="prod", variables=[Variable(name="REGION", value_from_env="REGION_SRC")]
            )
        ]
    )

    changes = await _plan(mgr, fake_gh, desired)
    create = next(c for c in changes if c.action is Action.CREATE)
    assert "unresolved" in cast("dict", create.after)["variables"]["REGION"]
    assert next(c for c in changes if c.unresolved).target == "environment:prod:variable:REGION"

    monkeypatch.setenv("REGION_SRC", "us-east-1")
    fake_gh.on("PUT", _PROD, {"name": "prod"})
    fake_gh.on("GET", f"{_PROD}/variables", {"variables": []})
    [actionable] = await _plan(mgr, fake_gh, desired)
    monkeypatch.delenv("REGION_SRC")
    with pytest.raises(ConfigError):
        await actionable.apply()


async def test_environments_existing_updates_waves_404_and_pagination(
    fake_gh: FakeGitHub,
) -> None:
    """Existing envs diff rules/secrets/variables/patterns (WAVE_FOLLOW_UP), 404s, pagination."""
    old, new = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC)
    fake_gh.on(
        "GET",
        _ENVS,
        {
            "environments": [
                make_environment_item(
                    "Prod",
                    wait_timer=10,
                    reviewers=[{"type": "User", "id": 1}],
                    prevent_self_review=False,
                    branch_policy={"protected_branches": False, "custom_branch_policies": True},
                ),
                make_environment_item("stale"),
            ]
        },
    )
    fake_gh.on("GET", f"{_ENVS}/Prod/secrets", {"secrets": [make_secret_item("TOK", old)]})
    fake_gh.on("GET", f"{_ENVS}/Prod/variables", {"variables": [{"name": "ENV", "value": "old"}]})
    fake_gh.on(
        "GET",
        f"{_ENVS}/Prod/deployment-branch-policies",
        {"branch_policies": [{"id": 9, "name": "old/*", "type": "branch"}]},
    )
    fake_gh.on("PUT", f"{_ENVS}/Prod", {})
    fake_gh.on("DELETE", f"{_ENVS}/stale", None, status=204)
    fake_gh.on("POST", f"{_ENVS}/Prod/deployment-branch-policies", {"id": 10}, status=201)
    fake_gh.on("DELETE", f"{_ENVS}/Prod/deployment-branch-policies/9", None, status=204)

    desired = SharedConfig(
        environments=[
            Environment(
                name="prod",
                wait_timer=30,
                prevent_self_review=True,
                secrets=[Secret(name="TOK", value_from_env="TOK_SRC")],
                variables=[Variable(name="ENV", value="new")],
                deployment_branch_policy=_custom_policy(("main", "branch")),
            )
        ]
    )
    changes = await _plan(EnvironmentsManager(source_secrets={"TOK_SRC": new}), fake_gh, desired)
    by_target = {c.target: c for c in changes}
    assert (by_target["environment:Prod"].action, by_target["environment:Prod"].wave) == (
        Action.UPDATE,
        WAVE_DEFAULT,
    )
    assert by_target["environment:Prod:secret:TOK"].action is Action.UPDATE
    assert by_target["environment:Prod:variable:ENV"].action is Action.UPDATE
    assert by_target["environment:Prod:pattern:branch:main"].wave == WAVE_FOLLOW_UP
    assert by_target["environment:Prod:pattern:branch:old/*"].wave == WAVE_FOLLOW_UP
    assert by_target["environment:stale"].action is Action.DELETE

    for target in (
        "environment:Prod",
        "environment:stale",
        "environment:Prod:pattern:branch:main",
        "environment:Prod:pattern:branch:old/*",
    ):
        await by_target[target].apply()
    assert len(fake_gh.calls_to("PUT", f"{_ENVS}/Prod")) == 1
    assert len(fake_gh.calls_to("DELETE", f"{_ENVS}/stale")) == 1
    assert fake_gh.calls_to("POST", f"{_ENVS}/Prod/deployment-branch-policies")[0].json_body == {
        "name": "main",
        "type": "branch",
    }
    assert len(fake_gh.calls_to("DELETE", f"{_ENVS}/Prod/deployment-branch-policies/9")) == 1

    # 404 on deployment-branch-policies treated as empty; pagination sees all pages
    p404 = FakeGitHub()
    p404.on("GET", _ENVS, {"environments": [make_environment_item("prod")]})
    c404 = await _plan(
        EnvironmentsManager(),
        p404,
        SharedConfig(
            environments=[
                Environment(
                    name="prod", deployment_branch_policy=_custom_policy(("main", "branch"))
                )
            ]
        ),
    )
    assert any(c.target == "environment:prod:pattern:branch:main" for c in c404)

    pg = FakeGitHub()
    pg.on(
        "GET",
        _ENVS,
        {
            "environments": [
                make_environment_item(
                    "prod",
                    branch_policy={"protected_branches": False, "custom_branch_policies": True},
                )
            ]
        },
    )
    pg.on(
        "GET",
        _POLICIES,
        {"branch_policies": [{"id": 1, "name": "main", "type": "branch"}]},
        headers={"Link": f'<https://api.github.com{_POLICIES}?page=2>; rel="next"'},
        once=True,
    )
    pg.on(
        "GET",
        _POLICIES,
        {"branch_policies": [{"id": 2, "name": "release/*", "type": "branch"}]},
        once=True,
    )
    assert (
        await _plan(
            EnvironmentsManager(),
            pg,
            SharedConfig(
                environments=[
                    Environment(
                        name="prod",
                        deployment_branch_policy=_custom_policy(
                            ("main", "branch"), ("release/*", "branch")
                        ),
                    )
                ]
            ),
        )
        == []
    )


# ---------------------------------------------------------------------------
# SecretsManager
# ---------------------------------------------------------------------------

_OLD = datetime(2026, 1, 1, tzinfo=UTC)
_NEW = datetime(2026, 6, 1, tzinfo=UTC)
_SEC_URL = "/repos/org/repo/actions/secrets"


async def test_secrets_empty_create_nacl_redaction_and_preflight(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty secrets skip API; creates redact, support preflight, defer env, and NaCl-encrypt."""
    mgr = SecretsManager()
    assert await _plan(mgr, fake_gh, SharedConfig(secrets=[])) == []
    assert fake_gh.calls == []

    monkeypatch.delenv("SECRET_SRC", raising=False)
    priv, pub_payload = make_public_key("pk-1")
    fake_gh.on("GET", _SEC_URL, {"secrets": []})
    fake_gh.on("GET", f"{_SEC_URL}/public-key", pub_payload)
    fake_gh.on("PUT", f"{_SEC_URL}/LITERAL", None, status=201)
    fake_gh.on("PUT", f"{_SEC_URL}/TOK", None, status=201)

    c_lit, c_env = await _plan(
        mgr,
        fake_gh,
        SharedConfig(
            secrets=[
                Secret(name="LITERAL", value="literalvalue"),
                Secret(name="TOK", value_from_env="SECRET_SRC"),
            ]
        ),
    )
    assert (c_lit.action, c_lit.target, c_lit.before, c_lit.after, c_lit.secret) == (
        Action.CREATE,
        "secret:LITERAL",
        None,
        "(set)",
        True,
    )
    assert "literalvalue" not in c_lit.describe()
    await c_lit.apply()
    sent_lit = fake_gh.calls_to("PUT", f"{_SEC_URL}/LITERAL")[0].json_body
    assert sent_lit["key_id"] == "pk-1"
    assert (
        public.SealedBox(priv).decrypt(base64.b64decode(sent_lit["encrypted_value"]))
        == b"literalvalue"
    )

    assert c_env.preflight is not None
    with pytest.raises(ConfigError):
        c_env.preflight()
    with pytest.raises(ConfigError):
        await c_env.apply()
    assert fake_gh.calls_to("PUT", f"{_SEC_URL}/TOK") == []

    monkeypatch.setenv("SECRET_SRC", "resolved-at-write")
    c_env.preflight()
    assert fake_gh.calls_to("PUT", f"{_SEC_URL}/TOK") == []
    await c_env.apply()
    sent_env = fake_gh.calls_to("PUT", f"{_SEC_URL}/TOK")[0].json_body
    assert (
        public.SealedBox(priv).decrypt(base64.b64decode(sent_env["encrypted_value"]))
        == b"resolved-at-write"
    )


_ROTATION_CASES = [
    (
        "default_skip",
        [make_secret_item("TOK")],
        Secret(name="TOK", value_from_env="UNSET"),
        False,
        None,
        None,
    ),
    (
        "source_older_skip",
        [make_secret_item("TOK", _NEW)],
        Secret(name="TOK", value_from_env="TOK_SRC"),
        False,
        {"TOK_SRC": _OLD},
        None,
    ),
    (
        "source_equal_skip",
        [make_secret_item("TOK", _NEW)],
        Secret(name="TOK", value_from_env="TOK_SRC"),
        False,
        {"TOK_SRC": _NEW},
        None,
    ),
    (
        "inline_value_skip",
        [make_secret_item("TOK", _NEW)],
        Secret(name="TOK", value="lit"),
        False,
        {"TOK": _NEW},
        None,
    ),
    (
        "undated_live_skip",
        [make_secret_item("TOK", None)],
        Secret(name="TOK", value_from_env="TOK_SRC"),
        False,
        {"TOK_SRC": _NEW},
        None,
    ),
    (
        "source_newer_rotates",
        [make_secret_item("TOK", _OLD)],
        Secret(name="TOK", value_from_env="TOK_SRC"),
        False,
        {"TOK_SRC": _NEW},
        Action.UPDATE,
    ),
    (
        "force_overrides_older",
        [make_secret_item("TOK", _NEW)],
        Secret(name="TOK", value_from_env="TOK_SRC"),
        True,
        {"TOK_SRC": _OLD},
        Action.UPDATE,
    ),
    (
        "force_rotates_inline",
        [make_secret_item("TOK")],
        Secret(name="TOK", value="literalvalue"),
        True,
        None,
        Action.UPDATE,
    ),
]


@pytest.mark.parametrize(
    ("live_items", "secret", "force", "source_secrets", "expected_action"),
    [row[1:] for row in _ROTATION_CASES],
    ids=[row[0] for row in _ROTATION_CASES],
)
async def test_secrets_rotation_and_force_matrix(
    fake_gh: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    *,
    live_items: list[dict[str, Any]],
    secret: Secret,
    force: bool,
    source_secrets: dict[str, datetime] | None,
    expected_action: Action | None,
) -> None:
    """Rotation triggers only when source timestamp is strictly newer or force=True."""
    monkeypatch.setenv("TOK_SRC", "rotated")
    priv, pub_payload = make_public_key()
    fake_gh.on("GET", _SEC_URL, {"secrets": live_items})
    fake_gh.on("GET", f"{_SEC_URL}/public-key", pub_payload)
    fake_gh.on("PUT", f"{_SEC_URL}/TOK", None, status=204)

    changes = await _plan(
        SecretsManager(force=force, source_secrets=source_secrets),
        fake_gh,
        SharedConfig(secrets=[secret]),
    )
    if expected_action is None:
        assert changes == []
        return
    assert [(c.action, c.before, c.after) for c in changes] == [
        (expected_action, "(exists)", "(set)")
    ]
    await changes[0].apply()
    sent = fake_gh.calls_to("PUT", f"{_SEC_URL}/TOK")[0].json_body
    expected_plain = b"literalvalue" if secret.value == "literalvalue" else b"rotated"
    assert (
        public.SealedBox(priv).decrypt(base64.b64decode(sent["encrypted_value"])) == expected_plain
    )


async def test_secrets_mixed_batch_absent_and_case_insensitivity(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mixed batches resolve independently; absent & case-insensitive names match live casing."""
    monkeypatch.setenv("FRESH_SRC", "v")
    monkeypatch.setenv("NEW_SRC", "v")
    _, pub_payload = make_public_key()
    fake_gh.on(
        "GET",
        _SEC_URL,
        {
            "secrets": [
                make_secret_item("FRESH", _OLD),
                make_secret_item("STALE", _NEW),
                make_secret_item("GIST_PAT"),
            ]
        },
    )
    fake_gh.on("GET", f"{_SEC_URL}/public-key", pub_payload)
    fake_gh.on("PUT", f"{_SEC_URL}/GIST_PAT", None, status=204)
    fake_gh.on("DELETE", f"{_SEC_URL}/GIST_PAT", None, status=204)

    batch = await _plan(
        SecretsManager(source_secrets={"FRESH_SRC": _NEW, "STALE_SRC": _OLD, "NEW_SRC": _NEW}),
        fake_gh,
        SharedConfig(
            secrets=[
                Secret(name="FRESH", value_from_env="FRESH_SRC"),
                Secret(name="STALE", value_from_env="STALE_SRC"),
                Secret(name="NEW", value_from_env="NEW_SRC"),
                Secret(name="gist_pat", value="v"),
                Secret(name="MISSING", absent=True),
            ]
        ),
    )
    assert {c.target: c.action for c in batch} == {
        "secret:FRESH": Action.UPDATE,
        "secret:NEW": Action.CREATE,
    }

    [rot] = await _plan(
        SecretsManager(force=True),
        fake_gh,
        SharedConfig(secrets=[Secret(name="gist_pat", value="v")]),
    )
    assert (rot.action, rot.target) == (Action.UPDATE, "secret:GIST_PAT")
    await rot.apply()
    assert len(fake_gh.calls_to("PUT", f"{_SEC_URL}/GIST_PAT")) == 1

    for force in (False, True):
        with pytest.warns(UserWarning, match="absent: true"):
            absent_cfg = SharedConfig(
                secrets=[Secret(name="gist_pat", value_from_env="UNSET", absent=True)]
            )
        [delete] = await _plan(
            SecretsManager(force=force, source_secrets={"GIST_PAT": _NEW}), fake_gh, absent_cfg
        )
        assert (delete.action, delete.target) == (Action.DELETE, "secret:GIST_PAT")
        await delete.apply()
    assert len(fake_gh.calls_to("DELETE", f"{_SEC_URL}/GIST_PAT")) == 2


# ---------------------------------------------------------------------------
# VariablesManager
# ---------------------------------------------------------------------------

_VAR_URL = "/repos/org/repo/actions/variables"


async def test_variables_crud_env_diagnostics_and_absent(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Variables cover empty skip, CRUD, env resolution, diagnostics, unlisted, and absent."""
    mgr = VariablesManager()
    assert await _plan(mgr, fake_gh, SharedConfig(variables=[])) == []
    assert fake_gh.calls == []

    monkeypatch.setenv("DEPLOY_REGION", "ap-south-1")
    monkeypatch.delenv("MISSING_VAR", raising=False)
    fake_gh.on(
        "GET",
        _VAR_URL,
        {
            "variables": [
                {"name": "SYNCED", "value": "same"},
                {"name": "CHANGED", "value": "old"},
                {"name": "RETIRED", "value": "bye"},
                {"name": "UNLISTED", "value": "untouched"},
            ]
        },
    )
    fake_gh.on("POST", _VAR_URL, None, status=201)
    fake_gh.on("PATCH", f"{_VAR_URL}/CHANGED", None, status=204)
    fake_gh.on("DELETE", f"{_VAR_URL}/RETIRED", None, status=204)

    with pytest.warns(UserWarning, match="absent: true"):
        absent_var = Variable(name="retired", value_from_env="UNSET", absent=True)

    changes = await _plan(
        mgr,
        fake_gh,
        SharedConfig(
            variables=[
                Variable(name="NEW_LIT", value="us-east-1"),
                Variable(name="NEW_ENV", value_from_env="DEPLOY_REGION"),
                Variable(name="SYNCED", value="same"),
                Variable(name="CHANGED", value="new"),
                Variable(name="BROKEN", value_from_env="MISSING_VAR"),
                absent_var,
                Variable(name="ALREADY_GONE", absent=True),
            ]
        ),
    )

    by_target = {c.target: c for c in changes}
    assert set(by_target) == {
        "variable:NEW_LIT",
        "variable:NEW_ENV",
        "variable:CHANGED",
        "variable:BROKEN",
        "variable:RETIRED",
    }
    assert (by_target["variable:NEW_LIT"].action, by_target["variable:NEW_LIT"].secret) == (
        Action.CREATE,
        False,
    )
    assert "us-east-1" in by_target["variable:NEW_LIT"].describe()
    assert (by_target["variable:NEW_ENV"].action, by_target["variable:NEW_ENV"].after) == (
        Action.CREATE,
        "ap-south-1",
    )
    assert (by_target["variable:CHANGED"].before, by_target["variable:CHANGED"].after) == (
        "old",
        "new",
    )
    assert (by_target["variable:RETIRED"].action, by_target["variable:RETIRED"].before) == (
        Action.DELETE,
        "bye",
    )

    bad = by_target["variable:BROKEN"]
    assert bad.unresolved
    assert bad.describe().startswith("! [variables] variable:BROKEN:")
    with pytest.raises(RuntimeError):
        await bad.apply()

    for target in ("variable:NEW_LIT", "variable:NEW_ENV", "variable:CHANGED", "variable:RETIRED"):
        await by_target[target].apply()
    assert [c.json_body for c in fake_gh.calls_to("POST", _VAR_URL)] == [
        {"name": "NEW_LIT", "value": "us-east-1"},
        {"name": "NEW_ENV", "value": "ap-south-1"},
    ]
    assert fake_gh.calls_to("PATCH", f"{_VAR_URL}/CHANGED")[0].json_body == {
        "name": "CHANGED",
        "value": "new",
    }
    assert len(fake_gh.calls_to("DELETE", f"{_VAR_URL}/RETIRED")) == 1
