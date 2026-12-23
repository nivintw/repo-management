# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the CLI: validate, list-repos, plan, apply, and projects subcommands."""

import datetime as dt
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Self

import pytest
from conftest import make_repo
from typer.testing import CliRunner

from repo_management import cli, reconciler
from repo_management.changes import Action, Change
from repo_management.client import BadCredentialsError, GitHubError
from repo_management.config import Config, ConfigError
from repo_management.managers.projects import AmbiguousProjectError, ProjectNotFoundError
from repo_management.reconciler import ApplyReport, Plan
from repo_management.roadmap import BoardItem, StatusFieldInfo

runner = CliRunner()

VALID = "repos:\n  - owner/repo\n"
FLEET = "repos:\n  - owner/alpha\n  - owner/beta\n  - owner/gamma\n"
PROJECTS = "owner: nivintw\nnumber: 2\nfields:\n  - name: Target\n    data_type: date\n"
TITLED_PROJECTS = (
    "owner: nivintw\ntitle: Fleet Roadmap\nfields:\n  - name: Target\n    data_type: date\n"
)


def _write(tmp_path: Path, text: str = VALID) -> Path:
    (tmp_path / "config.yml").write_text(text, encoding="utf-8")
    return tmp_path


def _write_projects(tmp_path: Path, text: str = PROJECTS) -> Path:
    path = tmp_path / "projects.yml"
    path.write_text(text, encoding="utf-8")
    return path


def _args(command: str, config_dir: Path, *extra: str) -> list[str]:
    return [command, "--config-dir", str(config_dir), *extra]


async def _noop() -> None:
    pass


class _FakeClient:
    """Async context manager stub for cli.get_client."""

    def __init__(
        self,
        repos: Mapping[str, object] | None = None,
        unreachable: Sequence[str] = (),
        fetched: list[str] | None = None,
    ) -> None:
        self._repos = repos or {}
        self._unreachable = set(unreachable)
        self._fetched = fetched if fetched is not None else []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        pass

    async def get_repo(self, name: str) -> object:
        self._fetched.append(name)
        if name in self._unreachable:
            msg = f"cannot access repository {name!r}"
            raise ConfigError(msg)
        return make_repo(name)


def _change() -> Change:
    return Change("settings", Action.UPDATE, "description", "old", "new", _noop)


def _label(name: str, writes: list[str] | None = None) -> Change:
    log = writes if writes is not None else []

    async def _write_label() -> None:
        log.append(name)

    return Change("labels", Action.CREATE, f"label:{name}", None, name, _write_label)


def _rejected(target: str) -> Change:
    async def _raise() -> None:
        raise GitHubError(403, {"message": "Upgrade to GitHub Pro"})

    return Change("labels", Action.CREATE, target, None, "x", _raise)


def _github(
    monkeypatch: pytest.MonkeyPatch,
    repos: dict[str, list[Change] | Exception],
    *,
    unreachable: Sequence[str] = (),
) -> list[str]:
    """Stub only the GitHub boundary (client + managers) so CLI & reconciler run for real."""
    fetched: list[str] = []

    class _Manager:
        domain = "labels"

        async def plan(self, _client: object, repo: object, _desired: object) -> list[Change]:
            name = getattr(repo, "full_name", str(repo))
            outcome = repos[name]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    monkeypatch.setattr(
        cli, "get_client", lambda _token, **_kw: _FakeClient(repos, unreachable, fetched)
    )
    monkeypatch.setattr(reconciler, "build_managers", lambda **_kw: [_Manager()])
    return fetched


def _stub_plans(monkeypatch: pytest.MonkeyPatch, plans: list[Plan]) -> None:
    async def _plan_repos(_client: object, _targets: object, **_kw: object) -> list[Plan]:
        return plans

    monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
    monkeypatch.setattr(cli, "plan_repos", _plan_repos)


def _stub_projects_manager(
    monkeypatch: pytest.MonkeyPatch,
    plan_result: list[Change] | Exception,
    *,
    number: int | None = None,
) -> None:
    monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
    monkeypatch.setattr(cli, "GraphQLClient", lambda _client: object())

    class _Manager:
        def __init__(self, _gql: object) -> None:
            self.number = number

        async def plan(self, _desired: object) -> list[Change]:
            if isinstance(plan_result, Exception):
                raise plan_result
            return plan_result

    monkeypatch.setattr(cli, "ProjectsManager", _Manager)


