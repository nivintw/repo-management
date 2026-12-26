# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Async reconciliation engine: turn desired config into planned and applied changes.

Every repository, every manager within a repository, and every independent write runs
concurrently on ``asyncio`` through a single shared :class:`AsyncGitHubClient`.

- **Missing repositories (HTTP 404):** planned as a single ``+ [repo] create`` change that
  creates the repository with its declared visibility/settings and immediately reconciles all
  configured sections in the same apply run.
- **Archived repositories:**
  - When ``settings.archived`` is omitted (unmanaged): skipped with zero extra API calls and a
    warning advising removal from config (or setting ``settings.archived: false``), exiting 0.
  - When ``settings.archived: true``: skipped cleanly as in sync (archived).
  - When ``settings.archived: false``: unarchived first, then reconciled in the same apply run.
- **Renamed and duplicate repositories:**
  - When a config entry redirects to a different live ``full_name`` under the same owner (ignoring
    case), its plan carries a non-blocking warning advising a config update.
  - When a config entry redirects to a different owner (repository transfer), planning
    short-circuits with a ``! [repo]`` diagnostic so ``apply`` never writes secrets or settings
    across an ownership boundary.
  - When multiple targets resolve to the same live repository (e.g. both an old name and its
    renamed target are listed, or duplicate names differ only in case), every colliding plan
    receives a ``! [repo]`` diagnostic so ``plan`` fails and ``apply`` skips all of them.
- **Wave ordering:** writes within a plan run concurrently per ``wave`` in ascending order,
  and ``WAVE_ARCHIVE`` is skipped if any earlier write in that repository failed.
"""

import asyncio
import traceback
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx

from repo_management.changes import WAVE_ARCHIVE, WAVE_UNARCHIVE, Action, Change
from repo_management.client import (
    FLEET_FATAL,
    AsyncGitHubClient,
    GitHubError,
    NotFoundError,
    Repo,
    api_message,
    source_secret_timestamps,
)
from repo_management.config import ConfigError
from repo_management.managers import build_managers
from repo_management.managers._secret_variable import unresolved_variable
from repo_management.managers.projects import ProjectError
from repo_management.ruleset import UpdateRule

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping, Sequence
    from datetime import datetime

    from repo_management.config import SharedConfig
    from repo_management.managers import Manager

# Failures whose message already says everything: an API rejection, a config or board problem,
# or a network error. Anything else is a bug here and keeps its traceback.
EXPECTED_FAILURES = (GitHubError, ConfigError, ProjectError, httpx.HTTPError, OSError)

_ARCHIVED_WARNING = (
    "archived on GitHub — skipped (remove from config, or set settings.archived: false to "
    "unarchive)"
)

_SECTION_ATTRS = (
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
)


def summarize(exc: Exception) -> str:
    """One line naming the exception type and what GitHub or the code said."""
    detail = api_message(exc) if isinstance(exc, GitHubError) else str(exc)
    return f"{type(exc).__name__}: {detail}"


def describe_failure(exc: Exception) -> str:
    """Render an exception for a diagnostic or a failed write; a bug keeps its traceback."""
    if isinstance(exc, EXPECTED_FAILURES):
        return summarize(exc)
    stack = "".join(traceback.format_exception(exc)).rstrip()
    return f"{summarize(exc)}\n{stack}"


async def _contain_async(action: Callable[[], Awaitable[object]]) -> str | None:
    """Await ``action``; return its failure described, or ``None`` if it succeeded.

    A rejected token (``FLEET_FATAL``) is re-raised: it fails every repo alike and ends the run.
    """
    try:
        await action()
    except FLEET_FATAL:
        raise
    except Exception as exc:  # noqa: BLE001 - one unit's failure must never stop the others
        return describe_failure(exc)
    return None


def _contain_sync(action: Callable[[], object]) -> str | None:
    """Run sync ``action``; return its failure described, or ``None`` if it succeeded."""
    try:
        action()
    except FLEET_FATAL:
        raise
    except Exception as exc:  # noqa: BLE001 - preflight containment
        return describe_failure(exc)
    return None


@dataclass
class Plan:
    """A titled list of changes: one repository's, or one Projects board's."""

    title: str
    changes: list[Change] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    note: str | None = None
    skipped: bool = False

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


async def _gather_fail_fast[T](coros: Iterable[Coroutine[Any, Any, T]]) -> list[T]:
    """Run coroutines concurrently; cancel and drain all siblings before propagating errors."""
    tasks = [asyncio.create_task(coro) for coro in coros]
    if not tasks:
        return []
    try:
        return list(await asyncio.gather(*tasks))
    except GeneratorExit:
        for task in tasks:
            if not task.done():
                task.cancel()
        raise
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


@dataclass(frozen=True)
class PlanOptions:
    """Options controlling secret rotation and per-section filtering during planning."""

    force_secrets: bool = False
    source_secrets: Mapping[str, datetime] | None = None
    sections: frozenset[str] | None = None


async def plan_repo(
    client: AsyncGitHubClient,
    repo: Repo,
    desired: SharedConfig,
    *,
    options: PlanOptions | None = None,
) -> list[Change]:
    """Every manager's changes for one repository, planned concurrently in registry order."""
    opts = options or PlanOptions()
    managers = build_managers(force_secrets=opts.force_secrets, source_secrets=opts.source_secrets)
    if opts.sections is not None:
        managers = [manager for manager in managers if manager.domain in opts.sections]

    async def run_manager(manager: Manager) -> list[Change]:
        result: list[Change] = []

        async def _call() -> None:
            result.extend(await manager.plan(client, repo, desired))

        error = await _contain_async(_call)
        if error is not None:
            return [Change.diagnostic(manager.domain, "plan", error)]
        return result

    grouped = await _gather_fail_fast(run_manager(manager) for manager in managers)
    return [change for group in grouped for change in group]


