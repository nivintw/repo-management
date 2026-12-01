# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Reconciliation engine: turn desired config into planned and applied changes.

Every repository, every manager within a repository, and every write is independent. A failed
manager or repository read becomes a ``!`` diagnostic, and that repository isn't written; a
failed write costs only itself. The rest of the run carries on and the CLI exits non-zero at
the end.
"""

from __future__ import annotations

import queue
import threading
import traceback
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from github import GithubException

from repo_management.changes import Change
from repo_management.client import FLEET_FATAL, api_message, get_repo, source_secret_timestamps
from repo_management.config import ConfigError
from repo_management.managers import build_managers
from repo_management.managers.projects import ProjectError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    from github import Github
    from github.Repository import Repository

    from repo_management.config import SharedConfig

# Each repo's plan is a chain of sequential API reads, so the run is latency-bound; planning
# several repos at once is what keeps a full run short.
_WORKERS = 8
# Failures whose message already says everything: an API rejection, a config or board problem,
# or a network error (`requests`' exceptions subclass OSError). Anything else is a bug here and
# keeps its traceback.
EXPECTED_FAILURES = (GithubException, ConfigError, ProjectError, OSError)


def summarize(exc: Exception) -> str:
    """One line naming the exception type and what GitHub or the code said."""
    detail = api_message(exc) if isinstance(exc, GithubException) else str(exc)
    return f"{type(exc).__name__}: {detail}"


def describe_failure(exc: Exception) -> str:
    """Render an exception for a diagnostic or a failed write; a bug keeps its traceback."""
    if isinstance(exc, EXPECTED_FAILURES):
        return summarize(exc)
    stack = "".join(traceback.format_exception(exc)).rstrip()
    return f"{summarize(exc)}\n{stack}"


def _contain(action: Callable[[], object]) -> str | None:
    """Run ``action``; return its failure described, or ``None`` if it succeeded.

    A rejected token is re-raised: it fails every repo alike, so it ends the run.
    """
    try:
        action()
    except FLEET_FATAL:
        raise
    except Exception as exc:  # noqa: BLE001 - one unit's failure must never stop the others
        return describe_failure(exc)
    return None


@dataclass
class Plan:
    """A titled list of changes: one repository's, or one Projects board's."""

    title: str
    changes: list[Change] = field(default_factory=list)

    @property
    def actionable(self) -> list[Change]:
        """The changes to apply — everything but diagnostics."""
        return [change for change in self.changes if not change.unresolved]

    @property
    def problems(self) -> list[Change]:
        """The diagnostics: anything that couldn't be worked out or can't take effect."""
        return [change for change in self.changes if change.unresolved]


@dataclass
class ApplyReport:
    """What happened to each write of one plan."""

    plan: Plan
    applied: list[Change] = field(default_factory=list)
    failed: list[tuple[Change, str]] = field(default_factory=list)

    @property
    def unconfirmed(self) -> int:
        """Writes not yet known to have landed or failed — non-zero only if interrupted."""
        return len(self.plan.actionable) - len(self.applied) - len(self.failed)


def plan_repo(
    repo: Repository,
    desired: SharedConfig,
    *,
    force_secrets: bool = False,
    source_secrets: Mapping[str, datetime] | None = None,
) -> list[Change]:
    """Every manager's changes for one repository; a manager that raises becomes a diagnostic."""
    changes: list[Change] = []
    for manager in build_managers(force_secrets=force_secrets, source_secrets=source_secrets):
        error = _contain(lambda manager=manager: changes.extend(manager.plan(repo, desired)))
        if error is not None:
            changes.append(Change.diagnostic(manager.domain, "plan", error))
    return changes


def plan_repos(
    connect: Callable[[], Github],
    targets: Sequence[tuple[str, SharedConfig]],
    *,
    force_secrets: bool = False,
) -> list[Plan]:
    """Plan each ``(repo, settings)`` target concurrently, returning plans in target order.

    ``connect`` builds a GitHub client; each worker thread gets its own, since a PyGithub client
    holds one stateful connection. A repo that can't be fetched or planned becomes a plan with
    one diagnostic.
    """
    read_timestamps = not force_secrets and any(
        secret.value_from_env is not None
        for _, desired in targets
        for secret in desired.all_secrets()
    )
    source_secrets = source_secret_timestamps(connect()) if read_timestamps else {}
    local = threading.local()

    def plan_one(target: tuple[str, SharedConfig]) -> Plan:
        name, desired = target
        if not hasattr(local, "client"):
            local.client = connect()
        changes: list[Change] = []
        error = _contain(
            lambda: changes.extend(
                plan_repo(
                    get_repo(local.client, name),
                    desired,
                    force_secrets=force_secrets,
                    source_secrets=source_secrets,
                )
            )
        )
        if error is not None:
            changes = [Change.diagnostic("repo", "plan", error)]
        return Plan(name, changes)

    return _run_concurrently(plan_one, targets)


def _run_concurrently[T, R](work: Callable[[T], R], items: Sequence[T]) -> list[R]:
    """Run ``work`` over ``items`` on up to ``_WORKERS`` threads, returning results in order.

    The first exception any worker raises is re-raised at once, and workers are daemon threads,
    so neither a failure nor Ctrl-C has to wait on a worker that is still retrying a request.
    """
    slots: dict[int, R] = {}
    pending = iter(enumerate(items))
    lock = threading.Lock()
    stop = threading.Event()
    finished: queue.Queue[BaseException | None] = queue.Queue()

    def worker() -> None:
        while not stop.is_set():
            with lock:
                item = next(pending, None)
            if item is None:
                return
            index, value = item
            try:
                slots[index] = work(value)
            except BaseException as exc:  # noqa: BLE001 - handed to the caller's thread below
                finished.put(exc)
                return
            finished.put(None)

    for _ in range(min(_WORKERS, len(items))):
        threading.Thread(target=worker, daemon=True).start()
    try:
        for _ in items:
            error = finished.get()
            if error is not None:
                raise error
    finally:
        stop.set()
    return [slots[index] for index in range(len(items))]


def preflight_plan(plan: Plan) -> str | None:
    """Return why a plan must not be written — its problems or a payload that won't resolve."""
    if plan.problems:
        return f"{len(plan.problems)} problem(s) — see the ! line(s) above"

    def resolve_payloads() -> None:
        for change in plan.actionable:
            if change.preflight is not None:
                change.preflight()

    return _contain(resolve_payloads)


def apply_plans(plans: Sequence[Plan], reports: list[ApplyReport]) -> None:
    """Attempt every actionable change of every plan, in order.

    Each outcome is recorded into ``reports`` as it lands, so an interrupted apply still knows
    which writes landed, which plan it stopped in, and which plans it never reached.
    """
    for plan in plans:
        report = ApplyReport(plan)
        reports.append(report)
        for change in plan.actionable:
            error = _contain(change.apply)
            if error is None:
                report.applied.append(change)
            else:
                report.failed.append((change, error))
