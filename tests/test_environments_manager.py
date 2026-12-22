# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the deployment environments manager."""

from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime
from typing import cast

import pytest
from conftest import (
    FakeGitHub,
    make_environment_item,
    make_public_key,
    make_repo,
    make_secret_item,
)
from nacl import public

from repo_management.changes import WAVE_FOLLOW_UP, Action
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
from repo_management.managers.environments import EnvironmentsManager

_ENVS = "/repos/org/repo/environments"
_PROD = f"{_ENVS}/prod"
_POLICIES = f"{_PROD}/deployment-branch-policies"


async def test_no_environments_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without environments yields no changes."""
    assert await EnvironmentsManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []
    assert fake_gh.calls == []


async def test_new_environment_creates_with_defaults(fake_gh: FakeGitHub) -> None:
    """A brand-new environment creates via PUT with API defaults."""
    fake_gh.on("GET", _ENVS, {"environments": []})
    fake_gh.on("PUT", _PROD, {"name": "prod"})
    desired = SharedConfig(environments=[Environment(name="prod")])

    changes = await EnvironmentsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    assert (changes[0].action, changes[0].target) == (Action.CREATE, "environment:prod")
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", _PROD)[0].json_body == {
        "wait_timer": 0,
        "reviewers": [],
        "prevent_self_review": False,
        "deployment_branch_policy": None,
    }


async def test_reviewers_resolved_and_cached_across_environments_and_repos(
    fake_gh: FakeGitHub,
) -> None:
    """User & Team reviewers are resolved once fleet-wide across environments and repos."""
    fake_gh.on("GET", "/repos/org/r1/environments", {"environments": []})
    fake_gh.on("GET", "/repos/org/r2/environments", {"environments": []})
    fake_gh.on("GET", "/users/octocat", {"id": 42})
    fake_gh.on("GET", "/orgs/org/teams/sre", {"id": 7})
    fake_gh.on("PUT", "/repos/org/r1/environments/staging", {})
    fake_gh.on("PUT", "/repos/org/r1/environments/prod", {})
    desired = SharedConfig(
        environments=[
            Environment(
                name="staging",
                reviewers=[
                    Reviewer(type="User", login="octocat"),
                    Reviewer(type="Team", slug="sre"),
                ],
            ),
            Environment(
                name="prod",
                reviewers=[
                    Reviewer(type="User", login="octocat"),
                    Reviewer(type="Team", slug="sre"),
                ],
            ),
        ]
    )

    c1, c2 = await asyncio.gather(
        EnvironmentsManager().plan(fake_gh.client, make_repo("org/r1"), desired),
        EnvironmentsManager().plan(fake_gh.client, make_repo("org/r2"), desired),
    )
    assert len(c1) == 2
    assert len(c2) == 2
    assert len(fake_gh.calls_to("GET", "/users/octocat")) == 1
    assert len(fake_gh.calls_to("GET", "/orgs/org/teams/sre")) == 1

    await c1[0].apply()
    assert fake_gh.calls_to("PUT", "/repos/org/r1/environments/staging")[0].json_body[
        "reviewers"
    ] == [
        {"type": "User", "id": 42},
        {"type": "Team", "id": 7},
    ]


async def test_team_reviewer_without_org_raises(fake_gh: FakeGitHub) -> None:
    """A Team reviewer on a personal repo raises ConfigError."""
    fake_gh.on("GET", "/repos/alice/app/environments", {"environments": []})
    desired = SharedConfig(
        environments=[Environment(name="prod", reviewers=[Reviewer(type="Team", slug="sre")])]
    )
    with pytest.raises(ConfigError, match="org-owned"):
        await EnvironmentsManager().plan(
            fake_gh.client, make_repo("alice/app", is_org=False), desired
        )


async def test_new_environment_pushes_secrets_variables_and_patterns(fake_gh: FakeGitHub) -> None:
    """Creating an environment with secrets, variables, and patterns applies all of them."""
    priv, pub_payload = make_public_key("ek-1")
    fake_gh.on("GET", _ENVS, {"environments": []})
    fake_gh.on("PUT", _PROD, {"name": "prod"})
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
                deployment_branch_policy=DeploymentBranchPolicy(
                    custom_branch_policies=True,
                    patterns=[DeploymentBranchPattern(name="v*", type="tag")],
                ),
            )
        ]
    )

    changes = await EnvironmentsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    assert changes[0].preflight is not None
    changes[0].preflight()
    await changes[0].apply()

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


async def test_new_environment_unresolvable_and_toctou_variable(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing env var at plan produces diagnostic; vanishing before apply raises ConfigError."""
    monkeypatch.delenv("REGION_SRC", raising=False)
    fake_gh.on("GET", _ENVS, {"environments": []})
    desired = SharedConfig(
        environments=[
            Environment(
                name="prod", variables=[Variable(name="REGION", value_from_env="REGION_SRC")]
            )
        ]
    )

    changes = await EnvironmentsManager().plan(fake_gh.client, make_repo(), desired)
    create = next(c for c in changes if c.action is Action.CREATE)
    assert "unresolved" in cast("dict", create.after)["variables"]["REGION"]
    diag = next(c for c in changes if c.unresolved)
    assert diag.target == "environment:prod:variable:REGION"

    # Now resolvable at plan, vanishes before apply
    monkeypatch.setenv("REGION_SRC", "us-east-1")
    fake_gh.on("PUT", _PROD, {"name": "prod"})
    fake_gh.on("GET", f"{_PROD}/variables", {"variables": []})
    [actionable] = await EnvironmentsManager().plan(fake_gh.client, make_repo(), desired)
    monkeypatch.delenv("REGION_SRC")
    with pytest.raises(ConfigError):
        await actionable.apply()