def _stub_board(monkeypatch: pytest.MonkeyPatch, board: cli.Board | Exception) -> None:
    async def _fetch(_gql: object, _cfg: object) -> cli.Board:
        if isinstance(board, Exception):
            raise board
        return board

    monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
    monkeypatch.setattr(cli, "GraphQLClient", lambda _client: object())
    monkeypatch.setattr(cli, "fetch_board", _fetch)


def _board(
    last_update: str | None = None,
    *,
    items: list[BoardItem] | None = None,
    with_status_field: bool = True,
) -> cli.Board:
    default_items = [
        BoardItem(id="I1", repo="r", number=1, title="t", state="CLOSED", closed_at="2026-07-01")
    ]
    return cli.Board(
        id="PROJ",
        title="Fleet Roadmap",
        url="https://example/2",
        last_update=last_update,
        phase_order=[],
        status_field=StatusFieldInfo(id="F", options={"Todo": "o"}) if with_status_field else None,
        items=default_items if items is None else items,
    )


class _FixedDatetime(dt.datetime):
    """Pinned datetime.now() for deterministic status dedupe tests."""

    @classmethod
    def now(cls, tz: dt.tzinfo | None = None) -> _FixedDatetime:
        return cls(2026, 7, 8, tzinfo=tz)


# --- Entry point, validate, list-repos --------------------------------------------------


