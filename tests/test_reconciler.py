# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for Change rendering and the async reconciliation engine (waves, create, archive, E2E)."""

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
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
from repo_management.changes import REDACTED, WAVE_ARCHIVE, WAVE_FOLLOW_UP, Action, Change
from repo_management.client import (
    AsyncGitHubClient,
    BadCredentialsError,
    ClientOptions,
    GitHubError,
)
from repo_management.config import (
    ConfigError,
    Environment,
    Label,
    Secret,
    Settings,
    SharedConfig,
    Variable,
    Webhook,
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
from repo_management.ruleset import Ruleset


async def _noop() -> None:
    pass


# --- Change model & rendering (folded from test_changes.py) -----------------------------


@dataclass(frozen=True)
class _DescribeCase:
    change: Change
    contains: tuple[str, ...]
    unresolved: bool = False
    excludes: tuple[str, ...] = ()


@pytest.mark.parametrize(
    "case",
    [
        _DescribeCase(
            Change("labels", Action.CREATE, "label:bug", None, {"color": "red"}, _noop),
            ("+ [labels] label:bug = ", "color"),
        ),
        _DescribeCase(
            Change("settings", Action.UPDATE, "description", "old", "new", _noop),
            ("~ [settings] description: 'old' -> 'new'",),
        ),
        _DescribeCase(
            Change("labels", Action.DELETE, "label:old", {"color": "x"}, None, _noop),
            ("- [labels] label:old (was ",),
        ),
        _DescribeCase(
            Change("secrets", Action.UPDATE, "secret:TOK", "real", "value", _noop, secret=True),
            (REDACTED,),
            excludes=("real", "value"),
        ),
        _DescribeCase(
            Change("variables", Action.UPDATE, "variable:REGION", None, None, _noop, error="unset"),
            ("! [variables] variable:REGION: unset",),
            unresolved=True,
        ),
    ],
)
def test_change_describe_and_unresolved(case: _DescribeCase) -> None:
    """Change.describe renders create/update/delete/redacted/diagnostic lines accurately."""
    assert case.change.unresolved is case.unresolved
    rendered = case.change.describe()
    for needle in case.contains:
        assert needle in rendered
    for forbidden in case.excludes:
        assert forbidden not in rendered


async def test_change_diagnostic_invariants_and_apply() -> None:
    """Diagnostics carry no payload and refuse apply(); normal changes invoke apply."""
    diag = Change.diagnostic("variables", "variable:REGION", "env FOO not set")
    assert diag.unresolved
    assert (diag.before, diag.after, diag.preflight) == (None, None, None)
    assert diag.describe() == "! [variables] variable:REGION: env FOO not set"
    with pytest.raises(RuntimeError):
        await diag.apply()
    with pytest.raises(ValueError, match="diagnostic"):
        Change("variables", Action.UPDATE, "variable:X", "old", None, _noop, error="unset")

    ran: list[int] = []

    async def _record() -> None:
        ran.append(1)

    await Change("x", Action.CREATE, "t", None, None, _record).apply()
    assert ran == [1]


# --- Manager registry, plan_repo & failure formatting -----------------------------------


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


async def test_plan_repo_aggregates_and_propagates_secret_flags(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """plan_repo runs managers concurrently and threads force_secrets and source_secrets."""
    repo = make_repo(description="old", topics=[])
    changes = await plan_repo(
        fake_gh.client, repo, SharedConfig(settings=Settings(description="new", topics=["x"]))
    )
    assert {c.target for c in changes} == {"settings", "topics"}

    monkeypatch.setenv("TOK_SRC", "v")
    old, newer = datetime(2026, 6, 1, tzinfo=UTC), datetime(2026, 6, 2, tzinfo=UTC)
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
    expected = {(Action.UPDATE, "secret:TOK"), (Action.UPDATE, "environment:prod:secret:TOK")}
    forced = await plan_repo(fake_gh.client, make_repo(), desired, force_secrets=True)
    dated = await plan_repo(fake_gh.client, make_repo(), desired, source_secrets={"TOK_SRC": newer})
    assert {(c.action, c.target) for c in forced} == expected
    assert {(c.action, c.target) for c in dated} == expected


def _raise(exc: Exception) -> None:
    raise exc


def _capture_failure(exc: Exception) -> str:
    try:
        _raise(exc)
    except Exception as caught:  # noqa: BLE001
        return describe_failure(caught)
    return ""


@pytest.mark.parametrize(
    ("exc", "expect_traceback"),
    [
        (ConfigError("bad config"), False),
        (GitHubError(422, {"message": "invalid"}), False),
        (RuntimeError("surprise"), True),
    ],
)
def test_describe_failure(exc: Exception, expect_traceback: object) -> None:
    """Expected failures render to one line; unexpected bugs keep their traceback."""
    rendered = _capture_failure(exc)
    assert ("\n" in rendered) is expect_traceback
    assert ("Traceback" in rendered) is expect_traceback


# --- Error isolation, concurrency & waves -----------------------------------------------


async def test_plan_repos_isolates_errors_but_aborts_on_401(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manager and non-404 repo errors become diagnostics; 401 aborts the whole fleet."""
    fake_gh.on("GET", "/repos/org/denied", {"message": "Forbidden"}, status=403)
    fake_gh.on("GET", "/repos/org/ok", make_repo_payload("org/ok"))

    class _Good:
        domain = "labels"

        async def plan(self, *_args: object) -> list[Change]:
            return [Change("labels", Action.CREATE, "label:bug", None, "bug", _noop)]

    class _Bad:
        domain = "rulesets"

        async def plan(self, *_args: object) -> list[Change]:
            raise GitHubError(403, {"message": "Upgrade required"})

    monkeypatch.setattr(reconciler, "build_managers", lambda **_kw: [_Good(), _Bad()])
    plans = await plan_repos(
        fake_gh.client, [("org/denied", SharedConfig()), ("org/ok", SharedConfig())]
    )
    assert len(plans[0].problems) == 1
    assert [c.target for c in plans[1].actionable] == ["label:bug"]
    assert plans[1].problems[0].domain == "rulesets"

    fake_gh.on("GET", "/repos/org/auth", {"message": "Bad credentials"}, status=401)
    with pytest.raises(BadCredentialsError):
        await plan_repos(fake_gh.client, [("org/auth", SharedConfig())])


async def test_apply_plans_waves_concurrency_and_fleet_fatal() -> None:
    """Waves run in order, prior failures skip archive, repos run concurrently, 401 drains all."""
    order: list[str] = []

    async def _step(name: str) -> None:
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
                apply=lambda: _step("archive"),
                wave=WAVE_ARCHIVE,
            ),
            Change(
                "autolinks",
                Action.CREATE,
                "a",
                None,
                "a",
                lambda: _step("follow"),
                wave=WAVE_FOLLOW_UP,
            ),
            Change("autolinks", Action.DELETE, "a", "a", None, lambda: _step("delete"), wave=0),
        ],
    )
    reports: list[ApplyReport] = []
    await apply_plans([Plan("org/empty", []), plan_ok], reports)
    assert order == ["delete", "follow", "archive"]
    assert reports[0].applied == []

    archive_called = False

    async def _boom() -> None:
        raise GitHubError(500, {"message": "nope"})

    async def _do_archive() -> None:
        nonlocal archive_called
        archive_called = True

    fail_reports: list[ApplyReport] = []
    await apply_plans(
        [
            Plan(
                "org/fail",
                [
                    Change("labels", Action.CREATE, "bug", None, "bug", _boom, wave=0),
                    Change(
                        "settings",
                        Action.UPDATE,
                        "archived",
                        before=False,
                        after=True,
                        apply=_do_archive,
                        wave=WAVE_ARCHIVE,
                    ),
                ],
            )
        ],
        fail_reports,
    )
    assert not archive_called
    assert "skipped archiving" in fail_reports[0].failed[1][1]

    in_flight = peak = 0

    async def _work() -> None:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1

    conc_reports: list[ApplyReport] = []
    await apply_plans(
        [
            Plan(f"org/r{i}", [Change("labels", Action.CREATE, "bug", None, "bug", _work)])
            for i in range(4)
        ],
        conc_reports,
    )
    assert peak == 4
    assert [r.plan.title for r in conc_reports] == [f"org/r{i}" for i in range(4)]

    sibling_cancelled = False

    async def _slow() -> None:
        nonlocal sibling_cancelled
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            sibling_cancelled = True
            raise

    async def _fatal() -> None:
        await asyncio.sleep(0.01)
        raise BadCredentialsError(401, {"message": "Bad credentials"})

    with pytest.raises(BadCredentialsError):
        await apply_plans(
            [
                Plan("org/slow", [Change("labels", Action.CREATE, "a", None, "a", _slow)]),
                Plan("org/fatal", [Change("labels", Action.CREATE, "b", None, "b", _fatal)]),
            ],
            [],
        )
    assert sibling_cancelled is True


# --- Archived repository handling -------------------------------------------------------


@dataclass(frozen=True)
class _ArchiveCase:
    archived_setting: bool | None = None
    patch_status: int = 200
    warnings: int = 0
    note: str | None = None
    targets: tuple[tuple[str, int], ...] = ()


@pytest.mark.parametrize(
    "case",
    [
        _ArchiveCase(warnings=1),
        _ArchiveCase(archived_setting=True, note="archived"),
        _ArchiveCase(archived_setting=False, targets=(("archived", -1), ("label:bug", 0))),
        _ArchiveCase(
            archived_setting=False, patch_status=403, targets=(("archived", -1), ("label:bug", 0))
        ),
    ],
)
async def test_archived_repo_modes(fake_gh: FakeGitHub, case: _ArchiveCase) -> None:
    """Archived repos honor unmanaged warning, explicit archived=True, and unarchive wave gating."""
    fake_gh.on("GET", "/repos/org/r", make_repo_payload("org/r", archived=True))
    fake_gh.on("GET", "/repos/org/r/labels", [])
    fake_gh.on(
        "PATCH",
        "/repos/org/r",
        make_repo_payload("org/r", archived=False)
        if case.patch_status == 200
        else {"message": "Forbidden"},
        status=case.patch_status,
    )
    fake_gh.on("POST", "/repos/org/r/labels", {}, status=201)

    desired = SharedConfig(
        settings=Settings(archived=case.archived_setting),
        labels=[Label(name="bug", color="d73a49")],
    )
    [plan] = await plan_repos(fake_gh.client, [("org/r", desired)])
    assert len(plan.warnings) == case.warnings
    assert plan.note == case.note
    assert tuple((c.target, c.wave) for c in plan.actionable) == case.targets

    if case.archived_setting is not False:
        assert [c.path for c in fake_gh.calls] == ["/repos/org/r"]
        return

    reports: list[ApplyReport] = []
    await apply_plans([plan], reports)
    if case.patch_status == 200:
        assert len(reports[0].applied) == 2
        assert [(c.method, c.path) for c in fake_gh.calls if c.method != "GET"] == [
            ("PATCH", "/repos/org/r"),
            ("POST", "/repos/org/r/labels"),
        ]
    else:
        assert len(reports[0].failed) == 2
        assert "skipped because unarchiving failed" in reports[0].failed[1][1]
        assert fake_gh.calls_to("POST", "/repos/org/r/labels") == []


# --- Missing repository creation & diagnostics ------------------------------------------


@dataclass(frozen=True)
class _MissingCase:
    desired: SharedConfig
    actionable: int
    problem: str | None = None
    preflight: str | None = None
    warn: bool = False


@pytest.mark.parametrize(
    "case",
    [
        _MissingCase(SharedConfig(), 0, problem="settings.visibility", preflight="problem"),
        _MissingCase(SharedConfig(settings=Settings(private=False)), 1),
        _MissingCase(SharedConfig(settings=Settings(visibility="internal")), 1),
        _MissingCase(
            SharedConfig(
                settings=Settings(private=True),
                secrets=[Secret(name="TOK", value_from_env="MISS_SEC")],
            ),
            1,
            preflight="MISS_SEC",
        ),
        _MissingCase(
            SharedConfig(
                settings=Settings(private=True),
                webhooks=[
                    Webhook(
                        url="https://example.com/h", events=["push"], secret_from_env="MISS_HOOK"
                    )
                ],
            ),
            1,
            preflight="MISS_HOOK",
        ),
        _MissingCase(
            SharedConfig(
                settings=Settings(private=True),
                variables=[
                    Variable(name="OLD", absent=True),
                    Variable(name="R", value_from_env="MISS_VAR"),
                ],
                environments=[
                    Environment(
                        name="prod",
                        variables=[
                            Variable(name="OE", absent=True),
                            Variable(name="S", value_from_env="MISS_EVAR"),
                        ],
                    )
                ],
            ),
            1,
            problem="MISS_VAR",
            preflight="problem",
        ),
        _MissingCase(
            SharedConfig(
                settings=Settings(private=True, archived=True),
                rulesets=[
                    Ruleset.model_validate({"name": "old", "absent": True}),
                    Ruleset.model_validate(
                        {
                            "name": "branch",
                            "rules": [
                                {
                                    "type": "update",
                                    "parameters": {"update_allows_fetch_and_merge": True},
                                }
                            ],
                        }
                    ),
                ],
            ),
            1,
            problem="update_allows_fetch_and_merge",
            preflight="problem",
            warn=True,
        ),
    ],
)
async def test_missing_repo_planning_and_preflight(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, case: _MissingCase
) -> None:
    """Missing repos validate visibility, variables, fork-only rulesets, warnings, and preflight."""
    for name in ("MISS_SEC", "MISS_HOOK", "MISS_VAR", "MISS_EVAR"):
        monkeypatch.delenv(name, raising=False)

    [plan] = await plan_repos(fake_gh.client, [("org/new-svc", case.desired)])
    assert len(plan.actionable) == case.actionable
    assert bool(plan.warnings) is case.warn
    if case.problem is None:
        assert plan.problems == []
    else:
        assert any(case.problem in (p.error or "") for p in plan.problems)

    reason = preflight_plan(plan)
    if case.preflight is None:
        assert reason is None
    else:
        assert reason is not None
        assert case.preflight in reason


async def test_missing_repo_follow_up_failures_report_repo_was_created(fake_gh: FakeGitHub) -> None:
    """Follow-up planning and write failures both report that the repo was already created."""
    desired = SharedConfig(
        settings=Settings(private=True), labels=[Label(name="bug", color="d73a49")]
    )

    fake_gh.on("GET", "/users/org", {"login": "org", "type": "Organization"})
    fake_gh.on(
        "POST", "/orgs/org/repos", make_repo_payload("org/partial", is_org=True, size=0), status=201
    )
    fake_gh.on("GET", "/repos/org/partial/labels", [])
    fake_gh.on("POST", "/repos/org/partial/labels", {"message": "Validation Failed"}, status=422)
    [plan] = await plan_repos(fake_gh.client, [("org/partial", desired)])
    reports: list[ApplyReport] = []
    await apply_plans([plan], reports)
    assert "was created" in reports[0].failed[0][1]

    fake2 = FakeGitHub()
    fake2.on("GET", "/users/org", {"login": "org", "type": "Organization"})
    fake2.on("POST", "/orgs/org/repos", make_repo_payload("org/plan-fail", is_org=True), status=201)
    fake2.on("GET", "/repos/org/plan-fail/labels", {"message": "Forbidden"}, status=403)
    [plan2] = await plan_repos(fake2.client, [("org/plan-fail", desired)])
    reports2: list[ApplyReport] = []
    await apply_plans([plan2], reports2)
    assert "was created, but follow-up planning failed" in reports2[0].failed[0][1]


# --- Stateful in-memory GitHub for realistic E2E fleet scenarios ------------------------


class _StatefulGitHub:
    """Minimal stateful GitHub mock supporting create, settings, topics, labels, and secrets."""

    def __init__(self, initial_repos: dict[str, dict[str, Any]]) -> None:
        self.repos = initial_repos
        self.labels: dict[str, list[dict[str, Any]]] = {k: [] for k in initial_repos}
        self.secrets: dict[str, list[dict[str, Any]]] = {k: [] for k in initial_repos}
        _, self._pub = make_public_key()

    def client(self) -> AsyncGitHubClient:
        """Build a fresh AsyncGitHubClient (fresh cache) against the shared in-memory state."""
        return AsyncGitHubClient(
            "test-token",
            options=ClientOptions(base_backoff=0.0),
            transport=httpx.MockTransport(self._handle),
        )

    def _handle(self, req: httpx.Request) -> httpx.Response:
        path, method = req.url.path, req.method.upper()
        body = json.loads(req.content) if req.content else None
        if path == "/users/org":
            return httpx.Response(200, json={"login": "org", "type": "Organization"})
        if method == "POST" and path == "/orgs/org/repos" and isinstance(body, dict):
            full = f"org/{body['name']}"
            self.repos[full] = make_repo_payload(
                full,
                is_org=True,
                size=0,
                private=body.get("private", True),
                description=body.get("description", ""),
                default_branch="main",
            )
            self.labels[full] = []
            self.secrets[full] = []
            return httpx.Response(201, json=self.repos[full])
        parts = path.strip("/").split("/")
        if len(parts) < 3 or parts[0] != "repos":
            return httpx.Response(404, json={"message": "Not Found"})
        full, rest = f"{parts[1]}/{parts[2]}", parts[3:]
        if full not in self.repos:
            return httpx.Response(404, json={"message": "Not Found"})
        return self._handle_repo(full, tuple(rest), method, body)

    def _handle_repo(
        self,
        full: str,
        rest: tuple[str, ...],
        method: str,
        body: Any,  # noqa: ANN401
    ) -> httpx.Response:
        status, payload = 404, {"message": "Not Found"}
        if not rest and method == "GET":
            status, payload = 200, self.repos[full]
        elif not rest and method == "PATCH":
            self.repos[full].update(body)
            status, payload = 200, self.repos[full]
        elif rest == ("topics",) and method == "PUT":
            self.repos[full]["topics"] = body["names"]
            status, payload = 200, {"names": body["names"]}
        elif rest == ("labels",) and method == "GET":
            status, payload = 200, self.labels[full]
        elif rest == ("labels",) and method == "POST":
            self.labels[full].append(body)
            status, payload = 201, body
        elif rest == ("actions", "secrets") and method == "GET":
            status, payload = 200, {"secrets": self.secrets[full]}
        elif rest == ("actions", "secrets", "public-key"):
            status, payload = 200, self._pub
        elif len(rest) == 3 and rest[:2] == ("actions", "secrets") and method == "PUT":
            self.secrets[full].append(make_secret_item(rest[2]))
            return httpx.Response(201)
        return httpx.Response(status, json=payload)


async def test_e2e_fleet_create_converge_and_replan_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Create missing repo + update drifted repo + keep archived -> fresh re-plan is 0 changes."""
    monkeypatch.setenv("API_TOK", "super-secret-value")
    server = _StatefulGitHub(
        {
            "org/existing": make_repo_payload(
                "org/existing", is_org=True, description="old", topics=["legacy"]
            ),
            "org/frozen": make_repo_payload("org/frozen", is_org=True, archived=True),
        }
    )
    targets = [
        (
            "org/new-svc",
            SharedConfig(
                settings=Settings(private=True, description="brand new", default_branch="main"),
                labels=[Label(name="bug", color="d73a49", description="")],
                secrets=[Secret(name="API_TOK", value_from_env="API_TOK")],
            ),
        ),
        (
            "org/existing",
            SharedConfig(
                settings=Settings(description="converged", topics=["python"]),
                labels=[Label(name="bug", color="d73a49", description="")],
            ),
        ),
        (
            "org/frozen",
            SharedConfig(
                settings=Settings(archived=True), labels=[Label(name="bug", color="d73a49")]
            ),
        ),
    ]

    async with server.client() as gh:
        plans = await plan_repos(gh, targets)
        assert [c.action for c in plans[0].actionable] == [Action.CREATE]
        assert {c.target for c in plans[1].actionable} == {"settings", "topics", "label:bug"}
        assert plans[2].changes == []
        assert plans[2].note == "archived"
        assert all(preflight_plan(p) is None for p in plans)
        reports: list[ApplyReport] = []
        await apply_plans(plans, reports)
        assert all(r.failed == [] for r in reports)

    async with server.client() as gh_replan:
        replan = await plan_repos(gh_replan, targets)
        assert [p.changes for p in replan] == [[], [], []]
        assert replan[2].note == "archived"


async def test_e2e_unarchive_converge_and_replan_idempotency() -> None:
    """An archived repo with settings.archived: false unarchives, reconciles, and converges."""
    server = _StatefulGitHub(
        {
            "org/revive": make_repo_payload(
                "org/revive", is_org=True, archived=True, description="stale"
            )
        }
    )
    desired = SharedConfig(
        settings=Settings(archived=False, description="revived"),
        labels=[Label(name="bug", color="d73a49", description="")],
    )
    async with server.client() as gh:
        [plan] = await plan_repos(gh, [("org/revive", desired)])
        assert [c.target for c in plan.actionable] == ["archived", "settings", "label:bug"]
        reports: list[ApplyReport] = []
        await apply_plans([plan], reports)
        assert reports[0].failed == []
        assert len(reports[0].applied) == 3

    async with server.client() as gh_replan:
        [replan] = await plan_repos(gh_replan, [("org/revive", desired)])
        assert replan.changes == []
