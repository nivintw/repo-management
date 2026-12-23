# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the async reconciliation engine: concurrency, repo creation, archived repos, waves."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from conftest import (
    FakeGitHub,
    make_environment_item,
    make_public_key,
    make_repo,
    make_repo_payload,
    make_secret_item,
)

from repo_management import reconciler
from repo_management.changes import WAVE_ARCHIVE, WAVE_FOLLOW_UP, Action, Change
from repo_management.client import BadCredentialsError, GitHubError
from repo_management.config import (
    ConfigError,
    Environment,
    Label,
    Secret,
    Settings,
    SharedConfig,
    Variable,
)
from repo_management.managers import build_managers
from repo_management.reconciler import (
    ApplyReport,
    Plan,
    apply_plans,
    describe_failure,
    plan_repo,
    plan_repos,
    preflight_plan,
)


def test_build_managers_registers_every_domain() -> None:
    """Every manager domain is registered exactly once."""
    domains = [manager.domain for manager in build_managers()]
    assert len(domains) == len(set(domains))
    assert set(domains) == {
        "settings",
        "actions",
        "security",
        "rulesets",
        "labels",
        "collaborators",
        "teams",
        "codeowners",
        "webhooks",
        "deploy_keys",
        "autolinks",
        "pages",
        "secrets",
        "variables",
        "environments",
    }


async def test_plan_repo_aggregates_managers_concurrently(fake_gh: FakeGitHub) -> None:
    """plan_repo runs all managers concurrently and collects changes."""
    repo = make_repo(description="old", topics=[])
    desired = SharedConfig(settings=Settings(description="new", topics=["x"]))

    changes = await plan_repo(fake_gh.client, repo, desired)

    assert {c.target for c in changes} == {"settings", "topics"}


