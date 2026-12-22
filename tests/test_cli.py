# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the command-line interface."""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Self

import pytest
from conftest import make_repo
from typer.testing import CliRunner

from repo_management import cli, reconciler
from repo_management.changes import Action, Change
from repo_management.client import BadCredentialsError, GitHubError
from repo_management.config import ConfigError
from repo_management.managers.projects import AmbiguousProjectError, ProjectNotFoundError
from repo_management.reconciler import ApplyReport, Plan
from repo_management.roadmap import BoardItem, StatusFieldInfo

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from repo_management.config import Config

runner = CliRunner()

VALID = "repos:\n  - owner/repo\n"
FLEET = "repos:\n  - owner/alpha\n  - owner/beta\n  - owner/gamma\n"


def write(tmp_path: Path, text: str = VALID) -> Path:
    """Write ``config.yml`` into ``tmp_path`` and return the config directory."""
    (tmp_path / "config.yml").write_text(text, encoding="utf-8")
    return tmp_path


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
    """A label creation that records its write into ``writes``."""
    log = writes if writes is not None else []

    async def _write() -> None:
        log.append(name)

    return Change("labels", Action.CREATE, f"label:{name}", None, name, _write)


def _rejected(target: str) -> Change:
    """A write GitHub refuses with a 403."""

    async def _raise() -> None:
        raise GitHubError(403, {"message": "Upgrade to GitHub Pro"})

    return Change("labels", Action.CREATE, target, None, "x", _raise)


def _github(
    monkeypatch: pytest.MonkeyPatch,
    repos: dict[str, list[Change] | Exception],
    *,
    unreachable: Sequence[str] = (),
) -> list[str]:
    """Replace only the GitHub boundary: client creation and the managers."""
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
    """Make plan_repos return ``plans`` as-is, for tests of how the CLI presents them."""

    async def _plan_repos(_client: object, _targets: object, **_kw: object) -> list[Plan]:
        return plans

    monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
    monkeypatch.setattr(cli, "plan_repos", _plan_repos)


def _args(command: str, config_dir: Path, *extra: str) -> list[str]:
    return [command, "--config-dir", str(config_dir), *extra]


def test_validate_ok(tmp_path: Path) -> None:
    """Validate reports a valid config directory."""
    result = runner.invoke(cli.app, _args("validate", write(tmp_path)))
    assert result.exit_code == 0
    assert "valid" in result.stdout


def test_validate_bad(tmp_path: Path) -> None:
    """Validate exits non-zero on an invalid config."""
    result = runner.invoke(cli.app, _args("validate", write(tmp_path, "repos:\n  - nope\n")))
    assert result.exit_code == 1


def test_plan_shows_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan prints each repo's changes and the total."""
    _github(monkeypatch, {"owner/repo": [_change()]})

    result = runner.invoke(cli.app, _args("plan", write(tmp_path)))

    assert result.exit_code == 0
    assert "description" in result.stdout
    assert "1 change(s) across 1 repo(s)." in result.stdout


def test_plan_prints_brackets_in_a_change_literally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A branch pattern's brackets are data, and must not be swallowed as console markup."""
    change = Change(
        "rulesets",
        Action.UPDATE,
        "ruleset:main",
        "refs/heads/old",
        "refs/heads/[a-z]*",
        _noop,
    )
    _github(monkeypatch, {"owner/repo": [change]})

    result = runner.invoke(cli.app, _args("plan", write(tmp_path)))

    assert "refs/heads/[a-z]*" in result.stdout


def test_plan_in_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan reports an in-sync repo."""
    _github(monkeypatch, {"owner/repo": []})

    result = runner.invoke(cli.app, _args("plan", write(tmp_path)))

    assert result.exit_code == 0
    assert "in sync" in result.stdout
    assert "0 change(s) across 1 repo(s)." in result.stdout


def test_plan_repo_filter_plans_only_the_named_repo_across_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--repo picks one repo out of whichever file lists it and touches no other repo."""
    (tmp_path / "a.yml").write_text("repos:\n  - owner/one\n  - owner/two\n", encoding="utf-8")
    (tmp_path / "b.yml").write_text("repos:\n  - owner/three\n", encoding="utf-8")
    fetched = _github(monkeypatch, {"owner/three": [_change()]})

    result = runner.invoke(cli.app, _args("plan", tmp_path, "--repo", "owner/three"))

    assert result.exit_code == 0
    assert fetched == ["owner/three"]
    assert "1 change(s) across 1 repo(s)." in result.stdout


def test_plan_repo_filter_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unknown --repo exits non-zero before contacting GitHub."""
    fetched = _github(monkeypatch, {})

    result = runner.invoke(cli.app, _args("plan", write(tmp_path), "--repo", "other/repo"))

    assert result.exit_code == 1
    assert "not found in any config file" in result.stderr
    assert fetched == []


def test_a_repo_listed_in_two_files_errors_before_any_github_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repo in two applied files has ambiguous settings, so the run stops before GitHub."""
    (tmp_path / "a.yml").write_text("repos:\n  - owner/dup\n", encoding="utf-8")
    (tmp_path / "b.yml").write_text("repos:\n  - owner/dup\n", encoding="utf-8")
    clients: list[str | None] = []
    fetched = _github(monkeypatch, {})
    monkeypatch.setattr(cli, "get_client", clients.append)

    for command in ("plan", "apply"):
        result = runner.invoke(
            cli.app,
            _args(command, tmp_path, "--yes") if command == "apply" else _args(command, tmp_path),
        )
        assert result.exit_code == 1
        assert "owner/dup is listed in both" in result.stderr

    assert clients == []
    assert fetched == []