def test_no_args_and_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invoking with no args prints help; main() delegates to app()."""
    result = runner.invoke(cli.app, [])
    assert result.exit_code != 0
    assert "Usage" in result.stdout

    called: list[bool] = []
    monkeypatch.setattr(cli, "app", lambda: called.append(True))
    cli.main()
    assert called == [True]


@pytest.mark.parametrize(
    ("files", "exit_code", "stdout_sub", "stderr_sub"),
    [
        ({"config.yml": VALID}, 0, "valid", None),
        ({"config.yml": "repos:\n  - nope\n"}, 1, None, None),
        (
            {"config.yml": VALID, "new.yml": "repo:\n  - owner/x\n"},
            1,
            None,
            "new.yml declares no repos:, no applied config extends it",
        ),
    ],
)
def test_validate(
    tmp_path: Path,
    files: dict[str, str],
    exit_code: int,
    stdout_sub: str | None,
    stderr_sub: str | None,
) -> None:
    """Validate checks config syntax and rejects stray files."""
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    result = runner.invoke(cli.app, _args("validate", tmp_path))
    assert result.exit_code == exit_code
    if stdout_sub:
        assert stdout_sub in result.stdout
    if stderr_sub:
        assert stderr_sub in result.stderr


_FLEET_FILES = {
    "a.yml": "extends: base.yml\nrepos:\n  - owner/beta\n",
    "b.yml": "repos:\n  - owner/alpha\n",
    "base.yml": "settings:\n  description: shared\n",
}
_MULTI_OWNER_FILES = {"a.yml": "repos:\n  - alice/svc\n", "b.yml": "repos:\n  - bob/svc\n"}


@pytest.mark.parametrize(
    ("files", "extra", "exit_code", "expected_stdout"),
    [
        (_FLEET_FILES, [], 0, "owner/alpha\nowner/beta\n"),
        (_FLEET_FILES, ["--format", "names"], 0, "alpha,beta\n"),
        (_MULTI_OWNER_FILES, [], 0, "alice/svc\nbob/svc\n"),
        (_MULTI_OWNER_FILES, ["--format", "names"], 1, None),
        ({}, [], 1, None),
    ],
)
def test_list_repos(
    tmp_path: Path,
    files: dict[str, str],
    extra: list[str],
    exit_code: int,
    expected_stdout: str | None,
) -> None:
    """list-repos outputs sorted repos/CSV names and guards empty or multi-owner fleets."""
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    result = runner.invoke(cli.app, ["list-repos", "--config-dir", str(tmp_path), *extra])
    assert result.exit_code == exit_code
    if expected_stdout is not None:
        assert result.stdout == expected_stdout


# --- Fleet plan -------------------------------------------------------------------------


@dataclass(frozen=True)
class _PlanCase:
    plans: list[Plan]
    exit_code: int
    stdout: tuple[str, ...] = ()
    stderr: tuple[str, ...] = ()


@pytest.mark.parametrize(
    "case",
    [
        _PlanCase([Plan("owner/repo", [])], 0, ("in sync", "0 change(s) across 1 repo(s).")),
        _PlanCase(
            [
                Plan(
                    "owner/repo",
                    [
                        Change(
                            "rulesets",
                            Action.UPDATE,
                            "ruleset:main",
                            "refs/heads/old",
                            "refs/heads/[a-z]*",
                            _noop,
                        )
                    ],
                )
            ],
            0,
            ("refs/heads/[a-z]*", "1 change(s) across 1 repo(s)."),
        ),
        _PlanCase(
            [
                Plan("owner/old", warnings=["archived on GitHub — skipped"]),
                Plan("owner/explicit", note="archived"),
                Plan("owner/both", [_change()], warnings=["will be immediately archived"]),
            ],
            0,
            (
                "⚠ owner/old: archived on GitHub — skipped",
                "✓ owner/explicit: in sync (archived)",
                "⚠ will be immediately archived",
                "(2 warning(s))",
            ),
        ),
        _PlanCase(
            [
                Plan(
                    "owner/repo",
                    [_change(), Change.diagnostic("variables", "variable:REGION", "unset")],
                )
            ],
            1,
            ("description", "variable:REGION: unset", "1 change(s) across 1 repo(s)."),
            ("1 problem(s) in 1 repo(s) (owner/repo) — see the ! lines.",),
        ),
        _PlanCase(
            [Plan("owner/re[po]", [Change.diagnostic("repo", "owner/re[po]", "unreachable")])],
            1,
            stderr=("owner/re[po]",),
        ),
    ],
)
def test_plan_rendering_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: _PlanCase
) -> None:
    """Plan renders changes, warnings, notes, diagnostics, and Rich-escaped brackets properly."""
    _stub_plans(monkeypatch, case.plans)
    result = runner.invoke(cli.app, _args("plan", _write(tmp_path)))
    assert result.exit_code == case.exit_code
    for part in case.stdout:
        assert part in result.stdout
    for part in case.stderr:
        assert part in result.stderr


def test_plan_per_file_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each target pairs a repo with the settings of the file that lists it."""
    (tmp_path / "a.yml").write_text(
        "repos:\n  - Owner/One\nsettings:\n  description: first\n", encoding="utf-8"
    )
    (tmp_path / "b.yml").write_text(
        "repos:\n  - owner/two\nsettings:\n  description: second\n", encoding="utf-8"
    )
    seen: dict[str, str | None] = {}

    async def _capture(
        _client: object, targets: list[tuple[str, Config]], **_kw: object
    ) -> list[Plan]:
        for name, config in targets:
            assert config.settings is not None
            seen[name] = config.settings.description
        return [Plan(name, []) for name, _ in targets]

    monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
    monkeypatch.setattr(cli, "plan_repos", _capture)
    assert runner.invoke(cli.app, _args("plan", tmp_path)).exit_code == 0
    assert seen == {"Owner/One": "first", "owner/two": "second"}


