# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Command-line interface: ``validate``, ``plan``, ``apply``, ``list-repos`` and ``projects``."""

import asyncio
import datetime as dt
import enum
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.text import Text

from repo_management.client import get_client
from repo_management.config import (
    ConfigError,
    ProjectsConfig,
    fleet_repo_names,
    fleet_repos,
    load_fleet,
    load_projects_config,
)
from repo_management.diff import FleetDiff, changed_fleet, changed_repo_names
from repo_management.graphql import GraphQLClient
from repo_management.managers.projects import ProjectError, ProjectsManager
from repo_management.reconciler import (
    ApplyReport,
    Plan,
    apply_plans,
    describe_failure,
    plan_repos,
    preflight_plan,
)
from repo_management.roadmap import (
    Board,
    build_status_update,
    days_since_last_update,
    fetch_board,
    plan_reconcile,
    post_status_update,
    render_insights_svg,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator

    from repo_management.changes import Change
    from repo_management.config import Config

app = typer.Typer(
    help="YAML-config-driven GitHub repository manager.",
    no_args_is_help=True,
    add_completion=False,
    # Never dump frame locals on error — they can contain the token or secret values.
    pretty_exceptions_show_locals=False,
)
# emoji=False: names from config (`label:bug`) would otherwise render as emoji shortcodes.
console = Console(emoji=False)
err_console = Console(stderr=True, emoji=False)


class ReposFormat(enum.StrEnum):
    """Output shape for ``list-repos``."""

    lines = "lines"
    names = "names"


_ConfigDirOpt = Annotated[
    Path,
    typer.Option("--config-dir", help="Directory holding the config files."),
]
_ReposFormatOpt = Annotated[
    ReposFormat,
    typer.Option(
        "--format",
        "-f",
        help="lines: owner/repo, one per line. names: bare repo names, comma-separated "
        "(for a scoped App token's `repositories:`).",
    ),
]
_RepoOpt = Annotated[
    str | None,
    typer.Option("--repo", "-r", help="Limit to a single repo (owner/name).", show_default=False),
]
_TokenOpt = Annotated[
    str | None,
    typer.Option("--token", help="GitHub token (defaults to $GITHUB_TOKEN).", show_default=False),
]
_YesOpt = Annotated[bool, typer.Option("--yes", "-y", help="Skip the confirmation prompt.")]
_ForceSecretsOpt = Annotated[
    bool,
    typer.Option(
        "--force-secrets",
        help="Re-push existing secret values (for rotation). By default an existing secret "
        "is re-pushed only when its value_from_env source secret is newer (under GitHub "
        "Actions); otherwise it's left untouched.",
    ),
]
_BaseOpt = Annotated[
    str | None,
    typer.Option(
        "--base",
        help="Git ref to compare resolved per-repo configs against (defaults to the repo's "
        "default branch). Unchanged repos and sections make zero API calls.",
        show_default=False,
    ),
]
_DriftOpt = Annotated[
    bool,
    typer.Option(
        "--drift",
        help="Check every managed repo and every section against live GitHub, ignoring the "
        "git baseline (full drift check).",
    ),
]
_ChangedOpt = Annotated[
    bool,
    typer.Option(
        "--changed",
        help="List only repos whose resolved config changed relative to --base (or the "
        "default branch).",
    ),
]


def _fail(message: str) -> typer.Exit:
    # soft_wrap keeps long repo lists and API text on one greppable line in CI logs.
    err_console.print(f"[red]error:[/red] {escape(message)}", soft_wrap=True)
    return typer.Exit(1)


@contextmanager
def _api_errors() -> Generator[None]:
    """Turn any failure escaping a command into one ``error:`` line, never a traceback."""
    try:
        yield
    except typer.Exit, typer.Abort:
        raise  # the CLI's own exits; typer derives them from RuntimeError
    except (ConfigError, ProjectError, OSError) as exc:
        raise _fail(str(exc)) from exc
    except Exception as exc:
        head, _, stack = describe_failure(exc).partition("\n")
        error = _fail(head)
        if stack:
            err_console.print(Text(stack), soft_wrap=True)
        raise error from exc


def _detail(line: str, detail: str) -> None:
    """Print a reason to stderr; an embedded traceback is printed verbatim, unwrapped."""
    head, _, rest = detail.partition("\n")
    err_console.print(f"{line}: {escape(head)}", soft_wrap=True)
    if rest:
        err_console.print(Text(rest), soft_wrap=True)


def _print_plans(plans: list[Plan]) -> None:
    """Print each plan: warnings, an in-sync line, or a header plus changes and diagnostics."""
    for item in plans:
        title = escape(item.title)
        if not item.changes:
            if item.skipped:
                for warning in item.warnings:
                    console.print(
                        f"[yellow]⚠[/yellow] [bold]{title}[/bold]: {escape(warning)}",
                        soft_wrap=True,
                    )
                continue
            suffix = f" ({escape(item.note)})" if item.note else ""
            console.print(f"[green]✓[/green] [bold]{title}[/bold]: in sync{suffix}")
            for warning in item.warnings:
                console.print(f"  [yellow]⚠[/yellow] {escape(warning)}", soft_wrap=True)
            continue
        header = f"{len(item.actionable)} change(s)"
        if item.problems:
            header += f", {len(item.problems)} problem(s)"
        console.print(f"[bold]{title}[/bold] — {header}:")
        for warning in item.warnings:
            console.print(f"  [yellow]⚠[/yellow] {escape(warning)}", soft_wrap=True)
        for change in item.changes:
            console.print(f"  {escape(change.describe())}", soft_wrap=True)


def _report_plans(plans: list[Plan], noun: str, *, unchanged: int = 0) -> None:
    """Print the change count (plus any warnings/skipped count), then exit non-zero on problems."""
    total = sum(len(item.actionable) for item in plans)
    warning_count = sum(len(item.warnings) for item in plans)
    summary = f"\n{total} change(s) across {len(plans)} {noun}(s)."
    notes: list[str] = []
    if warning_count:
        notes.append(f"{warning_count} warning(s)")
    if unchanged:
        notes.append(f"{unchanged} unchanged, skipped")
    if notes:
        summary += f" ({', '.join(notes)})"
    console.print(summary)
    unhealthy = [item for item in plans if item.problems]
    if unhealthy:
        problems = sum(len(item.problems) for item in unhealthy)
        names = ", ".join(item.title for item in unhealthy)
        msg = f"{problems} problem(s) in {len(unhealthy)} {noun}(s) ({names}) — see the ! lines."
        raise _fail(msg)


async def _apply_async(
    plans: list[Plan],
    noun: str,
    *,
    yes: bool,
    state: list[tuple[list[Plan], list[ApplyReport]]],
) -> None:
    """Write every plan that has no problem, then report and exit non-zero on any shortfall."""
    with _api_errors():
        ready: list[Plan] = []
        skipped: list[str] = []
        for item in plans:
            reason = preflight_plan(item)
            if reason is None:
                ready.append(item)
            else:
                skipped.append(item.title)
                _detail(f"[yellow]skipped[/yellow] {escape(item.title)}", reason)
        writable = [item for item in ready if item.actionable]
        total = sum(len(item.actionable) for item in writable)
        if not writable and not skipped:
            console.print("\n[green]nothing to do[/green]")
            return
        if total and not yes and not typer.confirm(f"\nApply {total} change(s)?"):
            msg = "aborted"
            raise _fail(msg)
        reports: list[ApplyReport] = []
        state.append((writable, reports))
        try:
            await apply_plans(writable, reports)
        except BaseException:
            state.clear()
            _print_outcomes(reports, noun)
            _print_interrupted(writable, reports)
            raise
        state.clear()
    _print_outcomes(reports, noun)
    failed = [report for report in reports if report.failed]
    parts = []
    if failed:
        count = sum(len(report.failed) for report in failed)
        names = ", ".join(report.plan.title for report in failed)
        parts.append(f"{count} change(s) failed in {len(failed)} {noun}(s) ({names})")
    if skipped:
        parts.append(f"{len(skipped)} skipped ({', '.join(skipped)})")
    if parts:
        raise _fail("; ".join(parts) + ".")


def _run_apply_coro(
    coro: Callable[[list[tuple[list[Plan], list[ApplyReport]]]], Awaitable[None]],
    noun: str,
) -> None:
    """Run an apply coroutine, guaranteeing partial-outcome reporting even on hard Ctrl-C."""
    state: list[tuple[list[Plan], list[ApplyReport]]] = []
    try:
        asyncio.run(coro(state))
    except BaseException:
        # KeyboardInterrupt inside a child Task can unwind asyncio.run before the inner
        # `except BaseException` executes; flush partial outcomes here if not already printed.
        if state:
            writable, reports = state.pop()
            _print_outcomes(reports, noun)
            _print_interrupted(writable, reports)
        raise


def _print_outcomes(reports: list[ApplyReport], noun: str) -> None:
    applied = sum(len(report.applied) for report in reports)
    if applied:
        landed = sum(1 for report in reports if report.applied)
        console.print(f"\n[green]✓ applied {applied} change(s) in {landed} {noun}(s)[/green]")
    for report in reports:
        for change, error in report.failed:
            _detail(f"[red]failed[/red] {escape(report.plan.title)} {escape(change.target)}", error)


def _print_interrupted(writable: list[Plan], reports: list[ApplyReport]) -> None:
    """After an interruption, name plans with unconfirmed writes and any never reached."""
    for report in reports:
        if report.unconfirmed:
            err_console.print(
                f"[yellow]not finished[/yellow]: {escape(report.plan.title)} "
                f"({report.unconfirmed} change(s) not confirmed)",
                soft_wrap=True,
            )
    unreached = [item.title for item in writable[len(reports) :]]
    if unreached:
        err_console.print(
            f"[yellow]not reached[/yellow]: {escape(', '.join(unreached))}", soft_wrap=True
        )


def _targets(config_dir: Path, repo: str | None) -> tuple[list[tuple[str, Config]], list[str]]:
    """Selected ``(repo, config)`` targets plus every repo name declared in the fleet."""
    try:
        fleet = load_fleet(config_dir)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    targets = [(name, item.config) for item in fleet for name in item.config.repos]
    all_names = [name for name, _ in targets]
    if repo is None:
        return targets, all_names
    selected = [target for target in targets if target[0].casefold() == repo.casefold()]
    if not selected:
        msg = f"repo {repo!r} not found in any config file in {config_dir}"
        raise _fail(msg)
    return selected, all_names


def _resolve_targets(
    config_dir: Path,
    repo: str | None,
    *,
    base: str | None,
    drift: bool,
    force_secrets: bool,
) -> FleetDiff:
    """Resolve targets for ``plan``/``apply`` (with ``sections_by_repo=None`` for full check)."""
    if drift and base is not None:
        msg = "--drift and --base cannot be used together"
        raise _fail(msg)
    if drift or (repo is not None and base is None):
        targets, all_names = _targets(config_dir, repo)
        return FleetDiff(targets, None, 0, all_names)
    try:
        diff = changed_fleet(config_dir, base=base, force_secrets=force_secrets)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    if repo is None:
        return diff
    if not any(name.casefold() == repo.casefold() for name in diff.all_names):
        msg = f"repo {repo!r} not found in any config file in {config_dir}"
        raise _fail(msg)
    selected = [target for target in diff.targets if target[0].casefold() == repo.casefold()]
    return FleetDiff(selected, diff.sections_by_repo, 0 if selected else 1, diff.all_names)


@app.command()
def validate(config_dir: _ConfigDirOpt = Path("config")) -> None:
    """Validate every config file without contacting GitHub."""
    targets, _ = _targets(config_dir, None)
    console.print(f"[green]✓[/green] {escape(str(config_dir))} is valid ({len(targets)} repo(s))")


@app.command(name="list-repos")
def list_repos(
    config_dir: _ConfigDirOpt = Path("config"),
    output_format: _ReposFormatOpt = ReposFormat.lines,
    base: _BaseOpt = None,
    *,
    changed: _ChangedOpt = False,
) -> None:
    """List managed repos (all by default, or only those changed relative to --base)."""
    try:
        if changed or base is not None:
            if output_format is ReposFormat.names:
                names = changed_repo_names(config_dir, base=base)
                if names:
                    typer.echo(",".join(names))
            else:
                diff = changed_fleet(config_dir, base=base)
                for repo in sorted(name for name, _ in diff.targets):
                    typer.echo(repo)
            return
        if output_format is ReposFormat.names:
            typer.echo(",".join(fleet_repo_names(config_dir)))
        else:
            for repo in fleet_repos(config_dir):
                typer.echo(repo)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc


@app.command()
def plan(  # noqa: PLR0913 — Typer CLI command options map 1:1 to parameters
    config_dir: _ConfigDirOpt = Path("config"),
    repo: _RepoOpt = None,
    token: _TokenOpt = None,
    base: _BaseOpt = None,
    *,
    drift: _DriftOpt = False,
    force_secrets: _ForceSecretsOpt = False,
) -> None:
    """Show the changes needed to reconcile managed repos (no writes).

    Compares resolved per-repo config against --base (defaulting to the repo's default branch)
    and skips unchanged repos and sections. Pass --drift to check every repo against live GitHub.
    """
    diff = _resolve_targets(config_dir, repo, base=base, drift=drift, force_secrets=force_secrets)
    if not diff.targets:
        _report_plans([], "repo", unchanged=diff.unchanged_count)
        return

    async def _run() -> list[Plan]:
        with _api_errors():
            async with get_client(token) as client:
                return await plan_repos(
                    client,
                    diff.targets,
                    force_secrets=force_secrets,
                    known_repos=diff.all_names,
                    sections_by_repo=diff.sections_by_repo,
                )

    plans = asyncio.run(_run())
    _print_plans(plans)
    _report_plans(plans, "repo", unchanged=diff.unchanged_count)


@app.command()
def apply(  # noqa: PLR0913 — Typer CLI command options map 1:1 to parameters
    config_dir: _ConfigDirOpt = Path("config"),
    repo: _RepoOpt = None,
    token: _TokenOpt = None,
    base: _BaseOpt = None,
    *,
    drift: _DriftOpt = False,
    yes: _YesOpt = False,
    force_secrets: _ForceSecretsOpt = False,
) -> None:
    """Apply the planned changes to managed repos.

    Compares resolved per-repo config against --base (defaulting to the repo's default branch)
    and skips unchanged repos and sections. Pass --drift to reconcile every repo against GitHub.
    """
    diff = _resolve_targets(config_dir, repo, base=base, drift=drift, force_secrets=force_secrets)
    if not diff.targets:
        suffix = f" ({diff.unchanged_count} unchanged, skipped)" if diff.unchanged_count else ""
        console.print(f"\n[green]nothing to do[/green]{suffix}")
        return

    async def _run(state: list[tuple[list[Plan], list[ApplyReport]]]) -> None:
        with _api_errors():
            async with get_client(token) as client:
                plans = await plan_repos(
                    client,
                    diff.targets,
                    force_secrets=force_secrets,
                    known_repos=diff.all_names,
                    sections_by_repo=diff.sections_by_repo,
                )
                _print_plans(plans)
                await _apply_async(plans, "repo", yes=yes, state=state)

    _run_apply_coro(_run, "repo")


projects_app = typer.Typer(
    help="Manage a GitHub Projects v2 board: its field schema and roadmap automations.",
    no_args_is_help=True,
)
app.add_typer(projects_app, name="projects")

_ProjectsConfigOpt = Annotated[
    Path,
    typer.Option("--config", "-c", help="Path to the projects board config."),
]


def _load_projects(config: Path) -> ProjectsConfig:
    try:
        return load_projects_config(config)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc


def _board_label(desired: ProjectsConfig, number: int | None) -> str:
    """The board's label, naming the concrete number a ``title`` resolved to."""
    if desired.number is not None or number is None:
        return desired.label
    return f"{desired.label} (#{number})"


@projects_app.command("validate")
def projects_validate(config: _ProjectsConfigOpt = Path("config/projects.yml")) -> None:
    """Validate the projects board config without contacting GitHub."""
    loaded = _load_projects(config)
    console.print(
        f"[green]✓[/green] {escape(str(config))} is valid "
        f"({len(loaded.fields)} field(s) on {escape(loaded.label)})"
    )


@projects_app.command("plan")
def projects_plan(
    config: _ProjectsConfigOpt = Path("config/projects.yml"),
    token: _TokenOpt = None,
) -> None:
    """Show the changes needed to reconcile the board (no writes)."""
    desired = _load_projects(config)

    async def _run() -> tuple[str, list[Change]]:
        with _api_errors():
            async with get_client(token) as client:
                manager = ProjectsManager(GraphQLClient(client))
                changes = await manager.plan(desired)
                return _board_label(desired, manager.number), changes

    label, changes = asyncio.run(_run())
    plans = [Plan(label, changes)]
    _print_plans(plans)
    _report_plans(plans, "board")


@projects_app.command("apply")
def projects_apply(
    config: _ProjectsConfigOpt = Path("config/projects.yml"),
    token: _TokenOpt = None,
    *,
    yes: _YesOpt = False,
) -> None:
    """Apply the board changes to GitHub, creating the board first if it doesn't exist."""
    desired = _load_projects(config)

    async def _run(state: list[tuple[list[Plan], list[ApplyReport]]]) -> None:
        with _api_errors():
            async with get_client(token) as client:
                manager = ProjectsManager(GraphQLClient(client))
                changes = await manager.plan(desired)
                label = _board_label(desired, manager.number)
                plans = [Plan(label, changes)]
                _print_plans(plans)
                await _apply_async(plans, "board", yes=yes, state=state)

    _run_apply_coro(_run, "board")


_STATUS_DEDUPE_DAYS = 6

_DryRunOpt = Annotated[
    bool, typer.Option("--dry-run", help="Compute and print, but make no writes.")
]


@projects_app.command("status")
def projects_status(
    config: _ProjectsConfigOpt = Path("config/projects.yml"),
    token: _TokenOpt = None,
    *,
    dry_run: _DryRunOpt = False,
    force: Annotated[
        bool, typer.Option("--force", help="Post even if a recent update exists.")
    ] = False,
) -> None:
    """Post a weekly roadmap status update (deterministic health label + narrative)."""
    today = dt.datetime.now(tz=dt.UTC).date()
    desired = _load_projects(config)

    async def _run() -> None:
        with _api_errors():
            async with get_client(token) as client:
                gql = GraphQLClient(client)
                board = await fetch_board(gql, desired)
                if not any(item.number is not None for item in board.items):
                    msg = (
                        f"board {board.title} has no issues/PRs — refusing to post a status update"
                    )
                    raise _fail(msg)
                days = days_since_last_update(board, today)
                if not force and not dry_run and days is not None and days < _STATUS_DEDUPE_DAYS:
                    console.print(
                        f"[yellow]skip[/yellow]: last update was {days}d ago "
                        f"(<{_STATUS_DEDUPE_DAYS})"
                    )
                    return
                health, body = build_status_update(board, today)
                if dry_run:
                    console.print(f"[bold]{board.url}[/bold]\n[bold]{health}[/bold]\n\n{body}")
                    return
                await post_status_update(gql, board, health, body)
                console.print(
                    f"[green]✓[/green] posted [bold]{health}[/bold] status update to {board.url}"
                )

    asyncio.run(_run())


@projects_app.command("reconcile")
def projects_reconcile(
    config: _ProjectsConfigOpt = Path("config/projects.yml"),
    token: _TokenOpt = None,
    *,
    yes: _YesOpt = False,
    dry_run: _DryRunOpt = False,
    archive_after_days: Annotated[
        int,
        typer.Option(
            "--archive-after-days",
            help="Archive items closed longer ago than this (negative disables archival).",
        ),
    ] = 14,
) -> None:
    """Reconcile each item's Status from its issue state + labels, and archive old closed items."""
    today = dt.datetime.now(tz=dt.UTC).date()
    desired = _load_projects(config)

    async def _run(state: list[tuple[list[Plan], list[ApplyReport]]]) -> None:
        with _api_errors():
            async with get_client(token) as client:
                gql = GraphQLClient(client)
                board = await fetch_board(gql, desired)
                if board.status_field is None:
                    msg = (
                        f"board {board.title} has no 'Status' field — run `projects apply` to "
                        "create it first"
                    )
                    raise _fail(msg)
                archive = None if archive_after_days < 0 else archive_after_days
                changes = plan_reconcile(gql, board, today, archive_after_days=archive)
                plans = [Plan(board.title, changes)]
                _print_plans(plans)
                if not dry_run:
                    await _apply_async(plans, "board", yes=yes, state=state)

    _run_apply_coro(_run, "board")


@projects_app.command("insights")
def projects_insights(
    config: _ProjectsConfigOpt = Path("config/projects.yml"),
    token: _TokenOpt = None,
    output: Annotated[
        Path, typer.Option("--output", "-o", help="Where to write the insights SVG.")
    ] = Path("docs/roadmap/insights.svg"),
) -> None:
    """Render the board's cross-repo insights to a committed SVG."""
    desired = _load_projects(config)

    async def _run() -> Board:
        with _api_errors():
            async with get_client(token) as client:
                return await fetch_board(GraphQLClient(client), desired)

    board = asyncio.run(_run())
    svg = render_insights_svg(board)
    with _api_errors():
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(svg, encoding="utf-8")
    console.print(f"[green]✓[/green] wrote insights for {board.title} to {output}")


def main() -> None:
    """Console-script entry point."""
    app()
