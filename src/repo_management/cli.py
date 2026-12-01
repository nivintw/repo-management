# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Command-line interface: ``validate``, ``plan``, ``apply``, ``list-repos`` and ``projects``."""

from __future__ import annotations

import datetime as dt
import enum
import os
import sys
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
    from collections.abc import Generator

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
        # A bug outside any repo's containment: one error line, plus the traceback to find it.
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
    """Print each plan: an in-sync line, or a header plus one line per change and diagnostic."""
    for item in plans:
        title = escape(item.title)
        if not item.changes:
            console.print(f"[green]✓[/green] [bold]{title}[/bold]: in sync")
            continue
        header = f"{len(item.actionable)} change(s)"
        if item.problems:
            header += f", {len(item.problems)} problem(s)"
        console.print(f"[bold]{title}[/bold] — {header}:")
        for change in item.changes:
            console.print(f"  {escape(change.describe())}", soft_wrap=True)


def _report_plans(plans: list[Plan], noun: str) -> None:
    """Print the change count, then exit non-zero if any plan has a problem."""
    total = sum(len(item.actionable) for item in plans)
    console.print(f"\n{total} change(s) across {len(plans)} {noun}(s).")
    unhealthy = [item for item in plans if item.problems]
    if unhealthy:
        problems = sum(len(item.problems) for item in unhealthy)
        names = ", ".join(item.title for item in unhealthy)
        msg = f"{problems} problem(s) in {len(unhealthy)} {noun}(s) ({names}) — see the ! lines."
        raise _fail(msg)


def _apply(plans: list[Plan], noun: str, *, yes: bool) -> None:
    """Write every plan that has no problem, then report and exit non-zero on any shortfall.

    A plan with a problem, or whose payloads won't resolve, is skipped; a failed write costs
    only itself. Shared by repo ``apply`` and the ``projects`` writers.
    """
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
        try:
            apply_plans(writable, reports)
        except BaseException:
            _print_outcomes(reports, noun)
            _print_interrupted(writable, reports)
            raise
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


def _print_outcomes(reports: list[ApplyReport], noun: str) -> None:
    applied = sum(len(report.applied) for report in reports)
    if applied:
        landed = sum(1 for report in reports if report.applied)
        console.print(f"\n[green]✓ applied {applied} change(s) in {landed} {noun}(s)[/green]")
    for report in reports:
        for change, error in report.failed:
            _detail(f"[red]failed[/red] {escape(report.plan.title)} {escape(change.target)}", error)


def _print_interrupted(writable: list[Plan], reports: list[ApplyReport]) -> None:
    """After an interruption, name the plan it stopped in and the plans never reached."""
    if reports and reports[-1].unconfirmed:
        report = reports[-1]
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


def _targets(config_dir: Path, repo: str | None) -> list[tuple[str, Config]]:
    """Every managed repo paired with the settings of the file that lists it."""
    try:
        fleet = load_fleet(config_dir)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    targets = [(name, item.config) for item in fleet for name in item.config.repos]
    if repo is None:
        return targets
    selected = [target for target in targets if target[0].casefold() == repo.casefold()]
    if not selected:
        msg = f"repo {repo!r} not found in any config file in {config_dir}"
        raise _fail(msg)
    return selected


def _plans(
    targets: list[tuple[str, Config]], token: str | None, *, force_secrets: bool
) -> list[Plan]:
    with _api_errors():
        get_client(token)  # a missing or malformed token fails once, here, not per repo
        try:
            return plan_repos(lambda: get_client(token), targets, force_secrets=force_secrets)
        except KeyboardInterrupt:
            # Nothing is written while planning, so leave at once instead of letting the
            # interpreter join worker threads that may still be retrying.
            err_console.print("[yellow]interrupted[/yellow] while planning; nothing was written")
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(130)


@app.command()
def validate(config_dir: _ConfigDirOpt = Path("config")) -> None:
    """Validate every config file without contacting GitHub."""
    targets = _targets(config_dir, None)
    console.print(f"[green]✓[/green] {escape(str(config_dir))} is valid ({len(targets)} repo(s))")


@app.command(name="list-repos")
def list_repos(
    config_dir: _ConfigDirOpt = Path("config"),
    output_format: _ReposFormatOpt = ReposFormat.lines,
) -> None:
    """List every managed repo. Reads the config files only."""
    # Plain stdout, not the rich console: machine output must stay unwrapped and unstyled.
    try:
        if output_format is ReposFormat.names:
            typer.echo(",".join(fleet_repo_names(config_dir)))
        else:
            for repo in fleet_repos(config_dir):
                typer.echo(repo)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc


