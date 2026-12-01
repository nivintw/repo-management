# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the reconciliation engine."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import NoReturn
from unittest.mock import MagicMock

import pytest
from conftest import make_environment, make_secret
from github import BadCredentialsException, Github, GithubException

from repo_management import reconciler
from repo_management.changes import Action, Change
from repo_management.config import ConfigError, Environment, Secret, Settings, SharedConfig
from repo_management.managers import build_managers
from repo_management.reconciler import (
    ApplyReport,
    Plan,
    apply_plans,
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


def test_plan_repo_aggregates_managers(repo: MagicMock) -> None:
    """plan_repo collects changes from every manager that has work."""
    repo.description = "old"
    repo.get_topics.return_value = []
    desired = SharedConfig(settings=Settings(description="new", topics=["x"]))

    changes = plan_repo(repo, desired)

    targets = {c.target for c in changes}
    assert "settings" in targets
    assert "topics" in targets


def test_plan_repo_force_secrets_repushes(repo: MagicMock) -> None:
    """force_secrets threads through build_managers so existing secrets are re-pushed."""
    repo.get_secrets.return_value = [make_secret("EXISTING")]
    desired = SharedConfig(secrets=[Secret(name="EXISTING", value="v")])

    assert plan_repo(repo, desired) == []
    assert [c.action for c in plan_repo(repo, desired, force_secrets=True)] == [Action.UPDATE]


def test_plan_repo_force_secrets_reaches_environment_secrets(repo: MagicMock) -> None:
    """force_secrets also reaches an existing environment's secrets through build_managers."""
    env = make_environment("prod")
    env.get_secrets.return_value = [make_secret("EXISTING")]
    repo.get_environments.return_value = [env]
    desired = SharedConfig(
        environments=[Environment(name="prod", secrets=[Secret(name="EXISTING", value="v")])]
    )

    assert plan_repo(repo, desired) == []
    changes = plan_repo(repo, desired, force_secrets=True)
    assert [(c.action, c.target) for c in changes] == [
        (Action.UPDATE, "environment:prod:secret:EXISTING")
    ]


@pytest.mark.parametrize(("source_day", "repushed"), [(2, True), (1, False)])
def test_plan_repo_source_timestamps_reach_environment_secrets(
    repo: MagicMock, monkeypatch: pytest.MonkeyPatch, source_day: int, *, repushed: bool
) -> None:
    """Through build_managers, a newer source re-pushes an environment secret; equal doesn't."""
    monkeypatch.setenv("TOK_SRC", "v")
    env = make_environment("prod")
    env.get_secrets.return_value = [make_secret("TOK", datetime(2026, 6, 1, tzinfo=UTC))]
    repo.get_environments.return_value = [env]
    desired = SharedConfig(
        environments=[
            Environment(name="prod", secrets=[Secret(name="TOK", value_from_env="TOK_SRC")])
        ]
    )
    stamps = {"TOK_SRC": datetime(2026, 6, source_day, tzinfo=UTC)}

    changes = plan_repo(repo, desired, source_secrets=stamps)

    assert [c.action for c in changes] == ([Action.UPDATE] if repushed else [])


def _fake_manager(domain: str, outcome: list[Change] | Exception) -> Callable[[], MagicMock]:
    """A manager stand-in whose plan() returns ``outcome`` or raises it."""

    def build() -> MagicMock:
        manager = MagicMock(domain=domain)
        if isinstance(outcome, Exception):
            manager.plan.side_effect = outcome
        else:
            manager.plan.return_value = outcome
        return manager

    return build


def _label_change(name: str, writes: list[str] | None = None) -> Change:
    log = writes if writes is not None else []
    return Change("labels", Action.CREATE, f"label:{name}", None, name, lambda: log.append(name))


def _use_managers(monkeypatch: pytest.MonkeyPatch, *builders: Callable[[], MagicMock]) -> None:
    monkeypatch.setattr(reconciler, "build_managers", lambda **_kw: [build() for build in builders])


def _targets(*names: str) -> list[tuple[str, SharedConfig]]:
    return [(name, SharedConfig()) for name in names]


@pytest.mark.parametrize(
    "failure",
    [
        GithubException(403, {"message": "Upgrade required"}),
        ValueError("no bypass actor 'platform'"),
        KeyError("missing"),
        TypeError("expected a file"),
    ],
    ids=lambda exc: type(exc).__name__,
)
def test_plan_repos_isolates_a_failing_manager(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """A manager that raises yields a diagnostic for its domain while the others still plan."""
    _use_managers(
        monkeypatch,
        _fake_manager("labels", [_label_change("bug")]),
        _fake_manager("rulesets", failure),
        _fake_manager(
            "webhooks", [Change("webhooks", Action.CREATE, "webhook:x", None, "x", lambda: None)]
        ),
    )
    monkeypatch.setattr(reconciler, "get_repo", lambda _client, name: name)

    (plan,) = plan_repos(MagicMock, _targets("o/a"))

    assert [c.target for c in plan.actionable] == ["label:bug", "webhook:x"]
    (problem,) = plan.problems
    assert problem.domain == "rulesets"
    assert type(failure).__name__ in str(problem.error)
    assert problem.describe().startswith("! [rulesets]")


def test_plan_repos_isolates_a_repo_that_cannot_be_fetched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repo whose fetch fails gets a [repo] diagnostic; repos before and after plan normally."""

    def fetch(_client: object, name: str) -> str:
        if name == "o/gone":
            msg = f"cannot access repository {name!r}"
            raise ConfigError(msg)
        return name

    _use_managers(monkeypatch, _fake_manager("labels", [_label_change("bug")]))
    monkeypatch.setattr(reconciler, "get_repo", fetch)

    plans = plan_repos(MagicMock, _targets("o/first", "o/gone", "o/last"))

    assert [plan.title for plan in plans] == ["o/first", "o/gone", "o/last"]
    assert [bool(plan.problems) for plan in plans] == [False, True, False]
    assert [len(plan.actionable) for plan in plans] == [1, 0, 1]
    (problem,) = plans[1].problems
    assert problem.domain == "repo"
    assert "o/gone" in str(problem.error)


def test_plan_repos_returns_plans_in_target_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plans come back in target order even when later repos finish first."""

    def fetch(_client: object, name: str) -> str:
        if name == "o/slow":
            time.sleep(0.2)
        return name

    monkeypatch.setattr(reconciler, "get_repo", fetch)
    monkeypatch.setattr(reconciler, "plan_repo", lambda repo, *_a, **_kw: [_label_change(repo)])
    names = ["o/slow", "o/b", "o/c", "o/d"]

    plans = plan_repos(MagicMock, _targets(*names))

    assert [plan.title for plan in plans] == names
    assert [plan.changes[0].target for plan in plans] == [f"label:{n}" for n in names]


def test_plan_repos_gives_each_worker_thread_its_own_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every thread that plans uses a client from connect() that no other thread touches."""
    lock = threading.Lock()
    created: list[Github] = []
    used_by: dict[int, set[int]] = {}
    gate = threading.Barrier(2, timeout=5)

    def connect() -> Github:
        client = MagicMock()
        with lock:
            created.append(client)
        return client

    def fetch(client: object, name: str) -> str:
        with lock:
            used_by.setdefault(threading.get_ident(), set()).add(id(client))
        if name in {"o/a", "o/b"}:
            gate.wait()  # forces two repos onto two different threads at once
        return name

    _use_managers(monkeypatch)
    monkeypatch.setattr(reconciler, "get_repo", fetch)

    plans = plan_repos(connect, _targets("o/a", "o/b", "o/c", "o/d"))

    assert [plan.title for plan in plans] == ["o/a", "o/b", "o/c", "o/d"]
    assert len(used_by) >= 2
    assert all(len(clients) == 1 for clients in used_by.values())
    assert len(created) == len(used_by)
    assert len({client for clients in used_by.values() for client in clients}) == len(created)


def test_plan_repos_lets_a_rejected_token_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejected token ends the run instead of becoming a per-repo diagnostic."""

    def fetch(_client: object, _name: str) -> str:
        raise BadCredentialsException(401, {"message": "Bad credentials"})

    monkeypatch.setattr(reconciler, "get_repo", fetch)

    with pytest.raises(BadCredentialsException):
        plan_repos(MagicMock, _targets("o/a", "o/b"))


def test_plan_repos_lets_a_rejected_token_escape_from_a_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected token raised mid-plan is not downgraded to a manager diagnostic."""
    _use_managers(
        monkeypatch,
        _fake_manager("labels", BadCredentialsException(401, {"message": "Bad credentials"})),
    )
    monkeypatch.setattr(reconciler, "get_repo", lambda _client, name: name)

    with pytest.raises(BadCredentialsException):
        plan_repos(MagicMock, _targets("o/a"))


def _capture_source_secrets(monkeypatch: pytest.MonkeyPatch, fetched: MagicMock) -> list[object]:
    """Stub the GitHub boundary and capture the source secrets each repo's plan receives."""
    monkeypatch.setattr(reconciler, "source_secret_timestamps", fetched)
    monkeypatch.setattr(reconciler, "get_repo", lambda _client, name: name)
    seen: list[object] = []
    monkeypatch.setattr(
        reconciler,
        "plan_repo",
        lambda _repo, _cfg, *, source_secrets=None, **_: seen.append(source_secrets) or [],
    )
    return seen


def test_plan_repos_reads_source_secret_timestamps_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The source secret timestamps are read once and shared by every repo's plan."""
    stamps = {"TOKEN_SRC": datetime(2026, 6, 1, tzinfo=UTC)}
    fetched = MagicMock(return_value=stamps)
    seen = _capture_source_secrets(monkeypatch, fetched)
    config = SharedConfig(secrets=[Secret(name="T", value_from_env="TOKEN_SRC")])

    plan_repos(MagicMock, [("o/r1", config), ("o/r2", config)])

    fetched.assert_called_once()
    assert seen == [stamps, stamps]


def test_plan_repos_reads_source_timestamps_for_environment_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An env-sourced environment secret alone is enough to read the source timestamps."""
    fetched = MagicMock(return_value={})
    _capture_source_secrets(monkeypatch, fetched)
    config = SharedConfig(
        environments=[
            Environment(name="prod", secrets=[Secret(name="T", value_from_env="TOKEN_SRC")])
        ],
    )

    plan_repos(MagicMock, [("o/r1", config)])

    fetched.assert_called_once()


def test_plan_repos_skips_source_read_when_nothing_would_use_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inline-only secrets, or --force-secrets, mean no source-timestamp read."""
    fetched = MagicMock(return_value={})
    seen = _capture_source_secrets(monkeypatch, fetched)
    inline = SharedConfig(secrets=[Secret(name="T", value="literal")])
    env_sourced = SharedConfig(secrets=[Secret(name="T", value_from_env="TOKEN_SRC")])

    plan_repos(MagicMock, [("o/r1", inline)])
    plan_repos(MagicMock, [("o/r1", env_sourced)], force_secrets=True)

    fetched.assert_not_called()
    assert seen == [{}, {}]


def test_apply_plan_invokes_each_change() -> None:
    """apply_plans calls apply() on every change in order."""
    calls: list[str] = []
    plan = Plan(
        "o/r",
        [
            Change("x", Action.CREATE, "a", None, None, lambda: calls.append("a")),
            Change("x", Action.UPDATE, "b", None, None, lambda: calls.append("b")),
        ],
    )
    apply_plans([plan], [])
    assert calls == ["a", "b"]


class _NeverApply(BaseException):
    """Raised by a test diagnostic's apply; a ``BaseException`` so apply_plans can't absorb it."""


def _diagnostic(target: str) -> Change:
    def _raise() -> None:
        msg = "a diagnostic must never be applied"
        raise _NeverApply(msg)

    return Change("variables", Action.UPDATE, target, None, None, _raise, error="value unset")


def test_repo_plan_partitions_actionable_and_problems() -> None:
    """actionable/problems split real changes from unresolved-value diagnostics."""
    good = Change("settings", Action.UPDATE, "description", "old", "new", lambda: None)
    bad = _diagnostic("variable:REGION")
    plan = Plan("o/r", [good, bad])

    assert plan.actionable == [good]
    assert plan.problems == [bad]


def test_apply_plan_skips_diagnostics() -> None:
    """apply_plans applies actionable changes and never attempts a diagnostic."""
    calls: list[str] = []
    good = Change("x", Action.CREATE, "a", None, None, lambda: calls.append("a"))
    reports: list[ApplyReport] = []
    apply_plans([Plan("o/r", [good, _diagnostic("variable:X")])], reports)
    report = reports[0]
    assert calls == ["a"]
    assert report.failed == []


def _raiser(exc: Exception) -> Callable[..., NoReturn]:
    """A callable that raises ``exc`` whatever it's handed."""

    def _raise(*_args: object, **_kwargs: object) -> NoReturn:
        raise exc

    return _raise


def test_plan_repo_isolates_a_failing_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """One manager's plan() blowing up costs its own domain, not the other managers'."""
    ok = MagicMock(domain="labels")
    ok.plan.return_value = [Change("labels", Action.CREATE, "label:bug", None, "bug", lambda: None)]
    broken = MagicMock(domain="rulesets")
    broken.plan.side_effect = GithubException(403, {"message": "Upgrade required"})
    monkeypatch.setattr(reconciler, "build_managers", lambda **_kw: [broken, ok])

    changes = plan_repo(MagicMock(), SharedConfig())

    # The healthy domain still planned...
    assert [change.target for change in changes if not change.unresolved] == ["label:bug"]
    # ...and the broken one degraded to a diagnostic naming its own domain and its type.
    (problem,) = [change for change in changes if change.unresolved]
    assert problem.domain == "rulesets"
    assert "GithubException" in str(problem.error)


def test_plan_repo_isolates_an_unexpected_exception_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ValueError from a manager becomes a diagnostic that keeps its traceback."""
    broken = MagicMock(domain="rulesets")
    broken.plan.side_effect = ValueError("no bypass actor 'platform'")
    monkeypatch.setattr(reconciler, "build_managers", lambda **_kw: [broken])

    (problem,) = plan_repo(MagicMock(), SharedConfig())

    assert problem.unresolved
    assert "ValueError" in str(problem.error)
    assert "Traceback" in str(problem.error)


def test_plan_repo_keeps_an_expected_failure_to_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """An anticipated failure is fully described by its message, so it carries no traceback."""
    broken = MagicMock(domain="pages")
    broken.plan.side_effect = ConfigError("cannot access repository 'o/gone'")
    monkeypatch.setattr(reconciler, "build_managers", lambda **_kw: [broken])

    (problem,) = plan_repo(MagicMock(), SharedConfig())

    assert "ConfigError" in str(problem.error)
    assert "Traceback" not in str(problem.error)


def test_apply_plan_isolates_a_failing_change() -> None:
    """A failed write costs its own change; the repo's remaining changes still apply."""
    calls: list[str] = []
    plan = Plan(
        "o/r",
        [
            Change("labels", Action.CREATE, "label:a", None, None, lambda: calls.append("a")),
            Change(
                "webhooks",
                Action.CREATE,
                "webhook:x",
                None,
                None,
                _raiser(GithubException(403, {"message": "Must have admin rights"})),
            ),
            Change("labels", Action.CREATE, "label:b", None, None, lambda: calls.append("b")),
        ],
    )

    reports: list[ApplyReport] = []
    apply_plans([plan], reports)
    report = reports[0]

    # The webhooks 403 says nothing about labels, so both label writes still ran.
    assert calls == ["a", "b"]
    assert report.failed
    assert [change.target for change in report.applied] == ["label:a", "label:b"]
    (failed, error) = report.failed[0]
    assert failed.target == "webhook:x"
    assert "GithubException" in error


def test_apply_plan_reports_a_clean_run() -> None:
    """Every change applying cleanly reports ok with each change recorded."""
    plan = Plan("o/r", [Change("labels", Action.CREATE, "label:a", None, None, lambda: None)])

    reports: list[ApplyReport] = []
    apply_plans([plan], reports)
    report = reports[0]

    assert report.failed == []
    assert report.plan.title == "o/r"
    assert [change.target for change in report.applied] == ["label:a"]


def test_preflight_isolates_a_non_config_error() -> None:
    """A preflight raising something other than ConfigError holds back its plan with a traceback."""
    change = Change(
        "secrets",
        Action.CREATE,
        "secret:TOK",
        None,
        None,
        lambda: None,
        preflight=_raiser(ValueError("resolver blew up")),
    )

    reason = preflight_plan(Plan("o/r", [change]))

    assert reason is not None
    assert "ValueError" in reason
    assert "Traceback" in reason


def test_preflight_reports_an_expected_failure_without_a_traceback() -> None:
    """A missing env var is fully described by its message, so it stays a one-liner."""
    change = Change(
        "secrets",
        Action.CREATE,
        "secret:TOK",
        None,
        None,
        lambda: None,
        preflight=_raiser(ConfigError("environment variable 'TOK_SRC' is not set or is empty")),
    )

    reason = preflight_plan(Plan("o/r", [change]))

    assert reason is not None
    assert "TOK_SRC" in reason
    assert "Traceback" not in reason


def test_preflight_holds_back_a_plan_carrying_problems() -> None:
    """A plan with any diagnostic is held back before its payloads are even resolved."""
    resolved: list[str] = []
    change = Change(
        "secrets",
        Action.CREATE,
        "secret:TOK",
        None,
        None,
        lambda: None,
        preflight=lambda: resolved.append("TOK"),
    )

    reason = preflight_plan(Plan("o/r", [change, _diagnostic("variable:X")]))

    assert reason is not None
    assert "problem(s)" in reason
    assert resolved == []  # held back before any payload resolution


def test_preflight_clears_a_healthy_plan() -> None:
    """A plan whose payloads all resolve is cleared to write."""
    resolved: list[str] = []
    change = Change(
        "secrets",
        Action.CREATE,
        "secret:TOK",
        None,
        None,
        lambda: None,
        preflight=lambda: resolved.append("TOK"),
    )

    assert preflight_plan(Plan("o/r", [change])) is None
    assert resolved == ["TOK"]


def test_apply_plan_keeps_the_traceback_for_an_unanticipated_write_failure() -> None:
    """A change whose apply() raises an unexpected type keeps its traceback in the report.

    The write path deserves the same treatment as the plan path: a TypeError mid-apply is a bug
    in this tool, and flattening it to one line would cost the stack trace that explains it.
    """
    plan = Plan(
        "o/r",
        [
            Change("labels", Action.CREATE, "label:a", None, None, _raiser(TypeError("nope"))),
            Change(
                "webhooks",
                Action.CREATE,
                "webhook:x",
                None,
                None,
                _raiser(GithubException(403, {"message": "Must have admin rights"})),
            ),
        ],
    )

    reports: list[ApplyReport] = []
    apply_plans([plan], reports)
    report = reports[0]

    errors = {change.target: error for change, error in report.failed}
    assert "Traceback" in errors["label:a"]  # unanticipated -> keeps the stack
    assert "Traceback" not in errors["webhook:x"]  # anticipated -> one line
    assert "Must have admin rights" in errors["webhook:x"]  # the API's own message, not the repr


def test_apply_plan_attempts_every_change_after_a_failure() -> None:
    """A rejected write costs only itself; every other change still runs.

    Changes are independent, so a failure must stop neither a later change in the same section
    nor one in another section.
    """
    applied: list[str] = []
    plan = Plan(
        "o/r",
        [
            Change(
                "rulesets",
                Action.CREATE,
                "ruleset:new",
                None,
                None,
                _raiser(GithubException(422, {"message": "Upgrade to GitHub Team"})),
            ),
            Change(
                "rulesets",
                Action.DELETE,
                "ruleset:old",
                None,
                None,
                lambda: applied.append("ruleset:old"),
            ),
            Change("labels", Action.CREATE, "label:a", None, None, lambda: applied.append("a")),
        ],
    )

    reports: list[ApplyReport] = []
    apply_plans([plan], reports)
    report = reports[0]

    assert applied == ["ruleset:old", "a"]  # same section and other section both still ran
    assert [change.target for change in report.applied] == ["ruleset:old", "label:a"]
    assert [change.target for change, _ in report.failed] == ["ruleset:new"]


def test_apply_plan_lets_a_fleet_fatal_condition_escape() -> None:
    """A rejected token mid-apply ends the run; it must not be recorded as one failed change.

    It won't fix itself, so isolating it would only repeat the same failure for every remaining
    change in every remaining repository.
    """
    plan = Plan(
        "o/r",
        [
            Change(
                "labels",
                Action.CREATE,
                "label:a",
                None,
                None,
                _raiser(BadCredentialsException(401, {"message": "Bad credentials"})),
            )
        ],
    )

    with pytest.raises(BadCredentialsException):
        apply_plans([plan], [])


def test_plan_repo_lets_a_fleet_fatal_condition_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same contract on the plan side: a rejected token is the run's problem, not a domain's."""
    broken = MagicMock(domain="rulesets")
    broken.plan.side_effect = BadCredentialsException(401, {"message": "Bad credentials"})
    monkeypatch.setattr(reconciler, "build_managers", lambda **_kw: [broken])

    with pytest.raises(BadCredentialsException):
        plan_repo(MagicMock(), SharedConfig())


def test_preflight_lets_a_fleet_fatal_condition_escape() -> None:
    """A rejected token raised by a preflight ends the run instead of holding back one plan."""
    change = Change(
        "secrets",
        Action.CREATE,
        "secret:TOK",
        None,
        None,
        lambda: None,
        preflight=_raiser(BadCredentialsException(401, {"message": "Bad credentials"})),
    )

    with pytest.raises(BadCredentialsException):
        preflight_plan(Plan("o/r", [change]))


def test_plan_repos_raises_a_rejected_token_without_waiting_on_earlier_repos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected token from a later repo surfaces while an earlier repo is still being planned."""
    release = threading.Event()

    def fetch(_client: object, name: str) -> str:
        if name == "o/slow":
            release.wait(timeout=5)
        else:
            raise BadCredentialsException(401, {"message": "Bad credentials"})
        return name

    monkeypatch.setattr(reconciler, "get_repo", fetch)
    monkeypatch.setattr(reconciler, "build_managers", lambda **_kw: [])

    started = time.monotonic()
    with pytest.raises(BadCredentialsException):
        plan_repos(MagicMock, _targets("o/slow", "o/bad"))
    elapsed = time.monotonic() - started
    release.set()

    assert elapsed < 2


def test_a_worker_stuck_retrying_does_not_keep_the_process_alive() -> None:
    """A rejected token in one repo lets the process exit though another repo never finishes."""
    script = """
import subprocess
import sys
import threading
from github import BadCredentialsException
from repo_management import reconciler
from repo_management.config import SharedConfig

def fetch(_client, name):
    if name == "o/stuck":
        threading.Event().wait()  # a request that never comes back
    raise BadCredentialsException(401, {"message": "Bad credentials"})

reconciler.get_repo = fetch
reconciler.build_managers = lambda **_kw: []
try:
    reconciler.plan_repos(object, [("o/stuck", SharedConfig()), ("o/bad", SharedConfig())])
except BadCredentialsException:
    print("raised")
"""
    result = subprocess.run(  # noqa: S603 - runs this interpreter on a literal script
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=20, check=False
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "raised"
