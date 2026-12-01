# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for GitHub client construction and repository lookup."""

from __future__ import annotations

import http.server
import json
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import ClassVar
from unittest.mock import MagicMock

import pytest
from conftest import make_secret
from github import Auth, BadCredentialsException, Github, GithubException

from repo_management import client as client_module
from repo_management.client import get_client, get_repo, source_secret_timestamps
from repo_management.config import ConfigError

_Response = tuple[int, dict[str, str], dict[str, object]]


def test_get_client_explicit_token() -> None:
    """An explicit token builds a client."""
    assert get_client("tok") is not None


def test_get_client_env_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """A client is built from GITHUB_TOKEN when no token is passed."""
    monkeypatch.setenv("GITHUB_TOKEN", "envtok")
    assert get_client() is not None


def test_get_client_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing token raises ConfigError."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="no GitHub token"):
        get_client()


def test_get_client_strips_a_trailing_newline() -> None:
    """A token read from a file carries a newline; that's not part of the credential."""
    auth = get_client("tok\n").requester.auth
    assert isinstance(auth, Auth.Token)
    assert auth.token == "tok"


@pytest.mark.parametrize("token", ["to k", "tok\x00en", "tok\nen", "tok—en"])
def test_get_client_rejects_a_token_that_cannot_be_a_header(token: str) -> None:
    """An unsendable token fails here, without its value in the message.

    Left to `requests`/`http.client`, the error would quote the whole Authorization header or
    repeat once per repository; a pasted em dash is printable but still can't be sent.
    """
    with pytest.raises(ConfigError, match="can't be sent as an HTTP header") as caught:
        get_client(token)
    assert token not in str(caught.value)
    assert "from --token" in str(caught.value)  # names where the bad value came from


def test_get_client_names_the_environment_as_the_bad_tokens_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bad token read from GITHUB_TOKEN is blamed on GITHUB_TOKEN, not on --token."""
    monkeypatch.setenv("GITHUB_TOKEN", "to k")
    with pytest.raises(ConfigError, match="from GITHUB_TOKEN"):
        get_client()


@pytest.mark.parametrize("token", [" ", "\n", " \t\n"])
def test_get_client_treats_a_whitespace_only_token_as_missing(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """A whitespace-only token (an empty secret plus a newline) reads as no token, cleanly."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="no GitHub token"):
        get_client(token)


def test_get_repo_success() -> None:
    """get_repo returns the repository from the client."""
    client = MagicMock()
    client.get_repo.return_value = "REPO"
    assert get_repo(client, "owner/repo") == "REPO"
    client.get_repo.assert_called_once_with("owner/repo")


def test_get_repo_failure() -> None:
    """A GithubException is wrapped in ConfigError."""
    client = MagicMock()
    client.get_repo.side_effect = GithubException(404, {"message": "Not Found"}, None)
    with pytest.raises(ConfigError, match="cannot access"):
        get_repo(client, "owner/missing")


def test_source_secret_timestamps_maps_name_to_updated_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source repo's secrets are read into a name -> updated_at map (values skipped)."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/source")
    updated = datetime(2026, 6, 1, tzinfo=UTC)
    client = MagicMock()
    client.get_repo.return_value.get_secrets.return_value = [
        make_secret("TOKEN", updated_at=updated),
        make_secret("UNDATED", updated_at=None),  # dropped — nothing to compare against
    ]

    assert source_secret_timestamps(client) == {"TOKEN": updated}
    client.get_repo.assert_called_once_with("owner/source")


def test_source_secret_timestamps_unset_repo_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no GITHUB_REPOSITORY (a local run) the map is empty and no API call is made."""
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    client = MagicMock()

    assert source_secret_timestamps(client) == {}
    client.get_repo.assert_not_called()


def test_source_secret_timestamps_unreadable_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A permission error reading the source secrets degrades to an empty map with a warning.

    The realistic failure is the token lacking secrets:read, which surfaces from
    ``get_secrets()`` (not ``get_repo``) — point the mock there so this test would catch a
    regression that moved the fetch outside the try.
    """
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/source")
    client = MagicMock()
    client.get_repo.return_value.get_secrets.side_effect = GithubException(
        403, {"message": "Resource not accessible by integration"}, None
    )

    with pytest.warns(UserWarning, match="force-secrets"):
        assert source_secret_timestamps(client) == {}


def test_source_secret_timestamps_lets_a_dead_token_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejected token is the run's failure, not a reason to suggest --force-secrets."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/source")
    client = MagicMock()
    client.get_repo.side_effect = BadCredentialsException(401, {"message": "Bad credentials"})

    with pytest.raises(BadCredentialsException):
        source_secret_timestamps(client)


class _Scripted(http.server.BaseHTTPRequestHandler):
    """Answers each request with the next scripted response, repeating the last one."""

    script: ClassVar[list[_Response]] = []
    hits: ClassVar[int] = 0

    def do_GET(self) -> None:
        status, headers, body = _Scripted.script[min(_Scripted.hits, len(_Scripted.script) - 1)]
        _Scripted.hits += 1
        payload = json.dumps(body).encode()
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", **headers}.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib's name
        """Keep request logs out of the test output."""


@pytest.fixture
def fake_github() -> Iterator[Callable[..., Github]]:
    """A local server playing a script, and a client wired with the real RETRY policy."""
    server = http.server.HTTPServer(("127.0.0.1", 0), _Scripted)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def _client(*script: _Response) -> Github:
        _Scripted.script, _Scripted.hits = list(script), 0
        base = f"http://127.0.0.1:{server.server_port}"
        # The real policy with its sleeps removed, so a dozen retries run in milliseconds.
        retry = client_module.RETRY.new(backoff_factor=0)
        return Github(auth=Auth.Token("t"), base_url=base, retry=retry)

    yield _client
    server.shutdown()


_REPO: _Response = (200, {}, {"full_name": "o/r", "name": "r"})
_NOW = {"Retry-After": "0"}


@pytest.mark.parametrize(
    "passing",
    [
        (403, _NOW, {"message": "You have exceeded a secondary rate limit."}),
        (429, _NOW, {"message": "Too many requests"}),
        (502, _NOW, {"message": "Server Error"}),
    ],
    ids=["secondary-rate-limit-403", "429", "5xx"],
)
def test_a_condition_that_clears_on_its_own_is_waited_out(
    fake_github: Callable[..., Github], passing: _Response
) -> None:
    """A rate limit or server error is retried until it clears, never failed back to the caller.

    PyGithub's default gives up after ten tries; here the bound is the workflow job's timeout,
    so the request has to outlast more failures than that default allows.
    """
    gh = fake_github(*([passing] * 12), _REPO)

    assert gh.get_repo("o/r").full_name == "o/r"
    assert _Scripted.hits == 13


def test_get_client_uses_the_unbounded_retry_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client the CLI builds carries RETRY, not PyGithub's give-up-after-ten default."""
    built: dict[str, object] = {}
    monkeypatch.setattr(client_module, "Github", lambda **kwargs: built.update(kwargs))

    get_client("tok")

    assert built["retry"] is client_module.RETRY