@app.command()
def plan(
    config_dir: _ConfigDirOpt = Path("config"),
    repo: _RepoOpt = None,
    token: _TokenOpt = None,
    *,
    force_secrets: _ForceSecretsOpt = False,
) -> None:
    """Show the changes needed to reconcile every managed repo (no writes)."""
    plans = _plans(_targets(config_dir, repo), token, force_secrets=force_secrets)
    _print_plans(plans)
    _report_plans(plans, "repo")


@app.command()
def apply(
    config_dir: _ConfigDirOpt = Path("config"),
    repo: _RepoOpt = None,
    token: _TokenOpt = None,
    *,
    yes: _YesOpt = False,
    force_secrets: _ForceSecretsOpt = False,
) -> None:
    """Apply the planned changes to every managed repo.

    A repo with a problem is skipped and a failed write costs only itself; anything short of a
    clean run exits non-zero.
    """
    plans = _plans(_targets(config_dir, repo), token, force_secrets=force_secrets)
    _print_plans(plans)
    _apply(plans, "repo", yes=yes)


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


def _project_changes(config: Path, token: str | None) -> tuple[str, list[Change]]:
    """Return the board's display label and the changes needed to reconcile it."""
    desired = _load_projects(config)
    with _api_errors():
        manager = ProjectsManager(GraphQLClient(get_client(token)))
        changes = manager.plan(desired)
        return _board_label(desired, manager.number), changes


def _board_label(desired: ProjectsConfig, number: int | None) -> str:
    """The board's label, naming the concrete number a ``title`` resolved to.

    A title alone doesn't say *which* board a write lands on — and an option removal drops
    that option from every item that had it — so a plan a user confirms should name the board
    it actually resolved to. A number-addressed config already reads as `owner/#N`, and a
    board that doesn't exist yet has no number to name.
    """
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
    label, changes = _project_changes(config, token)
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
    label, changes = _project_changes(config, token)
    plans = [Plan(label, changes)]
    _print_plans(plans)
    _apply(plans, "board", yes=yes)


# The roadmap automations (status / reconcile / insights) all read the board once, sharing
# the schema manager's GraphQL client and the same board config file.
_STATUS_DEDUPE_DAYS = 6

_DryRunOpt = Annotated[
    bool, typer.Option("--dry-run", help="Compute and print, but make no writes.")
]


def _load_board(config: Path, token: str | None) -> tuple[GraphQLClient, Board]:
    desired = _load_projects(config)
    with _api_errors():
        gql = GraphQLClient(get_client(token))
        return gql, fetch_board(gql, desired)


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
    gql, board = _load_board(config, token)
    # A board with no issue/PR items is misconfigured, not finished; never post "COMPLETE" for it.
    if not any(item.number is not None for item in board.items):
        msg = f"board {board.title} has no issues/PRs — refusing to post a status update"
        raise _fail(msg)
    days = days_since_last_update(board, today)
    if not force and not dry_run and days is not None and days < _STATUS_DEDUPE_DAYS:
        console.print(
            f"[yellow]skip[/yellow]: last update was {days}d ago (<{_STATUS_DEDUPE_DAYS})"
        )
        return
    health, body = build_status_update(board, today)
    if dry_run:
        console.print(f"[bold]{board.url}[/bold]\n[bold]{health}[/bold]\n\n{body}")
        return
    with _api_errors():
        post_status_update(gql, board, health, body)
    console.print(f"[green]✓[/green] posted [bold]{health}[/bold] status update to {board.url}")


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
    gql, board = _load_board(config, token)
    # Fail loud rather than silently reporting "in sync": a board with no Status field can't
    # be reconciled at all, and a green no-op every 6h would let its Status drift unnoticed.
    if board.status_field is None:
        msg = f"board {board.title} has no 'Status' field — run `projects apply` to create it first"
        raise _fail(msg)
    archive = None if archive_after_days < 0 else archive_after_days
    changes = plan_reconcile(gql, board, today, archive_after_days=archive)

    plans = [Plan(board.title, changes)]
    _print_plans(plans)
    if not dry_run:
        _apply(plans, "board", yes=yes)


@projects_app.command("insights")
def projects_insights(
    config: _ProjectsConfigOpt = Path("config/projects.yml"),
    token: _TokenOpt = None,
    output: Annotated[
        Path, typer.Option("--output", "-o", help="Where to write the insights SVG.")
    ] = Path("docs/roadmap/insights.svg"),
) -> None:
    """Render the board's cross-repo insights to a committed SVG."""
    _gql, board = _load_board(config, token)
    svg = render_insights_svg(board)
    with _api_errors():
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(svg, encoding="utf-8")
    console.print(f"[green]✓[/green] wrote insights for {board.title} to {output}")


def main() -> None:
    """Console-script entry point."""
    app()