class _PlannedTarget(NamedTuple):
    canonical_name: str
    is_live: bool
    plan: Plan


def needs_source_timestamps(
    targets: Sequence[tuple[str, SharedConfig]],
    sections_by_repo: Mapping[str, frozenset[str] | None] | None,
) -> bool:
    """Whether any targeted repo will inspect ``value_from_env`` source secret timestamps."""
    for name, desired in targets:
        sections = None if sections_by_repo is None else sections_by_repo.get(name.casefold())
        unarchiving = desired.settings is not None and desired.settings.archived is False
        if sections is None or unarchiving:
            if any(s.value_from_env is not None for s in desired.all_secrets()):
                return True
            continue
        if "secrets" in sections and any(
            s.value_from_env is not None for s in desired.secrets or []
        ):
            return True
        if "environments" in sections and any(
            s.value_from_env is not None
            for env in desired.environments or []
            for s in env.secrets or []
        ):
            return True
    return False


async def plan_repos(
    client: AsyncGitHubClient,
    targets: Sequence[tuple[str, SharedConfig]],
    *,
    force_secrets: bool = False,
    known_repos: Iterable[str] | None = None,
    sections_by_repo: Mapping[str, frozenset[str] | None] | None = None,
) -> list[Plan]:
    """Plan every ``(repo, settings)`` target concurrently, returning plans in target order."""
    if not targets:
        return []
    read_timestamps = not force_secrets and needs_source_timestamps(targets, sections_by_repo)
    source_secrets = await source_secret_timestamps(client) if read_timestamps else {}

    async def plan_one(target: tuple[str, SharedConfig]) -> _PlannedTarget:
        name, desired = target
        repo_sections = None if sections_by_repo is None else sections_by_repo.get(name.casefold())
        try:
            repo = await client.get_repo(name)
        except FLEET_FATAL:
            raise
        except NotFoundError:
            return _PlannedTarget(
                name,
                is_live=False,
                plan=_plan_missing_repo(
                    client,
                    name,
                    desired,
                    force_secrets=force_secrets,
                    source_secrets=source_secrets,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - one repo's read failure becomes a diagnostic
            return _PlannedTarget(
                name,
                is_live=False,
                plan=Plan(name, [Change.diagnostic("repo", "plan", describe_failure(exc))]),
            )

        configured_owner = name.split("/", 1)[0]
        if repo.owner.casefold() != configured_owner.casefold():
            return _PlannedTarget(
                repo.full_name,
                is_live=True,
                plan=Plan(
                    name,
                    [
                        Change.diagnostic(
                            "repo",
                            name,
                            f"transferred to a different owner ({repo.full_name}) — update or "
                            "remove it from config",
                        )
                    ],
                ),
            )

        if repo.archived:
            plan = await _plan_archived_repo(
                client,
                target,
                repo,
                force_secrets=force_secrets,
                source_secrets=source_secrets,
            )
        else:
            changes = await plan_repo(
                client,
                repo,
                desired,
                options=PlanOptions(
                    force_secrets=force_secrets,
                    source_secrets=source_secrets,
                    sections=repo_sections,
                ),
            )
            plan = Plan(name, changes)

        return _PlannedTarget(repo.full_name, is_live=True, plan=plan)

    planned = await _gather_fail_fast(plan_one(target) for target in targets)
    _annotate_renames_and_duplicates(planned, known_repos)
    return [item.plan for item in planned]


def _annotate_renames_and_duplicates(
    planned: Sequence[_PlannedTarget],
    known_repos: Iterable[str] | None = None,
) -> None:
    """Warn on single same-owner renames; flag every plan colliding on the same repository."""
    known_by_key = {repo.casefold(): repo for repo in known_repos or ()}
    groups: dict[str, list[_PlannedTarget]] = {}
    for item in planned:
        groups.setdefault(item.canonical_name.casefold(), []).append(item)

    for key, group in groups.items():
        canonical_name = next(
            (item.canonical_name for item in group if item.is_live),
            group[0].canonical_name,
        )
        if len(group) > 1:
            for index, item in enumerate(group):
                others = [
                    other.plan.title
                    for other_index, other in enumerate(group)
                    if other_index != index
                ]
                if all(title == item.plan.title for title in others):
                    detail = (
                        f"listed more than once ({canonical_name}) — remove the duplicate entry"
                    )
                else:
                    detail = (
                        f"resolves to the same repository ({canonical_name}) as "
                        f"{', '.join(others)} — remove the duplicate entry"
                    )
                item.plan.changes.append(Change.diagnostic("repo", item.plan.title, detail))
            continue

        item = group[0]
        if not item.is_live or key == item.plan.title.casefold():
            continue
        other = known_by_key.get(key)
        if other is not None and other.casefold() != item.plan.title.casefold():
            detail = (
                f"resolves to the same repository ({canonical_name}) as "
                f"{other} — remove the duplicate entry"
            )
            item.plan.changes.append(Change.diagnostic("repo", item.plan.title, detail))
            continue
        same_owner = (
            canonical_name.split("/", 1)[0].casefold()
            == item.plan.title.split("/", 1)[0].casefold()
        )
        if same_owner:
            item.plan.warnings.append(
                f"renamed on GitHub to {canonical_name} — update config to use the new name"
            )


def _declared_sections(desired: SharedConfig) -> list[str]:
    """Ordered list of sections declared on ``desired``."""
    return [attr for attr in _SECTION_ATTRS if getattr(desired, attr) is not None]


def _preflight_repo_payloads(desired: SharedConfig) -> None:
    """Resolve all declared write-only secrets before creating or unarchiving a repository."""
    for secret in desired.all_secrets():
        if not secret.absent:
            secret.resolve()
    for webhook in desired.webhooks or []:
        if not webhook.absent:
            webhook.resolve_secret()


def _check_variable_diagnostics(desired: SharedConfig) -> list[Change]:
    """Emit plan-time diagnostics for any declared variable whose value cannot resolve."""
    diagnostics: list[Change] = []
    for variable in desired.variables or []:
        if variable.absent:
            continue
        try:
            variable.resolve()
        except ConfigError as exc:
            diagnostics.append(unresolved_variable(variable.name, str(exc), "variables"))
    for env in desired.environments or []:
        prefix = f"environment:{env.name}:"
        for variable in env.variables or []:
            if variable.absent:
                continue
            try:
                variable.resolve()
            except ConfigError as exc:
                diagnostics.append(
                    unresolved_variable(variable.name, str(exc), "environments", prefix)
                )
    return diagnostics


def _declared_visibility(desired: SharedConfig) -> str | None:
    settings = desired.settings
    if settings is None:
        return None
    if settings.visibility is not None:
        return settings.visibility
    if settings.private is True:
        return "private"
    if settings.private is False:
        return "public"
    return None


def _check_missing_repo_diagnostics(desired: SharedConfig) -> list[Change]:
    """Emit plan-time diagnostics that can be detected before creating a repository."""
    diagnostics = _check_variable_diagnostics(desired)
    for ruleset in desired.rulesets or []:
        if ruleset.absent:
            continue
        if any(
            isinstance(rule, UpdateRule)
            and "update_allows_fetch_and_merge" in rule.parameters.model_fields_set
            for rule in ruleset.rules
        ):
            diagnostics.append(
                Change.diagnostic(
                    "rulesets",
                    f"ruleset:{ruleset.name}",
                    "update_allows_fetch_and_merge has no effect because a newly created "
                    "repository is not a fork: GitHub discards the setting, and there is no "
                    "upstream to sync from. Remove it, or move this repo to a config that "
                    "doesn't set it",
                )
            )
    return diagnostics


def _plan_missing_repo(
    client: AsyncGitHubClient,
    full_name: str,
    desired: SharedConfig,
    *,
    force_secrets: bool,
    source_secrets: Mapping[str, datetime],
) -> Plan:
    """Plan creation + immediate reconciliation for a repository that returned 404."""
    diagnostics = _check_missing_repo_diagnostics(desired)
    visibility = _declared_visibility(desired)
    if visibility is None:
        missing_vis = Change.diagnostic(
            "repo",
            full_name,
            "repository does not exist on GitHub; declare settings.visibility (or "
            "settings.private) explicitly to create it",
        )
        return Plan(full_name, [missing_vis, *diagnostics])

    sections = _declared_sections(desired)
    after: dict[str, Any] = {
        "visibility": visibility,
        "sections": sections,
    }
    if desired.settings and desired.settings.description is not None:
        after["description"] = desired.settings.description
    plan_warnings: list[str] = []
    if desired.settings and desired.settings.archived is True:
        after["archived"] = True
        plan_warnings.append(
            "settings.archived is true — this repository will be created empty and immediately "
            "archived"
        )

    async def apply() -> None:
        repo = await client.create_repo(full_name, desired)
        follow_up = await plan_repo(
            client,
            repo,
            desired,
            options=PlanOptions(force_secrets=force_secrets, source_secrets=source_secrets),
        )
        await _apply_follow_up(full_name, "created", follow_up)

    create = Change(
        domain="repo",
        action=Action.CREATE,
        target=full_name,
        before=None,
        after=after,
        apply=apply,
        preflight=lambda: _preflight_repo_payloads(desired),
    )
    return Plan(full_name, [create, *diagnostics], warnings=plan_warnings)


async def _plan_archived_repo(
    client: AsyncGitHubClient,
    target: tuple[str, SharedConfig],
    repo: Repo,
    *,
    force_secrets: bool,
    source_secrets: Mapping[str, datetime],
) -> Plan:
    """Handle a repository that is currently archived on GitHub."""
    name, desired = target
    want_archived = desired.settings.archived if desired.settings is not None else None
    if want_archived is None:
        return Plan(name, warnings=[_ARCHIVED_WARNING], skipped=True)
    if want_archived is True:
        return Plan(name, note="archived")

    # settings.archived is explicitly False -> plan every section upfront so `plan` previews all
    # post-unarchive writes (including authoritative deletes). SettingsManager puts the unarchive
    # PATCH in WAVE_UNARCHIVE so it lands before every other wave.
    changes = await plan_repo(
        client,
        repo,
        desired,
        options=PlanOptions(force_secrets=force_secrets, source_secrets=source_secrets),
    )
    return Plan(name, changes)


async def _apply_follow_up(full_name: str, verb: str, changes: list[Change]) -> None:
    """Apply follow-up changes after creating a repository."""
    blocked = [change for change in changes if change.unresolved]
    if blocked:
        detail = "; ".join(f"{change.target}: {change.error}" for change in blocked)
        msg = f"repository {full_name!r} was {verb}, but follow-up planning failed: {detail}"
        raise ConfigError(msg)

    report = ApplyReport(Plan(full_name, changes))
    await _apply_one_plan(report)
    if report.failed:
        detail = "; ".join(f"{change.target}: {err}" for change, err in report.failed)
        msg = (
            f"repository {full_name!r} was {verb}, but applying follow-up changes failed: "
            f"{detail} (re-run apply to finish)"
        )
        raise ConfigError(msg)


def preflight_plan(plan: Plan) -> str | None:
    """Return why a plan must not be written — its problems or a payload that won't resolve."""
    if plan.problems:
        return f"{len(plan.problems)} problem(s) — see the ! line(s) above"

    def resolve_payloads() -> None:
        for change in plan.actionable:
            if change.preflight is not None:
                change.preflight()

    return _contain_sync(resolve_payloads)


async def _apply_one_plan(report: ApplyReport) -> None:
    """Apply a single plan's actionable changes wave-by-wave, concurrently within each wave."""
    actionable = report.plan.actionable
    if not actionable:
        return
    waves = sorted({change.wave for change in actionable})
    unarchive_failed = False
    for wave in waves:
        wave_changes = [change for change in actionable if change.wave == wave]
        if unarchive_failed:
            for change in wave_changes:
                report.failed.append((change, "skipped because unarchiving failed"))
            continue
        if wave >= WAVE_ARCHIVE and report.failed:
            for change in wave_changes:
                report.failed.append((change, "skipped archiving because an earlier write failed"))
            continue

        async def _run_change(change: Change) -> None:
            error = await _contain_async(change.apply)
            if error is None:
                report.applied.append(change)
            else:
                report.failed.append((change, error))

        await _gather_fail_fast(_run_change(change) for change in wave_changes)
        if wave <= WAVE_UNARCHIVE and report.failed:
            unarchive_failed = True


async def apply_plans(plans: Sequence[Plan], reports: list[ApplyReport]) -> None:
    """Attempt every actionable change of every plan concurrently across repos and waves.

    Reports are appended in target order up front so an interrupted apply still knows which
    writes landed, which plan had unconfirmed writes, and which plans never completed.
    """
    batch = [ApplyReport(plan) for plan in plans]
    reports.extend(batch)
    await _gather_fail_fast(_apply_one_plan(report) for report in batch)