def test_plan_repo_filtering_and_duplicate_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--repo filters case-insensitively; unknown or duplicate repos fail before GitHub calls."""
    (tmp_path / "a.yml").write_text("repos:\n  - Owner/One\n", encoding="utf-8")
    (tmp_path / "b.yml").write_text("repos:\n  - owner/two\n", encoding="utf-8")
    fetched = _github(monkeypatch, {"Owner/One": [_change()]})

    ok = runner.invoke(cli.app, _args("plan", tmp_path, "--repo", "owner/one"))
    assert ok.exit_code == 0
    assert fetched == ["Owner/One"]

    bad = runner.invoke(cli.app, _args("plan", tmp_path, "--repo", "owner/x[/y]"))
    assert bad.exit_code == 1
    assert "owner/x[/y]" in bad.stderr
    assert "not found in any config file" in bad.stderr

    (tmp_path / "dup.yml").write_text("repos:\n  - owner/two\n", encoding="utf-8")
    clients: list[object] = []
    monkeypatch.setattr(cli, "get_client", clients.append)
    for cmd, extra in (("plan", ()), ("apply", ("--yes",))):
        dup = runner.invoke(cli.app, _args(cmd, tmp_path, *extra))
        assert dup.exit_code == 1
        assert "owner/two is listed in both" in dup.stderr
    assert clients == []


def test_plan_error_isolation_and_unwrapped_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unreachable repos and failing managers isolate to `!` lines; tracebacks stay unwrapped."""
    _github(
        monkeypatch,
        {"owner/alpha": [_label("a")], "owner/gamma": [_label("c"), _label("d")]},
        unreachable=["owner/beta"],
    )
    res = runner.invoke(cli.app, _args("plan", _write(tmp_path, FLEET)))
    assert res.exit_code == 1
    for part in (
        "label:a",
        "label:c",
        "label:d",
        "cannot access repository 'owner/beta'",
        "3 change(s) across 3 repo(s).",
    ):
        assert part in res.stdout
    assert "1 problem(s) in 1 repo(s) (owner/beta) — see the ! lines." in res.stderr

    _github(monkeypatch, {"owner/alpha": TypeError("expected a file")})
    mgr = runner.invoke(cli.app, _args("plan", _write(tmp_path, "repos:\n  - owner/alpha\n")))
    assert mgr.exit_code == 1
    assert "TypeError: expected a file" in mgr.stdout

    frame = '  File "/a/very/long/path/' + "x" * 120 + '/codeowners.py", line 1, in plan'
    _stub_plans(
        monkeypatch,
        [
            Plan(
                "owner/alpha",
                [Change.diagnostic("codeowners", "plan", f"TypeError: boom\n{frame}")],
            )
        ],
    )
    tb = runner.invoke(cli.app, _args("plan", _write(tmp_path)))
    assert tb.exit_code == 1
    assert frame in tb.stdout.splitlines()


@dataclass(frozen=True)
class _FatalCase:
    mode: str
    command: str
    stderr: str
    traceback: bool = False


@pytest.mark.parametrize(
    "case",
    [
        _FatalCase("token", "plan", "error: no GitHub token"),
        _FatalCase("github", "plan", "error: GitHubError:"),
        _FatalCase("unexpected", "plan", "error: KeyError: 'unexpected shape'", traceback=True),
        _FatalCase("unexpected", "apply", "error: KeyError: 'unexpected shape'", traceback=True),
        _FatalCase("bad-creds", "plan", "error: BadCredentialsError:"),
        _FatalCase("source-secrets", "plan", "error: GitHubError:"),
    ],
)
def test_fleet_fatal_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: _FatalCase
) -> None:
    """Fleet-level errors exit 1 cleanly; only unexpected exceptions print a traceback."""
    cfg_text = VALID
    if case.mode == "token":

        def _no_tok(_t: str | None) -> object:
            msg = "no GitHub token"
            raise ConfigError(msg)

        monkeypatch.setattr(cli, "get_client", _no_tok)
    elif case.mode in ("github", "unexpected"):

        async def _boom(_c: object, _t: object, **_kw: object) -> list[Plan]:
            if case.mode == "github":
                raise GitHubError(403, {"message": "rate limited"}, None)
            msg = "unexpected shape"
            raise KeyError(msg)

        monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
        monkeypatch.setattr(cli, "plan_repos", _boom)
    elif case.mode == "bad-creds":
        cfg_text = FLEET
        _github(
            monkeypatch,
            {
                "owner/alpha": [],
                "owner/beta": BadCredentialsError(401, {"message": "Bad credentials"}),
                "owner/gamma": [],
            },
        )
    elif case.mode == "source-secrets":
        cfg_text = "repos:\n  - owner/repo\nsecrets:\n  - {name: TOKEN, value_from_env: TOKEN}\n"
        _github(monkeypatch, {"owner/repo": []})

        async def _src_boom(_client: object) -> dict[str, object]:
            raise GitHubError(500, {"message": "Server Error"})

        monkeypatch.setattr(reconciler, "source_secret_timestamps", _src_boom)

    extra = ["--yes"] if case.command == "apply" else []
    result = runner.invoke(cli.app, _args(case.command, _write(tmp_path, cfg_text), *extra))
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert case.stderr in result.stderr
    assert ("Traceback (most recent call last)" in result.stderr) is case.traceback