async def test_plan_repo_force_and_source_timestamps_reach_secrets_and_envs(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """force_secrets and source_secrets propagate to both repo and environment secrets."""
    monkeypatch.setenv("TOK_SRC", "v")
    old = datetime(2026, 6, 1, tzinfo=UTC)
    newer = datetime(2026, 6, 2, tzinfo=UTC)
    fake_gh.on(
        "GET", "/repos/org/repo/actions/secrets", {"secrets": [make_secret_item("TOK", old)]}
    )
    fake_gh.on(
        "GET", "/repos/org/repo/environments", {"environments": [make_environment_item("prod")]}
    )
    fake_gh.on(
        "GET",
        "/repos/org/repo/environments/prod/secrets",
        {"secrets": [make_secret_item("TOK", old)]},
    )
    desired = SharedConfig(
        secrets=[Secret(name="TOK", value_from_env="TOK_SRC")],
        environments=[
            Environment(name="prod", secrets=[Secret(name="TOK", value_from_env="TOK_SRC")])
        ],
    )

    assert await plan_repo(fake_gh.client, make_repo(), desired) == []
    forced = await plan_repo(fake_gh.client, make_repo(), desired, force_secrets=True)
    assert {(c.action, c.target) for c in forced} == {
        (Action.UPDATE, "secret:TOK"),
        (Action.UPDATE, "environment:prod:secret:TOK"),
    }

    dated = await plan_repo(fake_gh.client, make_repo(), desired, source_secrets={"TOK_SRC": newer})
    assert {(c.action, c.target) for c in dated} == {
        (Action.UPDATE, "secret:TOK"),
        (Action.UPDATE, "environment:prod:secret:TOK"),
    }


async def test_plan_repos_isolates_failing_manager(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing manager produces a diagnostic for its domain while sibling managers succeed."""
    fake_gh.on("GET", "/repos/org/r", make_repo_payload("org/r"))

    async def _noop() -> None:
        pass

    class _Good:
        domain = "labels"

        async def plan(self, *_args: object) -> list[Change]:
            return [Change("labels", Action.CREATE, "label:bug", None, "bug", _noop)]

    class _Bad:
        domain = "rulesets"

        async def plan(self, *_args: object) -> list[Change]:
            raise GitHubError(403, {"message": "Upgrade required"})

    monkeypatch.setattr(reconciler, "build_managers", lambda **_kw: [_Good(), _Bad()])

    [plan] = await plan_repos(fake_gh.client, [("org/r", SharedConfig())])
    assert [c.target for c in plan.actionable] == ["label:bug"]
    assert len(plan.problems) == 1
    assert plan.problems[0].domain == "rulesets"
    assert "Upgrade required" in (plan.problems[0].error or "")


async def test_plan_repos_401_is_fleet_fatal(fake_gh: FakeGitHub) -> None:
    """A 401 BadCredentialsError aborts plan_repos immediately rather than becoming a diagnostic."""
    fake_gh.on("GET", "/repos/org/r", {"message": "Bad credentials"}, status=401)
    with pytest.raises(BadCredentialsError):
        await plan_repos(fake_gh.client, [("org/r", SharedConfig())])


async def test_plan_repos_non_404_repo_error_becomes_diagnostic(fake_gh: FakeGitHub) -> None:
    """A 403 permission error fetching a repo becomes a diagnostic while other repos plan."""
    fake_gh.on("GET", "/repos/org/denied", {"message": "Forbidden"}, status=403)
    fake_gh.on("GET", "/repos/org/ok", make_repo_payload("org/ok"))

    plans = await plan_repos(
        fake_gh.client,
        [("org/denied", SharedConfig()), ("org/ok", SharedConfig())],
    )
    assert len(plans[0].problems) == 1
    assert plans[1].changes == []


async def test_missing_repo_plans_create_and_applies_full_reconcile(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 404 repo plans create, preflights secrets, creates the repo, and reconciles sections."""
    monkeypatch.setenv("API_TOK", "secret-val")
    _, pub_payload = make_public_key()
    fake_gh.on("GET", "/users/org", {"login": "org", "type": "Organization"})
    fake_gh.on(
        "POST",
        "/orgs/org/repos",
        make_repo_payload(
            "org/new-svc",
            is_org=True,
            size=0,
            private=True,
            description="brand new",
            default_branch="main",
        ),
        status=201,
    )
    fake_gh.on("GET", "/repos/org/new-svc/labels", [])
    fake_gh.on("POST", "/repos/org/new-svc/labels", {}, status=201)
    fake_gh.on("GET", "/repos/org/new-svc/actions/secrets", {"secrets": []})
    fake_gh.on("GET", "/repos/org/new-svc/actions/secrets/public-key", pub_payload)
    fake_gh.on("PUT", "/repos/org/new-svc/actions/secrets/API_TOK", None, status=201)

    desired = SharedConfig(
        settings=Settings(private=True, description="brand new", default_branch="main"),
        labels=[Label(name="bug", color="d73a49")],
        secrets=[Secret(name="API_TOK", value_from_env="API_TOK")],
    )

    [plan] = await plan_repos(fake_gh.client, [("org/new-svc", desired)])

    assert len(plan.actionable) == 1
    assert plan.problems == []
    change = plan.actionable[0]
    assert (change.domain, change.action, change.target) == ("repo", Action.CREATE, "org/new-svc")
    assert change.after == {
        "visibility": "private",
        "sections": ["settings", "labels", "secrets"],
        "description": "brand new",
    }
    assert preflight_plan(plan) is None

    reports: list[ApplyReport] = []
    await apply_plans([plan], reports)
    assert len(reports[0].applied) == 1
    assert reports[0].failed == []
    assert len(fake_gh.calls_to("POST", "/orgs/org/repos")) == 1
    assert len(fake_gh.calls_to("POST", "/repos/org/new-svc/labels")) == 1
    assert len(fake_gh.calls_to("PUT", "/repos/org/new-svc/actions/secrets/API_TOK")) == 1


async def test_missing_repo_without_visibility_emits_diagnostic(fake_gh: FakeGitHub) -> None:
    """A 404 repo with neither visibility nor private emits a diagnostic and does not create."""
    [plan] = await plan_repos(fake_gh.client, [("org/new-svc", SharedConfig())])
    assert plan.actionable == []
    assert len(plan.problems) == 1
    assert "settings.visibility" in (plan.problems[0].error or "")
    assert preflight_plan(plan) is not None


async def test_missing_repo_preflight_blocks_creation_when_secret_unset(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing secret env var fails preflight before any repo creation happens."""
    monkeypatch.delenv("MISSING_SECRET", raising=False)
    desired = SharedConfig(
        settings=Settings(private=True),
        secrets=[Secret(name="TOK", value_from_env="MISSING_SECRET")],
    )

    [plan] = await plan_repos(fake_gh.client, [("org/new-svc", desired)])
    reason = preflight_plan(plan)
    assert reason is not None
    assert "MISSING_SECRET" in reason


async def test_missing_repo_flags_unresolved_variable_at_plan_time(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unresolvable variable emits a diagnostic right at plan time for a missing repo."""
    monkeypatch.delenv("MISSING_VAR", raising=False)
    desired = SharedConfig(
        settings=Settings(private=True),
        variables=[Variable(name="REGION", value_from_env="MISSING_VAR")],
    )

    [plan] = await plan_repos(fake_gh.client, [("org/new-svc", desired)])
    assert len(plan.problems) == 1
    assert plan.problems[0].target == "variable:REGION"


async def test_archived_repo_unmanaged_warns_and_skips_with_zero_extra_calls(
    fake_gh: FakeGitHub,
) -> None:
    """An archived repo with settings.archived unset warns and skips all managers cleanly."""
    fake_gh.on("GET", "/repos/org/old", make_repo_payload("org/old", archived=True))
    desired = SharedConfig(
        settings=Settings(description="ignored"),
        labels=[Label(name="bug", color="d73a49")],
    )

    [plan] = await plan_repos(fake_gh.client, [("org/old", desired)])

    assert plan.changes == []
    assert plan.problems == []
    assert len(plan.warnings) == 1
    assert "archived on GitHub" in plan.warnings[0]
    assert [c.path for c in fake_gh.calls] == ["/repos/org/old"]


async def test_archived_repo_explicitly_archived_true_is_in_sync_without_warning(
    fake_gh: FakeGitHub,
) -> None:
    """An archived repo with settings.archived: true reports in sync (archived) with no warning."""
    fake_gh.on("GET", "/repos/org/old", make_repo_payload("org/old", archived=True))
    desired = SharedConfig(
        settings=Settings(archived=True),
        labels=[Label(name="bug", color="d73a49")],
    )

    [plan] = await plan_repos(fake_gh.client, [("org/old", desired)])

    assert plan.changes == []
    assert plan.warnings == []
    assert plan.note == "archived"
    assert [c.path for c in fake_gh.calls] == ["/repos/org/old"]


async def test_archived_repo_explicitly_unarchived_patches_and_reconciles(
    fake_gh: FakeGitHub,
) -> None:
    """settings.archived: false previews all changes and unarchives in WAVE_UNARCHIVE."""
    fake_gh.on("GET", "/repos/org/revive", make_repo_payload("org/revive", archived=True))
    fake_gh.on("GET", "/repos/org/revive/labels", [])
    fake_gh.on("PATCH", "/repos/org/revive", make_repo_payload("org/revive", archived=False))
    fake_gh.on("POST", "/repos/org/revive/labels", {}, status=201)

    desired = SharedConfig(
        settings=Settings(archived=False),
        labels=[Label(name="bug", color="d73a49")],
    )

    [plan] = await plan_repos(fake_gh.client, [("org/revive", desired)])
    # Both unarchive AND post-unarchive changes are previewed upfront before confirmation.
    assert [(c.target, c.wave) for c in plan.actionable] == [("archived", -1), ("label:bug", 0)]

    reports: list[ApplyReport] = []
    await apply_plans([plan], reports)
    assert len(reports[0].applied) == 2
    writes = [(c.method, c.path) for c in fake_gh.calls if c.method != "GET"]
    assert writes == [("PATCH", "/repos/org/revive"), ("POST", "/repos/org/revive/labels")]
    assert fake_gh.calls_to("PATCH", "/repos/org/revive")[0].json_body == {"archived": False}


async def test_unarchive_failure_skips_subsequent_waves(fake_gh: FakeGitHub) -> None:
    """If WAVE_UNARCHIVE fails, higher-wave writes are skipped cleanly."""
    fake_gh.on("GET", "/repos/org/revive", make_repo_payload("org/revive", archived=True))
    fake_gh.on("GET", "/repos/org/revive/labels", [])
    fake_gh.on("PATCH", "/repos/org/revive", {"message": "Forbidden"}, status=403)
    fake_gh.on("POST", "/repos/org/revive/labels", {}, status=201)

    desired = SharedConfig(
        settings=Settings(archived=False),
        labels=[Label(name="bug", color="d73a49")],
    )

    [plan] = await plan_repos(fake_gh.client, [("org/revive", desired)])
    reports: list[ApplyReport] = []
    await apply_plans([plan], reports)
    assert len(reports[0].failed) == 2
    assert "skipped because unarchiving failed" in reports[0].failed[1][1]
    assert fake_gh.calls_to("POST", "/repos/org/revive/labels") == []


async def test_missing_repo_warns_when_archived_true_and_blocks_fork_only_ruleset(
    fake_gh: FakeGitHub,
) -> None:
    """Missing repos warn when archived=True and diagnose fork-only rulesets before creating."""
    desired = SharedConfig(
        settings=Settings(private=True, archived=True),
        rulesets=[
            {
                "name": "branch",
                "rules": [
                    {"type": "update", "parameters": {"update_allows_fetch_and_merge": True}}
                ],
            }
        ],
    )

    [plan] = await plan_repos(fake_gh.client, [("org/brand-new", desired)])
    assert len(plan.warnings) == 1
    assert "immediately archived" in plan.warnings[0]
    assert isinstance(plan.actionable[0].after, dict)
    assert plan.actionable[0].after["archived"] is True
    assert len(plan.problems) == 1
    assert "update_allows_fetch_and_merge" in (plan.problems[0].error or "")


async def test_apply_plans_respects_wave_order_and_skips_archive_on_prior_failure() -> None:
    """Wave 0 runs before Wave 1; WAVE_ARCHIVE runs last and skips if an earlier wave failed."""
    order: list[str] = []

    async def step(name: str) -> None:
        order.append(name)

    plan_ok = Plan(
        "org/ok",
        [
            Change(
                "settings",
                Action.UPDATE,
                "archived",
                before=False,
                after=True,
                apply=lambda: step("archive"),
                wave=WAVE_ARCHIVE,
            ),
            Change(
                "autolinks",
                Action.CREATE,
                "a",
                None,
                "a",
                lambda: step("follow_up"),
                wave=WAVE_FOLLOW_UP,
            ),
            Change("autolinks", Action.DELETE, "a", "a", None, lambda: step("delete"), wave=0),
        ],
    )
    reports: list[ApplyReport] = []
    await apply_plans([plan_ok], reports)
    assert order == ["delete", "follow_up", "archive"]

    # Now fail wave 0 -> archive must be skipped
    archive_called = False

    async def boom() -> None:
        raise GitHubError(500, {"message": "nope"})

    async def do_archive() -> None:
        nonlocal archive_called
        archive_called = True

    plan_fail = Plan(
        "org/fail",
        [
            Change("labels", Action.CREATE, "bug", None, "bug", boom, wave=0),
            Change(
                "settings",
                Action.UPDATE,
                "archived",
                before=False,
                after=True,
                apply=do_archive,
                wave=WAVE_ARCHIVE,
            ),
        ],
    )
    fail_reports: list[ApplyReport] = []
    await apply_plans([plan_fail], fail_reports)
    assert not archive_called
    assert len(fail_reports[0].failed) == 2
    assert "skipped archiving" in fail_reports[0].failed[1][1]


async def test_apply_plans_runs_repos_concurrently() -> None:
    """Multiple repo plans execute concurrently rather than one after another."""
    in_flight = 0
    peak = 0

    async def work() -> None:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1

    plans = [
        Plan(f"org/r{i}", [Change("labels", Action.CREATE, "bug", None, "bug", work)])
        for i in range(4)
    ]
    reports: list[ApplyReport] = []
    await apply_plans(plans, reports)
    assert peak == 4
    assert [r.plan.title for r in reports] == [f"org/r{i}" for i in range(4)]


def test_describe_failure_keeps_traceback_only_for_unexpected_bugs() -> None:
    """Expected failures summarize to one line; unexpected bugs include traceback."""
    assert "\n" not in describe_failure(ConfigError("bad config"))
    assert "\n" not in describe_failure(GitHubError(422, {"message": "invalid"}))
    try:
        msg = "surprise"
        raise RuntimeError(msg)  # noqa: TRY301
    except RuntimeError as exc:
        rendered = describe_failure(exc)
    assert "RuntimeError: surprise" in rendered
    assert "Traceback" in rendered


async def test_apply_follow_up_failure_mentions_repo_was_created(fake_gh: FakeGitHub) -> None:
    """If a follow-up write fails after repo creation, the error states the repo now exists."""
    fake_gh.on("GET", "/users/org", {"login": "org", "type": "Organization"})
    fake_gh.on(
        "POST",
        "/orgs/org/repos",
        make_repo_payload("org/partial", is_org=True, size=0),
        status=201,
    )
    fake_gh.on("GET", "/repos/org/partial/labels", [])
    fake_gh.on("POST", "/repos/org/partial/labels", {"message": "Validation Failed"}, status=422)

    desired = SharedConfig(
        settings=Settings(private=True),
        labels=[Label(name="bug", color="d73a49")],
    )
    [plan] = await plan_repos(fake_gh.client, [("org/partial", desired)])
    reports: list[ApplyReport] = []
    await apply_plans([plan], reports)
    assert len(reports[0].failed) == 1
    assert "was created" in reports[0].failed[0][1]


async def test_apply_plans_cancels_siblings_on_fleet_fatal() -> None:
    """A FLEET_FATAL (401) cancels and drains sibling tasks before propagating."""
    sibling_cancelled = False

    async def _slow_sibling() -> None:
        nonlocal sibling_cancelled
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            sibling_cancelled = True
            raise

    async def _fatal() -> None:
        await asyncio.sleep(0.01)
        raise BadCredentialsError(401, {"message": "Bad credentials"})

    plans = [
        Plan("org/slow", [Change("labels", Action.CREATE, "a", None, "a", _slow_sibling)]),
        Plan("org/fatal", [Change("labels", Action.CREATE, "b", None, "b", _fatal)]),
    ]
    reports: list[ApplyReport] = []
    with pytest.raises(BadCredentialsError):
        await apply_plans(plans, reports)
    assert sibling_cancelled is True