def test_plan_token_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing token surfaces as a non-zero exit with its message."""

    def _raise(_token: str | None) -> object:
        msg = "no GitHub token"
        raise ConfigError(msg)

    monkeypatch.setattr(cli, "get_client", _raise)

    result = runner.invoke(cli.app, _args("plan", write(tmp_path)))

    assert result.exit_code == 1
    assert "error: no GitHub token" in result.stderr


def test_plan_github_error_is_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A GitHubError escaping the planner exits cleanly, not with a traceback."""

    async def _raise(_client: object, _targets: object, **_kw: object) -> list[Plan]:
        raise GitHubError(403, {"message": "rate limited"}, None)

    monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
    monkeypatch.setattr(cli, "plan_repos", _raise)

    result = runner.invoke(cli.app, _args("plan", write(tmp_path)))

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "error: GitHubError:" in result.stderr


@pytest.mark.parametrize("command", ["plan", "apply"])
def test_an_unexpected_exception_prints_one_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """An unanticipated exception prints `error: <Type>: ...` and its traceback, not a crash."""

    async def _raise(_client: object, _targets: object, **_kw: object) -> list[Plan]:
        msg = "unexpected shape"
        raise KeyError(msg)

    monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
    monkeypatch.setattr(cli, "plan_repos", _raise)

    extra = ["--yes"] if command == "apply" else []
    result = runner.invoke(cli.app, _args(command, write(tmp_path), *extra))

    assert result.exit_code == 1
    assert "error: KeyError: 'unexpected shape'" in result.stderr
    assert "Traceback (most recent call last)" in result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_plan_prints_every_repo_when_one_fails_then_exits_non_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repo that can't be read gets a `!` line; every other repo's diff is still printed."""
    _github(
        monkeypatch,
        {"owner/alpha": [_label("a")], "owner/gamma": [_label("c"), _label("d")]},
        unreachable=["owner/beta"],
    )

    result = runner.invoke(cli.app, _args("plan", write(tmp_path, FLEET)))

    assert result.exit_code == 1
    assert "label:a" in result.stdout
    assert "label:c" in result.stdout  # the repo after the failure still planned
    assert "label:d" in result.stdout
    assert "cannot access repository 'owner/beta'" in result.stdout
    assert "3 change(s) across 3 repo(s)." in result.stdout
    assert "1 problem(s) in 1 repo(s) (owner/beta) — see the ! lines." in result.stderr


def test_plan_isolates_a_failing_manager_within_a_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manager that raises is reported against its repo as a `!` line, and the run fails."""
    _github(monkeypatch, {"owner/alpha": TypeError("expected a file")})

    result = runner.invoke(cli.app, _args("plan", write(tmp_path, "repos:\n  - owner/alpha\n")))

    assert result.exit_code == 1
    assert "TypeError: expected a file" in result.stdout
    assert "1 problem(s) in 1 repo(s) (owner/alpha)" in result.stderr


def test_plan_hard_errors_on_unresolved_but_shows_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan prints every resolvable line, then exits non-zero because a value is unresolved."""
    unresolved = Change.diagnostic("variables", "variable:REGION", "unset")
    _stub_plans(monkeypatch, [Plan("owner/repo", [_change(), unresolved])])

    result = runner.invoke(cli.app, _args("plan", write(tmp_path)))

    assert result.exit_code == 1
    assert "description" in result.stdout  # the resolvable change still shows
    assert "variable:REGION: unset" in result.stdout
    assert "1 change(s) across 1 repo(s)." in result.stdout  # the diagnostic isn't a change
    assert "1 problem(s) in 1 repo(s) (owner/repo) — see the ! lines." in result.stderr


def test_plan_rollup_escapes_a_repo_name_carrying_markup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repo name with brackets must survive the roll-up, not be eaten as Rich markup."""
    name = "owner/re[po]"
    _stub_plans(monkeypatch, [Plan(name, [Change.diagnostic("repo", name, "unreachable")])])

    result = runner.invoke(cli.app, _args("plan", write(tmp_path)))

    assert result.exit_code == 1
    assert name in result.stderr


def test_plan_prints_a_diagnostic_traceback_unwrapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `!` line carrying a traceback prints one frame per line, as apply's failures do."""
    frame = '  File "/a/very/long/path/' + "x" * 120 + '/codeowners.py", line 1, in plan'
    diagnostic = Change.diagnostic("codeowners", "plan", f"TypeError: boom\nTraceback:\n{frame}")
    _stub_plans(monkeypatch, [Plan("owner/alpha", [diagnostic])])

    result = runner.invoke(cli.app, _args("plan", write(tmp_path)))

    assert result.exit_code == 1
    assert frame in result.stdout.splitlines()


def test_an_error_message_with_brackets_prints_intact(tmp_path: Path) -> None:
    """A `[...]` in an error is text, not Rich markup — it must neither vanish nor crash."""
    result = runner.invoke(cli.app, _args("plan", write(tmp_path), "--repo", "owner/x[/y]"))

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "owner/x[/y]" in result.stderr