# --- Fleet apply ------------------------------------------------------------------------


def test_apply_clean_noop_declined_and_force_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apply handles clean writes, in-sync no-op, confirmation abort, and --force-secrets."""
    writes: list[str] = []
    _github(
        monkeypatch,
        {
            "owner/alpha": [_label("a1", writes), _label("a2", writes)],
            "owner/beta": [_label("b", writes)],
        },
    )
    ok = runner.invoke(
        cli.app,
        _args("apply", _write(tmp_path, "repos:\n  - owner/alpha\n  - owner/beta\n"), "--yes"),
    )
    assert ok.exit_code == 0
    assert sorted(writes) == ["a1", "a2", "b"]
    assert "✓ applied 3 change(s) in 2 repo(s)" in ok.stdout
    assert ok.stderr == ""

    _github(monkeypatch, {"owner/repo": []})
    noop = runner.invoke(cli.app, _args("apply", _write(tmp_path), "--yes"))
    assert noop.exit_code == 0
    assert "nothing to do" in noop.stdout

    declined_writes: list[str] = []
    _github(monkeypatch, {"owner/repo": [_label("a", declined_writes)]})
    declined = runner.invoke(cli.app, _args("apply", _write(tmp_path)), input="n\n")
    assert declined.exit_code == 1
    assert declined_writes == []
    assert declined.stderr.strip().splitlines() == ["error: aborted"]

    seen: list[bool] = []

    async def _capture(_c: object, _t: object, *, force_secrets: bool = False) -> list[Plan]:
        seen.append(force_secrets)
        return [Plan("owner/repo", [])]

    monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
    monkeypatch.setattr(cli, "plan_repos", _capture)
    cfg = _write(tmp_path)
    assert runner.invoke(cli.app, _args("apply", cfg, "--yes")).exit_code == 0
    assert runner.invoke(cli.app, _args("apply", cfg, "--yes", "--force-secrets")).exit_code == 0
    assert seen == [False, True]


def test_apply_skips_preflight_failures_and_continues_on_write_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipped repos, preflight failures, and rejected writes are reported without halting peers."""
    writes: list[str] = []
    _github(
        monkeypatch,
        {
            "owner/alpha": [_label("a", writes)],
            "owner/beta": [_rejected("label:bug"), _label("b2", writes)],
        },
        unreachable=["owner/gamma"],
    )
    res = runner.invoke(cli.app, _args("apply", _write(tmp_path, FLEET), "--yes"))
    assert res.exit_code == 1
    assert sorted(writes) == ["a", "b2"]
    assert "✓ applied 2 change(s) in 2 repo(s)" in res.stdout
    assert "failed owner/beta label:bug: GitHubError:" in res.stderr
    assert "🐛" not in res.stderr
    assert (
        "error: 1 change(s) failed in 1 repo(s) (owner/beta); 1 skipped (owner/gamma)."
        in res.stderr
    )

    prompt_writes: list[str] = []
    _github(monkeypatch, {"owner/alpha": [_label("a", prompt_writes)]}, unreachable=["owner/beta"])
    prompted = runner.invoke(
        cli.app,
        _args("apply", _write(tmp_path, "repos:\n  - owner/alpha\n  - owner/beta\n")),
        input="n\n",
    )
    assert prompted.exit_code == 1
    assert prompt_writes == []
    assert "skipped owner/beta" in prompted.stderr
    assert "Apply 1 change(s)?" in prompted.stdout

    pre_writes: list[str] = []

    def _missing() -> None:
        msg = "environment variable 'TOK_SRC' is not set or is empty"
        raise ConfigError(msg)

    secret = Change(
        "secrets",
        Action.CREATE,
        "secret:TOK",
        None,
        "(set)",
        _noop,
        secret=True,
        preflight=_missing,
    )
    _github(monkeypatch, {"owner/repo": [_label("a", pre_writes), secret]})
    pre = runner.invoke(cli.app, _args("apply", _write(tmp_path), "--yes"))
    assert pre.exit_code == 1
    assert pre_writes == []
    assert "TOK_SRC" in pre.stderr

    frame = '  File "/a/very/long/path/' + "x" * 120 + '/reconciler.py", line 1, in apply'

    async def _fail_apply(plans: list[Plan], reports: list[ApplyReport]) -> None:
        report = ApplyReport(plans[0])
        report.failed.append(
            (_change(), f"ValueError: boom\nTraceback (most recent call last):\n{frame}")
        )
        reports.append(report)

    monkeypatch.setattr(cli, "apply_plans", _fail_apply)
    _github(monkeypatch, {"owner/repo": [_change()]})
    tb = runner.invoke(cli.app, _args("apply", _write(tmp_path), "--yes"))
    assert tb.exit_code == 1
    assert frame in tb.stderr.splitlines()