async def test_existing_environment_updates_rules_secrets_variables_and_patterns(
    fake_gh: FakeGitHub,
) -> None:
    """Existing environment diffs rules, secrets, variables, and branch patterns concurrently."""
    old = datetime(2026, 1, 1, tzinfo=UTC)
    new = datetime(2026, 6, 1, tzinfo=UTC)
    fake_gh.on(
        "GET",
        _ENVS,
        {
            "environments": [
                make_environment_item(
                    "Prod",
                    wait_timer=10,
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
                secrets=[Secret(name="TOK", value_from_env="TOK_SRC")],
                variables=[Variable(name="ENV", value="new")],
                deployment_branch_policy=DeploymentBranchPolicy(
                    custom_branch_policies=True,
                    patterns=[DeploymentBranchPattern(name="main", type="branch")],
                ),
            )
        ]
    )

    changes = await EnvironmentsManager(source_secrets={"TOK_SRC": new}).plan(
        fake_gh.client, make_repo(), desired
    )

    by_target = {c.target: c for c in changes}
    assert by_target["environment:Prod"].action is Action.UPDATE
    assert by_target["environment:Prod:secret:TOK"].action is Action.UPDATE
    assert by_target["environment:Prod:variable:ENV"].action is Action.UPDATE
    assert by_target["environment:Prod:pattern:branch:main"].wave == WAVE_FOLLOW_UP
    assert by_target["environment:Prod:pattern:branch:old/*"].wave == WAVE_FOLLOW_UP
    assert by_target["environment:stale"].action is Action.DELETE

    await by_target["environment:stale"].apply()
    assert len(fake_gh.calls_to("DELETE", f"{_ENVS}/stale")) == 1
    await by_target["environment:Prod:pattern:branch:main"].apply()
    assert fake_gh.calls_to("POST", f"{_ENVS}/Prod/deployment-branch-policies")[0].json_body == {
        "name": "main",
        "type": "branch",
    }
    await by_target["environment:Prod:pattern:branch:old/*"].apply()
    assert len(fake_gh.calls_to("DELETE", f"{_ENVS}/Prod/deployment-branch-policies/9")) == 1


async def test_existing_environment_404_patterns_treated_as_empty(fake_gh: FakeGitHub) -> None:
    """A 404 on deployment-branch-policies treats live patterns as empty."""
    fake_gh.on("GET", _ENVS, {"environments": [make_environment_item("prod")]})
    desired = SharedConfig(
        environments=[
            Environment(
                name="prod",
                deployment_branch_policy=DeploymentBranchPolicy(
                    custom_branch_policies=True,
                    patterns=[DeploymentBranchPattern(name="main", type="branch")],
                ),
            )
        ]
    )

    changes = await EnvironmentsManager().plan(fake_gh.client, make_repo(), desired)
    assert any(c.target == "environment:prod:pattern:branch:main" for c in changes)


async def test_existing_environment_paginates_branch_policies(fake_gh: FakeGitHub) -> None:
    """Deployment branch policies paginate across Link rel=next pages."""
    fake_gh.on("GET", _ENVS, {"environments": [make_environment_item("prod")]})
    patterns_url = f"{_ENVS}/prod/deployment-branch-policies"
    fake_gh.on(
        "GET",
        patterns_url,
        {"branch_policies": [{"id": 1, "name": "main", "type": "branch"}]},
        headers={"Link": f'<https://api.github.com{patterns_url}?page=2>; rel="next"'},
        once=True,
    )
    fake_gh.on(
        "GET",
        patterns_url,
        {"branch_policies": [{"id": 2, "name": "release/*", "type": "branch"}]},
        once=True,
    )
    desired = SharedConfig(
        environments=[
            Environment(
                name="prod",
                deployment_branch_policy=DeploymentBranchPolicy(
                    custom_branch_policies=True,
                    patterns=[
                        DeploymentBranchPattern(name="main", type="branch"),
                        DeploymentBranchPattern(name="release/*", type="branch"),
                    ],
                ),
            )
        ]
    )

    changes = await EnvironmentsManager().plan(fake_gh.client, make_repo(), desired)
    assert not any(":pattern:" in c.target for c in changes)
