# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Reconciliation engine: turn desired config into planned and applied changes.

Every repository, every manager within a repository, and every write is independent. A failure
becomes a ``!`` diagnostic (while planning) or a failed write (while applying) for that unit
alone; the rest of the run carries on and the CLI exits non-zero at the end.
"""

from __future__ import annotations

import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from github import GithubException

from repo_management.changes import Change
from repo_management.client import FLEET_FATAL, api_message, get_repo, source_secret_timestamps
from repo_management.config import ConfigError
from repo_management.managers import build_managers

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    from github import Github
    from github.Repository import Repository

    from repo_management.config import SharedConfig

# Each repo's plan is a chain of sequential API reads, so the run is latency-bound; planning
# several repos at once is what keeps a full run short.
_WORKERS = 8
# Failures whose message already says everything: an API rejection, a config problem, or a
# network error (`requests`' exceptions subclass OSError). Anything else is a bug here and keeps
# its traceback.
_EXPECTED_FAILURES = (GithubException, ConfigError, OSError)


def describe_failure(exc: Exception) -> str:
    """Render an exception for a diagnostic or a failed write."""
    detail = api_message(exc) if isinstance(exc, GithubException) else str(exc)
    summary = f"{type(exc).__name__}: {detail}"
    if isinstance(exc, _EXPECTED_FAILURES):
        return summary
    stack = "".join(traceback.format_exception(exc)).rstrip()
    return f"{summary}\n{stack}"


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

    title: str
    applied: list[Change] = field(default_factory=list)
    failed: list[tuple[Change, str]] = field(default_factory=list)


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
        try:
            changes.extend(manager.plan(repo, desired))
        except FLEET_FATAL:
            raise
        except Exception as exc:  # noqa: BLE001 - one manager's failure must not stop the others
            changes.append(Change.diagnostic(manager.domain, "plan", describe_failure(exc)))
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
        try:
            repo = get_repo(local.client, name)
            changes = plan_repo(
                repo, desired, force_secrets=force_secrets, source_secrets=source_secrets
            )
        except FLEET_FATAL:
            raise
        except Exception as exc:  # noqa: BLE001 - one repo's failure must not stop the others
            changes = [Change.diagnostic("repo", "plan", describe_failure(exc))]
        return Plan(name, changes)

    pool = ThreadPoolExecutor(max_workers=_WORKERS)
    try:
        return list(pool.map(plan_one, targets))
    finally:
        pool.shutdown(cancel_futures=True)


def preflight_plan(plan: Plan) -> str | None:
    """Return why a plan must not be written — its problems or a payload that won't resolve."""
    if plan.problems:
        return f"{len(plan.problems)} problem(s) — see the ! line(s) above"
    try:
        for change in plan.actionable:
            if change.preflight is not None:
                change.preflight()
    except FLEET_FATAL:
        raise
    except Exception as exc:  # noqa: BLE001 - one plan's failure must not stop the others
        return describe_failure(exc)
    return None


def apply_plan(plan: Plan, report: ApplyReport) -> None:
    """Attempt every actionable change, recording each outcome into ``report`` as it lands.

    Recording as it goes means an interrupted apply still knows which writes landed.
    """
    for change in plan.actionable:
        try:
            change.apply()
        except FLEET_FATAL:
            raise
        except Exception as exc:  # noqa: BLE001 - one write's failure must not stop the others
            report.failed.append((change, describe_failure(exc)))
        else:
            report.applied.append(change)