@pytest.mark.parametrize("kind", ["401", "ctrl-c", "unreached"])
def test_apply_interruption_reporting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Interrupted apply reports unconfirmed and unreached plans cleanly."""
    writes: list[str] = []
    if kind == "unreached":

        async def _partial(plans: list[Plan], reports: list[ApplyReport]) -> None:
            reports.append(ApplyReport(plans[0], applied=list(plans[0].actionable)))
            raise BadCredentialsError(401, {"message": "Bad credentials"})

        monkeypatch.setattr(cli, "apply_plans", _partial)
        _github(
            monkeypatch,
            {
                "owner/alpha": [_label("a")],
                "owner/beta": [_label("b")],
                "owner/gamma": [_label("c")],
            },
        )
        res = runner.invoke(cli.app, _args("apply", _write(tmp_path, FLEET), "--yes"))
        assert res.exit_code == 1
        assert "not reached: owner/beta, owner/gamma" in res.stderr
        return

    async def _interrupt() -> None:
        if kind == "401":
            raise BadCredentialsError(401, {"message": "Bad credentials"})
        raise KeyboardInterrupt

    bad = Change(
        "labels", Action.CREATE, "label:b2", None, "b2", _interrupt, wave=1 if kind == "401" else 0
    )
    _github(
        monkeypatch,
        {
            "owner/alpha": [_label("a", writes)],
            "owner/beta": [_label("b1", writes), bad],
            "owner/gamma": [_label("c", writes)],
        },
    )
    res = runner.invoke(cli.app, _args("apply", _write(tmp_path, FLEET), "--yes"))
    assert res.exit_code != 0
    assert "not finished: owner/beta" in res.stderr


# --- projects sub-app: validate / plan / apply ------------------------------------------


@pytest.mark.parametrize(
    ("text", "exit_code", "expected"),
    [
        (PROJECTS, 0, "valid"),
        (
            'owner: nivintw\ntitle: "[wip] Roadmap"\nfields:\n  - name: T\n    data_type: date\n',
            0,
            "[wip] Roadmap",
        ),
        ("owner: nivintw\nnumber: 2\nfields: []\n", 1, None),
    ],
)
def test_projects_validate(tmp_path: Path, text: str, exit_code: int, expected: str | None) -> None:
    """Projects validate checks schema config and escapes bracketed titles."""
    result = runner.invoke(
        cli.app, ["projects", "validate", "-c", str(_write_projects(tmp_path, text))]
    )
    assert result.exit_code == exit_code
    if expected:
        assert expected in result.output


@dataclass(frozen=True)
class _ProjectsPlanCase:
    cfg: str
    result: list[Change] | Exception
    exit_code: int
    contains: tuple[str, ...]
    excludes: tuple[str, ...] = ()
    number: int | None = None


@pytest.mark.parametrize(
    "case",
    [
        _ProjectsPlanCase(PROJECTS, [], 0, ("in sync",), number=2),
        _ProjectsPlanCase(
            PROJECTS,
            [_change()],
            0,
            ("1 change(s) across 1 board(s).", "nivintw/#2"),
            ("(#2)",),
            number=2,
        ),
        _ProjectsPlanCase(
            TITLED_PROJECTS, [_change()], 0, ("nivintw/'Fleet Roadmap' (#47)",), number=47
        ),
        _ProjectsPlanCase(
            'owner: nivintw\ntitle: "Roadmap [/]"\nfields:\n  - name: T\n    data_type: date\n',
            [],
            0,
            ("Roadmap [/]",),
            number=3,
        ),
        _ProjectsPlanCase(
            PROJECTS,
            [Change.diagnostic("projects", "field:X", "cannot resolve")],
            1,
            ("field:X: cannot resolve", "1 problem(s) in 1 board(s) (nivintw/#2)"),
            number=2,
        ),
        _ProjectsPlanCase(
            PROJECTS, ProjectNotFoundError("board not found"), 1, ("board not found",)
        ),
        _ProjectsPlanCase(
            TITLED_PROJECTS,
            AmbiguousProjectError("2 boards titled 'Roadmap'"),
            1,
            ("2 boards titled",),
        ),
        _ProjectsPlanCase(
            PROJECTS, GitHubError(403, {"message": "nope"}, None), 1, ("error: GitHubError:",)
        ),
        _ProjectsPlanCase(
            PROJECTS, TypeError("bad payload"), 1, ("error: TypeError: bad payload", "Traceback")
        ),
    ],
)
def test_projects_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: _ProjectsPlanCase
) -> None:
    """Projects plan handles board labels, Rich markup safety, diagnostics, and errors."""
    _stub_projects_manager(monkeypatch, case.result, number=case.number)
    res = runner.invoke(
        cli.app, ["projects", "plan", "-c", str(_write_projects(tmp_path, case.cfg))]
    )
    assert res.exit_code == case.exit_code
    for needle in case.contains:
        assert needle in res.output
    for forbidden in case.excludes:
        assert forbidden not in res.output


def test_projects_apply_scenarios(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Projects apply handles no-op, confirmed write, declined abort, skipped problem, and 422."""
    cfg = str(_write_projects(tmp_path))

    _stub_projects_manager(monkeypatch, [])
    noop = runner.invoke(cli.app, ["projects", "apply", "-c", cfg, "--yes"])
    assert noop.exit_code == 0
    assert "nothing to do" in noop.stdout

    applied: list[bool] = []

    async def _mark() -> None:
        applied.append(True)

    _stub_projects_manager(
        monkeypatch, [Change("projects", Action.CREATE, "field:X", None, {}, _mark)]
    )
    assert runner.invoke(cli.app, ["projects", "apply", "-c", cfg], input="n\n").exit_code == 1
    assert applied == []

    ok = runner.invoke(cli.app, ["projects", "apply", "-c", cfg, "--yes"])
    assert ok.exit_code == 0
    assert applied == [True]
    assert "✓ applied 1 change(s) in 1 board(s)" in ok.stdout

    applied.clear()
    _stub_projects_manager(
        monkeypatch,
        [
            Change("projects", Action.CREATE, "field:X", None, {}, _mark),
            Change.diagnostic("projects", "field:Y", "bad"),
        ],
    )
    skipped = runner.invoke(cli.app, ["projects", "apply", "-c", cfg, "--yes"])
    assert skipped.exit_code == 1
    assert applied == []
    assert "1 skipped (nivintw/#2)." in skipped.stderr

    async def _boom() -> None:
        raise GitHubError(422, {"message": "bad"}, None)

    _stub_projects_manager(
        monkeypatch, [Change("projects", Action.CREATE, "field:X", None, {}, _boom)]
    )
    err = runner.invoke(cli.app, ["projects", "apply", "-c", cfg, "--yes"])
    assert err.exit_code == 1
    assert "failed nivintw/#2 field:X: GitHubError:" in err.stderr