def test_apply_writes_every_change_and_exits_zero_on_a_clean_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clean apply writes every repo's changes, reports them, and exits 0."""
    writes: list[str] = []
    _github(
        monkeypatch,
        {
            "owner/alpha": [_label("a1", writes), _label("a2", writes)],
            "owner/beta": [_label("b", writes)],
        },
    )

    result = runner.invoke(
        cli.app,
        _args("apply", write(tmp_path, "repos:\n  - owner/alpha\n  - owner/beta\n"), "--yes"),
    )

    assert result.exit_code == 0
    assert sorted(writes) == ["a1", "a2", "b"]
    assert "✓ applied 3 change(s) in 2 repo(s)" in result.stdout
    assert result.stderr == ""


def test_apply_force_secrets_threads_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--force-secrets reaches the planner; without it the flag is False."""
    seen: list[bool] = []

    async def _capture(
        _client: object, _targets: object, *, force_secrets: bool = False
    ) -> list[Plan]:
        seen.append(force_secrets)
        return [Plan("owner/repo", [])]

    monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
    monkeypatch.setattr(cli, "plan_repos", _capture)
    config_dir = write(tmp_path)

    assert runner.invoke(cli.app, _args("apply", config_dir, "--yes")).exit_code == 0
    assert (
        runner.invoke(cli.app, _args("apply", config_dir, "--yes", "--force-secrets")).exit_code
        == 0
    )
    assert seen == [False, True]


def test_plan_hands_each_repo_its_own_files_settings_to_the_planner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each target pairs a repo with the settings of the file that lists it."""
    (tmp_path / "a.yml").write_text(
        "repos:\n  - owner/one\nsettings:\n  description: first\n", encoding="utf-8"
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

    result = runner.invoke(cli.app, _args("plan", tmp_path))

    assert result.exit_code == 0
    assert seen == {"owner/one": "first", "owner/two": "second"}


def test_apply_skips_a_repo_with_a_problem_and_writes_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repo with a problem is skipped and named; healthy repos are written; the run fails."""
    writes: list[str] = []
    _github(
        monkeypatch,
        {"owner/alpha": [_label("a", writes)], "owner/gamma": [_label("c", writes)]},
        unreachable=["owner/beta"],
    )

    result = runner.invoke(cli.app, _args("apply", write(tmp_path, FLEET), "--yes"))

    assert sorted(writes) == ["a", "c"]
    assert "✓ applied 2 change(s) in 2 repo(s)" in result.stdout
    assert "skipped owner/beta: 1 problem(s) — see the ! line(s) above" in result.stderr
    assert "error: 1 skipped (owner/beta)." in result.stderr
    assert result.exit_code == 1


def test_apply_names_a_skipped_repo_before_the_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The skipped repo is disclosed before the confirmation, and the prompt counts only writes."""
    writes: list[str] = []
    _github(monkeypatch, {"owner/alpha": [_label("a", writes)]}, unreachable=["owner/beta"])

    result = runner.invoke(
        cli.app,
        _args("apply", write(tmp_path, "repos:\n  - owner/alpha\n  - owner/beta\n")),
        input="n\n",
    )

    assert writes == []  # declined, so nothing was written
    assert "skipped owner/beta" in result.stderr
    assert "Apply 1 change(s)?" in result.stdout
    assert result.exit_code == 1


def test_apply_continues_after_a_failed_write_and_reports_it_at_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rejected write costs only itself: later writes in that repo and other repos still land."""
    writes: list[str] = []
    _github(
        monkeypatch,
        {
            "owner/alpha": [_rejected("label:bad"), _label("a2", writes)],
            "owner/beta": [_label("b", writes)],
        },
    )

    result = runner.invoke(
        cli.app,
        _args("apply", write(tmp_path, "repos:\n  - owner/alpha\n  - owner/beta\n"), "--yes"),
    )

    assert writes == ["a2", "b"]
    assert "✓ applied 2 change(s) in 2 repo(s)" in result.stdout
    assert "failed owner/alpha label:bad: GitHubError:" in result.stderr
    assert "error: 1 change(s) failed in 1 repo(s) (owner/alpha)." in result.stderr
    assert result.exit_code == 1


def test_apply_rollup_names_the_repos_that_failed_and_were_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The roll-up names failed and skipped repos, so it says what to re-run."""
    writes: list[str] = []
    _github(
        monkeypatch,
        {
            "owner/alpha": [_label("a", writes)],
            "owner/beta": [_rejected("label:bad")],
        },
        unreachable=["owner/gamma"],
    )

    result = runner.invoke(cli.app, _args("apply", write(tmp_path, FLEET), "--yes"))

    assert writes == ["a"]
    assert result.exit_code == 1
    assert (
        "error: 1 change(s) failed in 1 repo(s) (owner/beta); 1 skipped (owner/gamma)."
        in result.stderr
    )


def test_an_interrupted_apply_reports_what_landed_and_what_was_never_reached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run stopped partway by a 401 reports what landed and which plans had unconfirmed writes."""
    writes: list[str] = []

    async def _dead_token() -> None:
        raise BadCredentialsError(401, {"message": "Bad credentials"})

    expired = Change("labels", Action.CREATE, "label:b2", None, "b2", _dead_token, wave=1)
    _github(
        monkeypatch,
        {
            "owner/alpha": [_label("a", writes)],
            "owner/beta": [_label("b1", writes), expired],
            "owner/gamma": [_label("c", writes)],
        },
    )

    result = runner.invoke(cli.app, _args("apply", write(tmp_path, FLEET), "--yes"))

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "not finished: owner/beta (1 change(s) not confirmed)" in result.stderr
    assert "error: BadCredentialsError: {'message': 'Bad credentials'}" in result.stderr


def test_apply_skips_a_repo_whose_secret_value_cannot_be_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A secret whose value can't be resolved holds its repo back before any of its writes."""

    def _missing_value() -> None:
        msg = "environment variable 'TOK_SRC' is not set or is empty"
        raise ConfigError(msg)

    writes: list[str] = []

    async def _write_secret() -> None:
        writes.append("TOK")

    secret = Change(
        "secrets",
        Action.CREATE,
        "secret:TOK",
        None,
        "(set)",
        _write_secret,
        secret=True,
        preflight=_missing_value,
    )
    _github(monkeypatch, {"owner/repo": [_label("a", writes), secret]})

    result = runner.invoke(cli.app, _args("apply", write(tmp_path), "--yes"))

    assert result.exit_code == 1
    assert writes == []  # not even the label landed
    assert "skipped owner/repo" in result.stderr
    assert "TOK_SRC" in result.stderr


def test_apply_nothing_to_do(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply on an in-sync repo writes nothing and says so."""
    _github(monkeypatch, {"owner/repo": []})

    result = runner.invoke(cli.app, _args("apply", write(tmp_path), "--yes"))

    assert result.exit_code == 0
    assert "nothing to do" in result.stdout


def test_apply_declined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Declining the confirmation aborts with a non-zero exit and no writes."""
    writes: list[str] = []
    _github(monkeypatch, {"owner/repo": [_label("a", writes)]})

    result = runner.invoke(cli.app, _args("apply", write(tmp_path)), input="n\n")

    assert result.exit_code == 1
    assert writes == []
    assert "error: aborted" in result.stderr


def test_failed_write_line_keeps_a_colon_delimited_target_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A target like `label:bug` prints literally, not as the emoji shortcode `:bug:`."""
    _github(monkeypatch, {"owner/alpha": [_rejected("label:bug")]})

    result = runner.invoke(
        cli.app, _args("apply", write(tmp_path, "repos:\n  - owner/alpha\n"), "--yes")
    )

    assert "label:bug" in result.stderr
    assert "🐛" not in result.stderr


def test_apply_prints_a_failure_traceback_unwrapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected write failure's traceback prints one frame per line, never hard-wrapped."""
    frame = '  File "/a/very/long/path/' + "x" * 120 + '/reconciler.py", line 1, in apply'

    async def _apply_plans(plans: list[Plan], reports: list[ApplyReport]) -> None:
        report = ApplyReport(plans[0])
        report.failed.append(
            (_change(), f"ValueError: boom\nTraceback (most recent call last):\n{frame}")
        )
        reports.append(report)

    monkeypatch.setattr(cli, "apply_plans", _apply_plans)
    _github(monkeypatch, {"owner/repo": [_change()]})

    result = runner.invoke(cli.app, _args("apply", write(tmp_path), "--yes"))

    assert result.exit_code == 1
    assert frame in result.stderr.splitlines()


def _fleet(tmp_path: Path) -> Path:
    """Write a two-file config dir (one repo each) and return the directory."""
    (tmp_path / "a.yml").write_text("extends: base.yml\nrepos:\n  - owner/beta\n", encoding="utf-8")
    (tmp_path / "b.yml").write_text("repos:\n  - owner/alpha\n", encoding="utf-8")
    # A file without its own repos: is only a base, not an applied config.
    (tmp_path / "base.yml").write_text("settings:\n  description: shared\n", encoding="utf-8")
    return tmp_path


def test_list_repos_lines_sorted(tmp_path: Path) -> None:
    """list-repos prints the applied files' repos, sorted, one per line, skipping base files."""
    result = runner.invoke(cli.app, ["list-repos", "--config-dir", str(_fleet(tmp_path))])

    assert result.exit_code == 0
    assert result.stdout == "owner/alpha\nowner/beta\n"


def test_list_repos_names_are_owner_relative_csv(tmp_path: Path) -> None:
    """The names format emits one comma-separated line of bare names for a scoped token."""
    result = runner.invoke(
        cli.app, ["list-repos", "--config-dir", str(_fleet(tmp_path)), "--format", "names"]
    )

    assert result.exit_code == 0
    assert result.stdout.strip() == "alpha,beta"


def test_list_repos_empty_dir_errors(tmp_path: Path) -> None:
    """An empty config dir exits non-zero rather than printing an empty (fleet-wiping) set."""
    result = runner.invoke(cli.app, ["list-repos", "--config-dir", str(tmp_path)])

    assert result.exit_code == 1


def test_list_repos_names_rejects_multiple_owners(tmp_path: Path) -> None:
    """`--format names` fails loud on a multi-owner fleet rather than scoping the token wrong.

    A GitHub App token is per-owner, so stripping the owner from a cross-owner fleet would
    scope the token to the wrong owner's same-named repo. The command must error instead.
    """
    (tmp_path / "a.yml").write_text("repos:\n  - alice/svc\n", encoding="utf-8")
    (tmp_path / "b.yml").write_text("repos:\n  - bob/svc\n", encoding="utf-8")

    result = runner.invoke(
        cli.app, ["list-repos", "--config-dir", str(tmp_path), "--format", "names"]
    )

    assert result.exit_code == 1
    # The human-default `lines` format has no such restriction.
    lines = runner.invoke(cli.app, ["list-repos", "--config-dir", str(tmp_path)])
    assert lines.exit_code == 0
    assert lines.stdout == "alice/svc\nbob/svc\n"


def test_no_args_shows_help() -> None:
    """Invoking with no command prints help."""
    result = runner.invoke(cli.app, [])
    assert result.exit_code != 0
    assert "Usage" in result.stdout


def test_main_invokes_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """The console-script entry point runs the typer app."""
    called: list[bool] = []
    monkeypatch.setattr(cli, "app", lambda: called.append(True))
    cli.main()
    assert called == [True]


# --- projects sub-app -------------------------------------------------------------------

PROJECTS = "owner: nivintw\nnumber: 2\nfields:\n  - name: Target\n    data_type: date\n"
TITLED_PROJECTS = (
    "owner: nivintw\ntitle: Fleet Roadmap\nfields:\n  - name: Target\n    data_type: date\n"
)


def write_projects(tmp_path: Path, text: str = PROJECTS) -> Path:
    """Write a projects board config file and return its path."""
    path = tmp_path / "projects.yml"
    path.write_text(text, encoding="utf-8")
    return path


def _stub_manager(
    monkeypatch: pytest.MonkeyPatch,
    plan_result: list[Change] | Exception,
    *,
    number: int | None = None,
) -> None:
    """Wire the projects CLI onto a fake manager whose `plan` returns/raises `plan_result`."""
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


def test_projects_validate_ok(tmp_path: Path) -> None:
    """Projects validate reports a valid board config."""
    result = runner.invoke(cli.app, ["projects", "validate", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 0
    assert "valid" in result.stdout


def test_projects_validate_bad(tmp_path: Path) -> None:
    """Projects validate exits non-zero on an invalid board config."""
    path = write_projects(tmp_path, "owner: nivintw\nnumber: 2\nfields: []\n")
    result = runner.invoke(cli.app, ["projects", "validate", "-c", str(path)])
    assert result.exit_code == 1


def test_projects_plan_shows_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Projects plan prints the changes the manager returns."""
    _stub_manager(monkeypatch, [_change()])
    result = runner.invoke(cli.app, ["projects", "plan", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 0
    assert "1 change(s) across 1 board(s)." in result.stdout


def test_projects_plan_with_a_problem_fails_naming_the_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A board plan carrying a diagnostic prints it, then fails naming the board."""
    _stub_manager(monkeypatch, [Change.diagnostic("projects", "field:X", "cannot resolve")])
    result = runner.invoke(cli.app, ["projects", "plan", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 1
    assert "field:X: cannot resolve" in result.stdout
    assert "1 problem(s) in 1 board(s) (nivintw/#2) — see the ! lines." in result.stderr


def test_projects_apply_skips_a_board_with_a_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A board whose plan has a problem is skipped with no writes, and the run fails."""
    applied: list[bool] = []

    async def _mark() -> None:
        applied.append(True)

    _stub_manager(
        monkeypatch,
        [
            Change("projects", Action.CREATE, "field:X", None, {}, _mark),
            Change.diagnostic("projects", "field:Y", "cannot resolve"),
        ],
    )
    result = runner.invoke(
        cli.app, ["projects", "apply", "-c", str(write_projects(tmp_path)), "--yes"]
    )
    assert result.exit_code == 1
    assert applied == []
    assert "skipped nivintw/#2" in result.stderr
    assert "1 skipped (nivintw/#2)." in result.stderr


def test_projects_plan_unexpected_exception_prints_one_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unanticipated exception type from the board manager prints `error: <Type>: ...`."""
    _stub_manager(monkeypatch, TypeError("bad payload"))
    result = runner.invoke(cli.app, ["projects", "plan", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 1
    assert "error: TypeError: bad payload" in result.stderr
    assert "Traceback (most recent call last)" in result.stderr


def test_projects_plan_in_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Projects plan reports an in-sync board."""
    _stub_manager(monkeypatch, [])
    result = runner.invoke(cli.app, ["projects", "plan", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 0
    assert "in sync" in result.stdout


def test_projects_apply_applies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Projects apply runs each change's apply() after confirmation."""
    applied: list[bool] = []

    async def _mark() -> None:
        applied.append(True)

    change = Change("projects", Action.CREATE, "field:X", None, {}, _mark)
    _stub_manager(monkeypatch, [change])
    result = runner.invoke(
        cli.app, ["projects", "apply", "-c", str(write_projects(tmp_path)), "--yes"]
    )
    assert result.exit_code == 0
    assert applied == [True]
    assert "✓ applied 1 change(s) in 1 board(s)" in result.stdout


def test_projects_apply_nothing_to_do(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Projects apply short-circuits when the board is already in sync."""
    _stub_manager(monkeypatch, [])
    result = runner.invoke(
        cli.app, ["projects", "apply", "-c", str(write_projects(tmp_path)), "--yes"]
    )
    assert result.exit_code == 0
    assert "nothing to do" in result.stdout


def test_projects_apply_aborts_without_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Declining the confirmation prompt aborts without applying."""
    applied: list[bool] = []

    async def _mark() -> None:
        applied.append(True)

    change = Change("projects", Action.CREATE, "field:X", None, {}, _mark)
    _stub_manager(monkeypatch, [change])
    result = runner.invoke(
        cli.app, ["projects", "apply", "-c", str(write_projects(tmp_path))], input="n\n"
    )
    assert result.exit_code == 1
    assert applied == []


def test_projects_plan_board_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A board the token can't read exits non-zero with the error surfaced."""
    _stub_manager(monkeypatch, ProjectNotFoundError("board not found"))
    result = runner.invoke(cli.app, ["projects", "plan", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 1
    assert "board not found" in result.output


def test_projects_plan_ambiguous_title(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A title matching several boards exits non-zero rather than managing an arbitrary one."""
    _stub_manager(monkeypatch, AmbiguousProjectError("2 boards titled 'Roadmap'"))
    result = runner.invoke(
        cli.app,
        ["projects", "plan", "-c", str(write_projects(tmp_path, TITLED_PROJECTS))],
    )
    assert result.exit_code == 1
    assert "2 boards titled" in result.output


# --- projects roadmap automations (status / reconcile / insights) -----------------------


def _stub_board(monkeypatch: pytest.MonkeyPatch, board: cli.Board) -> None:
    """Wire the roadmap commands onto a fixed board, bypassing the network."""

    async def _fetch(_gql: object, _cfg: object) -> cli.Board:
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
    # Default: one closed item, so the board is non-empty (the status command's empty-board
    # guard would otherwise reject it) and computes COMPLETE (nothing open).
    return cli.Board(
        id="PROJ",
        title="Fleet Roadmap",
        url="https://example/2",
        last_update=last_update,
        phase_order=[],
        status_field=StatusFieldInfo(id="F", options={"Todo": "o"}) if with_status_field else None,
        items=[
            BoardItem(
                id="I1", repo="r", number=1, title="t", state="CLOSED", closed_at="2026-07-01"
            )
        ]
        if items is None
        else items,
    )


def test_projects_status_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Status --dry-run prints the computed label and body without posting."""
    _stub_board(monkeypatch, _board())
    posted: list[bool] = []

    async def _post(*_a: object) -> None:
        posted.append(True)

    monkeypatch.setattr(cli, "post_status_update", _post)
    result = runner.invoke(
        cli.app, ["projects", "status", "-c", str(write_projects(tmp_path)), "--dry-run"]
    )
    assert result.exit_code == 0
    assert posted == []
    assert "COMPLETE" in result.stdout


def test_projects_status_posts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Status posts when no recent update exists."""
    _stub_board(monkeypatch, _board())
    posted: list[str] = []

    async def _post(_g: object, _b: object, health: str, _body: str) -> None:
        posted.append(health)

    monkeypatch.setattr(cli, "post_status_update", _post)
    result = runner.invoke(cli.app, ["projects", "status", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 0
    assert posted == ["COMPLETE"]


def test_projects_status_dedupes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Status skips (no post) when a recent update is within the dedupe window."""
    _stub_board(monkeypatch, _board(last_update="2026-07-08T00:00:00Z"))
    monkeypatch.setattr(cli.dt, "datetime", _FixedDatetime)
    posted: list[bool] = []

    async def _post(*_a: object) -> None:
        posted.append(True)

    monkeypatch.setattr(cli, "post_status_update", _post)
    result = runner.invoke(cli.app, ["projects", "status", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 0
    assert posted == []
    assert "skip" in result.stdout


def test_projects_reconcile_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconcile --dry-run prints planned changes without applying."""
    _stub_board(monkeypatch, _board())
    applied: list[bool] = []

    async def _mark() -> None:
        applied.append(True)

    change = Change("roadmap", Action.UPDATE, "status:x#1", "Todo", "Done", _mark)
    monkeypatch.setattr(cli, "plan_reconcile", lambda *_a, **_k: [change])
    result = runner.invoke(
        cli.app, ["projects", "reconcile", "-c", str(write_projects(tmp_path)), "--dry-run"]
    )
    assert result.exit_code == 0
    assert applied == []
    assert "1 change(s)" in result.stdout


def test_projects_reconcile_applies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconcile --yes applies each planned change."""
    _stub_board(monkeypatch, _board())
    applied: list[bool] = []

    async def _mark() -> None:
        applied.append(True)

    change = Change("roadmap", Action.UPDATE, "status:x#1", "Todo", "Done", _mark)
    monkeypatch.setattr(cli, "plan_reconcile", lambda *_a, **_k: [change])
    result = runner.invoke(
        cli.app, ["projects", "reconcile", "-c", str(write_projects(tmp_path)), "--yes"]
    )
    assert result.exit_code == 0
    assert applied == [True]
    assert "✓ applied 1 change(s) in 1 board(s)" in result.stdout


def test_projects_reconcile_in_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconcile reports an in-sync board when nothing needs changing."""
    _stub_board(monkeypatch, _board())
    monkeypatch.setattr(cli, "plan_reconcile", lambda *_a, **_k: [])
    result = runner.invoke(cli.app, ["projects", "reconcile", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 0
    assert "in sync" in result.stdout


def test_projects_insights_writes_svg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Insights renders the SVG to the requested output path."""
    _stub_board(monkeypatch, _board())
    monkeypatch.setattr(cli, "render_insights_svg", lambda _board: "<svg>ok</svg>")
    out = tmp_path / "sub" / "insights.svg"
    result = runner.invoke(
        cli.app,
        ["projects", "insights", "-c", str(write_projects(tmp_path)), "-o", str(out)],
    )
    assert result.exit_code == 0
    assert out.read_text(encoding="utf-8") == "<svg>ok</svg>"


def test_projects_plan_github_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A GitHubError while planning the schema exits cleanly."""
    _stub_manager(monkeypatch, GitHubError(403, {"message": "nope"}, None))
    result = runner.invoke(cli.app, ["projects", "plan", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 1


def test_projects_apply_github_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A GitHubError while applying a schema change exits cleanly."""

    async def _boom() -> None:
        raise GitHubError(422, {"message": "bad"}, None)

    _stub_manager(monkeypatch, [Change("projects", Action.CREATE, "field:X", None, {}, _boom)])
    result = runner.invoke(
        cli.app, ["projects", "apply", "-c", str(write_projects(tmp_path)), "--yes"]
    )
    assert result.exit_code == 1
    assert "failed nivintw/#2 field:X: GitHubError:" in result.stderr
    assert "1 change(s) failed in 1 board(s) (nivintw/#2)." in result.stderr


def test_projects_status_empty_board_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Status refuses to post on a board with no issues/PRs, even with --force."""
    _stub_board(monkeypatch, _board(items=[]))
    posted: list[bool] = []

    async def _post(*_a: object) -> None:
        posted.append(True)

    monkeypatch.setattr(cli, "post_status_update", _post)
    result = runner.invoke(
        cli.app, ["projects", "status", "-c", str(write_projects(tmp_path)), "--force"]
    )
    assert result.exit_code == 1
    assert posted == []


def test_projects_reconcile_no_status_field_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconcile fails loud (not a green no-op) when the board has no Status field."""
    _stub_board(monkeypatch, _board(with_status_field=False))
    result = runner.invoke(cli.app, ["projects", "reconcile", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 1


def test_projects_reconcile_negative_archive_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A negative --archive-after-days disables archival (passes archive_after_days=None)."""
    _stub_board(monkeypatch, _board())
    seen: list[int | None] = []

    def _capture(
        _gql: object, _board: object, _today: object, *, archive_after_days: int | None
    ) -> list[Change]:
        seen.append(archive_after_days)
        return []

    monkeypatch.setattr(cli, "plan_reconcile", _capture)
    result = runner.invoke(
        cli.app,
        [
            "projects",
            "reconcile",
            "-c",
            str(write_projects(tmp_path)),
            "--archive-after-days",
            "-1",
        ],
    )
    assert result.exit_code == 0
    assert seen == [None]


def test_projects_status_board_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A board the token can't read exits non-zero from a roadmap command."""
    monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
    monkeypatch.setattr(cli, "GraphQLClient", lambda _client: object())

    async def _raise(_gql: object, _cfg: object) -> cli.Board:
        msg = "board not found"
        raise ProjectNotFoundError(msg)

    monkeypatch.setattr(cli, "fetch_board", _raise)
    result = runner.invoke(cli.app, ["projects", "status", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 1


def test_projects_insights_github_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A GitHubError while reading the board exits cleanly from a roadmap command."""
    monkeypatch.setattr(cli, "get_client", lambda _token, **_kw: _FakeClient())
    monkeypatch.setattr(cli, "GraphQLClient", lambda _client: object())

    async def _raise(_gql: object, _cfg: object) -> cli.Board:
        raise GitHubError(403, {"message": "nope"}, None)

    monkeypatch.setattr(cli, "fetch_board", _raise)
    result = runner.invoke(cli.app, ["projects", "insights", "-c", str(write_projects(tmp_path))])
    assert result.exit_code == 1


def test_projects_reconcile_declined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Declining the reconcile confirmation aborts without applying."""
    _stub_board(monkeypatch, _board())
    applied: list[bool] = []

    async def _mark() -> None:
        applied.append(True)

    change = Change("roadmap", Action.UPDATE, "status:x#1", "Todo", "Done", _mark)
    monkeypatch.setattr(cli, "plan_reconcile", lambda *_a, **_k: [change])
    result = runner.invoke(
        cli.app, ["projects", "reconcile", "-c", str(write_projects(tmp_path))], input="n\n"
    )
    assert result.exit_code == 1
    assert applied == []


def test_projects_reconcile_apply_github_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GitHubError while applying a reconcile change exits cleanly."""
    _stub_board(monkeypatch, _board())

    async def _boom() -> None:
        raise GitHubError(422, {"message": "bad"}, None)

    change = Change("roadmap", Action.UPDATE, "status:x#1", "Todo", "Done", _boom)
    monkeypatch.setattr(cli, "plan_reconcile", lambda *_a, **_k: [change])
    result = runner.invoke(
        cli.app, ["projects", "reconcile", "-c", str(write_projects(tmp_path)), "--yes"]
    )
    assert result.exit_code == 1
    assert "failed Fleet Roadmap status:x#1: GitHubError:" in result.stderr
    assert "1 change(s) failed in 1 board(s) (Fleet Roadmap)." in result.stderr


class _FixedDatetime(dt.datetime):
    """A datetime whose `now()` is pinned, so the dedupe window is deterministic."""

    @classmethod
    def now(cls, tz: dt.tzinfo | None = None) -> _FixedDatetime:
        return cls(2026, 7, 8, tzinfo=tz)


def test_projects_plan_names_the_number_a_title_resolved_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A title-addressed plan names the concrete board, so a destructive apply is checkable."""
    _stub_manager(monkeypatch, [_change()], number=47)
    result = runner.invoke(
        cli.app, ["projects", "plan", "-c", str(write_projects(tmp_path, TITLED_PROJECTS))]
    )
    assert result.exit_code == 0
    assert "nivintw/'Fleet Roadmap' (#47)" in result.output


def test_projects_plan_number_addressed_label_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A number is already in the label — don't render it twice."""
    _stub_manager(monkeypatch, [_change()], number=2)
    result = runner.invoke(cli.app, ["projects", "plan", "-c", str(write_projects(tmp_path))])
    assert "nivintw/#2" in result.output
    assert "(#2)" not in result.output


def test_projects_validate_does_not_read_a_title_as_console_markup(tmp_path: Path) -> None:
    """A bracketed title renders literally rather than being eaten (or crashing) as markup."""
    config = write_projects(
        tmp_path,
        'owner: nivintw\ntitle: "[wip] Roadmap"\nfields:\n  - name: T\n    data_type: date\n',
    )
    result = runner.invoke(cli.app, ["projects", "validate", "-c", str(config)])
    assert result.exit_code == 0
    assert "[wip] Roadmap" in result.output


def test_projects_plan_survives_an_unbalanced_markup_tag_in_a_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unbalanced tag in a title must not abort the command with a Rich MarkupError."""
    _stub_manager(monkeypatch, [], number=3)
    config = write_projects(
        tmp_path,
        'owner: nivintw\ntitle: "Roadmap [/]"\nfields:\n  - name: T\n    data_type: date\n',
    )
    result = runner.invoke(cli.app, ["projects", "plan", "-c", str(config)])
    assert result.exit_code == 0
    assert result.exception is None
    assert "Roadmap [/]" in result.output


def test_declining_the_prompt_prints_one_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Answering no at the confirmation prints `error: aborted` once and writes nothing."""
    writes: list[str] = []
    _github(monkeypatch, {"owner/repo": [_label("a", writes)]})

    result = runner.invoke(cli.app, _args("apply", write(tmp_path)), input="n\n")

    assert writes == []
    assert result.exit_code == 1
    assert result.stderr.strip().splitlines() == ["error: aborted"]


def test_ctrl_c_during_apply_reports_what_landed_and_what_was_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real Ctrl-C mid-apply reports what landed and the unfinished repo."""
    writes: list[str] = []

    async def _interrupt() -> None:
        raise KeyboardInterrupt

    interrupted = Change("labels", Action.CREATE, "label:b1", None, "b1", _interrupt)
    _github(
        monkeypatch,
        {
            "owner/alpha": [_label("a", writes)],
            "owner/beta": [interrupted, _label("b2", writes)],
            "owner/gamma": [_label("c", writes)],
        },
    )

    result = runner.invoke(cli.app, _args("apply", write(tmp_path, FLEET), "--yes"))

    assert result.exit_code != 0
    assert "not finished: owner/beta" in result.stderr


def test_a_rejected_token_while_planning_prints_one_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token GitHub rejects mid-plan ends the run with one error, not a `!` line per repo."""
    _github(
        monkeypatch,
        {
            "owner/alpha": [],
            "owner/beta": BadCredentialsError(401, {"message": "Bad credentials"}),
            "owner/gamma": [],
        },
    )

    result = runner.invoke(cli.app, _args("plan", write(tmp_path, FLEET)))

    assert result.exit_code == 1
    assert "error: BadCredentialsError: {'message': 'Bad credentials'}" in result.stderr
    assert "problem(s) in" not in result.stderr
    assert "! [" not in result.stdout


def test_a_failed_source_secret_read_prints_one_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If reading the source secrets fails outright, the run stops with one clean error."""
    _github(monkeypatch, {"owner/repo": []})

    async def _boom(_client: object) -> dict[str, object]:
        raise GitHubError(500, {"message": "Server Error"})

    monkeypatch.setattr(reconciler, "source_secret_timestamps", _boom)
    config = "repos:\n  - owner/repo\nsecrets:\n  - {name: TOKEN, value_from_env: TOKEN}\n"

    result = runner.invoke(cli.app, _args("plan", write(tmp_path, config)))

    assert result.exit_code == 1
    assert "error: GitHubError: {'message': 'Server Error'}" in result.stderr
    assert "owner/repo" not in result.stdout


def test_plan_prints_archived_warning_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An archived repo warning prints with ⚠ and warning count while exiting 0."""
    _stub_plans(
        monkeypatch,
        [
            Plan("owner/old", warnings=["archived on GitHub — skipped"]),
            Plan("owner/explicit", note="archived"),
        ],
    )

    result = runner.invoke(cli.app, _args("plan", write(tmp_path)))

    assert result.exit_code == 0
    assert "⚠ owner/old: archived on GitHub — skipped" in result.stdout
    assert "✓ owner/explicit: in sync (archived)" in result.stdout
    assert "(1 warning(s))" in result.stdout


def test_repo_filter_matches_regardless_of_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--repo finds a repo whatever case it's typed in, as GitHub does."""
    fetched = _github(monkeypatch, {"Owner/Repo": []})

    result = runner.invoke(
        cli.app,
        _args("plan", write(tmp_path, "repos:\n  - Owner/Repo\n"), "--repo", "owner/repo"),
    )

    assert result.exit_code == 0
    assert fetched == ["Owner/Repo"]


def test_a_stray_file_in_the_config_dir_is_an_error(tmp_path: Path) -> None:
    """A file with a misspelled repos: key isn't silently ignored."""
    write(tmp_path)
    (tmp_path / "new.yml").write_text("repo:\n  - owner/x\n", encoding="utf-8")

    result = runner.invoke(cli.app, _args("validate", tmp_path))

    assert result.exit_code == 1
    assert "new.yml declares no repos:, no applied config extends it" in result.stderr


def test_projects_insights_write_failure_prints_one_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An insights SVG that can't be written prints a clean error, not a traceback."""
    _stub_board(monkeypatch, _board())
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")

    result = runner.invoke(
        cli.app,
        [
            "projects",
            "insights",
            "-c",
            str(write_projects(tmp_path)),
            "-o",
            str(blocker / "out.svg"),
        ],
    )

    assert result.exit_code == 1
    assert result.stderr.startswith("error: ")
    assert "Traceback" not in result.stderr
