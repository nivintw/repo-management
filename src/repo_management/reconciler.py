# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Reconciliation engine: turn desired config into planned and applied changes.

Every repository, every manager within a repository, and every write is independent. A failed
manager or repository read becomes a ``!`` diagnostic, and that repository isn't written; a
failed write costs only itself. The rest of the run carries on and the CLI exits non-zero at
the end.
"""

from __future__ import annotations

import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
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

    pool = ThreadPoolExecutor(max_workers=_WORKERS)
    futures = [pool.submit(plan_one, target) for target in targets]
    try:
        # Completion order, so a rejected token surfaces as soon as any worker sees it rather
        # than waiting behind an earlier repo that is still retrying.
        for future in as_completed(futures):
            future.result()
        plans = [future.result() for future in futures]
    except BaseException:
        # Don't wait on repos still in flight (a retry can outlast the user's patience).
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown()
    return plans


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