# --- projects roadmap automations (status / reconcile / insights) -----------------------


@dataclass(frozen=True)
class _StatusCase:
    board: cli.Board | Exception
    extra: tuple[str, ...] = ()
    exit_code: int = 0
    posted: bool = False
    stdout: str | None = None


@pytest.mark.parametrize(
    "case",
    [
        _StatusCase(_board(), ("--dry-run",), stdout="COMPLETE"),
        _StatusCase(_board(), posted=True, stdout="COMPLETE"),
        _StatusCase(_board(last_update="2026-07-08T00:00:00Z"), stdout="skip"),
        _StatusCase(_board(items=[]), ("--force",), exit_code=1),
        _StatusCase(ProjectNotFoundError("board not found"), exit_code=1),
    ],
)
def test_projects_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: _StatusCase
) -> None:
    """Projects status handles dry-run, posting, dedupe window, empty-board guard, and 404."""
    _stub_board(monkeypatch, case.board)
    monkeypatch.setattr(cli.dt, "datetime", _FixedDatetime)
    posted: list[str] = []

    async def _post(_g: object, _b: object, health: str, _body: str) -> None:
        posted.append(health)

    monkeypatch.setattr(cli, "post_status_update", _post)
    result = runner.invoke(
        cli.app, ["projects", "status", "-c", str(_write_projects(tmp_path)), *case.extra]
    )
    assert result.exit_code == case.exit_code
    assert bool(posted) is case.posted
    if case.stdout:
        assert case.stdout in result.stdout


def test_projects_reconcile_scenarios(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Projects reconcile covers dry-run, apply, in-sync, decline, archive flag, and errors."""
    cfg = str(_write_projects(tmp_path))
    _stub_board(monkeypatch, _board())
    applied: list[bool] = []

    async def _mark() -> None:
        applied.append(True)

    change = Change("roadmap", Action.UPDATE, "status:x#1", "Todo", "Done", _mark)
    monkeypatch.setattr(cli, "plan_reconcile", lambda *_a, **_k: [change])

    dry = runner.invoke(cli.app, ["projects", "reconcile", "-c", cfg, "--dry-run"])
    assert dry.exit_code == 0
    assert applied == []
    assert "1 change(s)" in dry.stdout

    assert runner.invoke(cli.app, ["projects", "reconcile", "-c", cfg], input="n\n").exit_code == 1
    assert applied == []

    ok = runner.invoke(cli.app, ["projects", "reconcile", "-c", cfg, "--yes"])
    assert ok.exit_code == 0
    assert applied == [True]
    assert "✓ applied 1 change(s) in 1 board(s)" in ok.stdout

    seen_days: list[int | None] = []

    def _capture(
        _g: object, _b: object, _t: object, *, archive_after_days: int | None
    ) -> list[Change]:
        seen_days.append(archive_after_days)
        return []

    monkeypatch.setattr(cli, "plan_reconcile", _capture)
    sync = runner.invoke(
        cli.app, ["projects", "reconcile", "-c", cfg, "--archive-after-days", "-1"]
    )
    assert sync.exit_code == 0
    assert "in sync" in sync.stdout
    assert seen_days == [None]

    _stub_board(monkeypatch, _board(with_status_field=False))
    assert runner.invoke(cli.app, ["projects", "reconcile", "-c", cfg]).exit_code == 1

    _stub_board(monkeypatch, _board())

    async def _boom() -> None:
        raise GitHubError(422, {"message": "bad"}, None)

    monkeypatch.setattr(
        cli,
        "plan_reconcile",
        lambda *_a, **_k: [Change("roadmap", Action.UPDATE, "status:x#1", "Todo", "Done", _boom)],
    )
    err = runner.invoke(cli.app, ["projects", "reconcile", "-c", cfg, "--yes"])
    assert err.exit_code == 1
    assert "failed Fleet Roadmap status:x#1: GitHubError:" in err.stderr


def test_projects_insights_scenarios(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Projects insights writes SVG, handles GitHubError, and reports write OSError cleanly."""
    cfg = str(_write_projects(tmp_path))
    _stub_board(monkeypatch, _board())
    monkeypatch.setattr(cli, "render_insights_svg", lambda _b: "<svg>ok</svg>")

    out = tmp_path / "sub" / "insights.svg"
    ok = runner.invoke(cli.app, ["projects", "insights", "-c", cfg, "-o", str(out)])
    assert ok.exit_code == 0
    assert out.read_text(encoding="utf-8") == "<svg>ok</svg>"

    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    os_err = runner.invoke(
        cli.app, ["projects", "insights", "-c", cfg, "-o", str(blocker / "out.svg")]
    )
    assert os_err.exit_code == 1
    assert os_err.stderr.startswith("error: ")
    assert "Traceback" not in os_err.stderr

    _stub_board(monkeypatch, GitHubError(403, {"message": "nope"}, None))
    assert runner.invoke(cli.app, ["projects", "insights", "-c", cfg]).exit_code == 1
