# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for AsyncGitHubClient: auth, retries, backoff, caching, pagination, and repo creation."""

from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import FakeGitHub, make_public_key, make_repo_payload, make_secret_item
from nacl import public

from repo_management import client as client_module
from repo_management.client import (
    AsyncGitHubClient,
    BadCredentialsError,
    ClientOptions,
    GitHubError,
    NotFoundError,
    build_create_repo_payload,
    encrypt_secret,
    get_client,
    get_repo,
    parse_ratelimit_reset,
    parse_retry_after,
    resolve_token,
    source_secret_timestamps,
)
from repo_management.config import ConfigError, Settings, SharedConfig


async def test_get_client_explicit_token() -> None:
    """An explicit token builds an AsyncGitHubClient."""
    async with get_client("tok") as gh:
        assert gh is not None


async def test_get_client_env_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """A client is built from GITHUB_TOKEN when no token is passed."""
    monkeypatch.setenv("GITHUB_TOKEN", "envtok")
    async with get_client() as gh:
        assert gh is not None


def test_get_client_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing token raises ConfigError."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="no GitHub token"):
        get_client()


def test_resolve_token_strips_trailing_newline() -> None:
    """A token read from a file carries a newline; that's not part of the credential."""
    assert resolve_token("tok\n") == "tok"


@pytest.mark.parametrize("token", ["to k", "tok\x00en", "tok\nen", "tok—en"])
def test_resolve_token_rejects_unsendable_header(token: str) -> None:
    """An unsendable token fails upfront without leaking its value."""
    with pytest.raises(ConfigError, match="can't be sent as an HTTP header") as caught:
        resolve_token(token)
    assert token not in str(caught.value)
    assert "from --token" in str(caught.value)


def test_resolve_token_names_env_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bad token read from GITHUB_TOKEN names GITHUB_TOKEN in the error."""
    monkeypatch.setenv("GITHUB_TOKEN", "to k")
    with pytest.raises(ConfigError, match="from GITHUB_TOKEN"):
        resolve_token()


@pytest.mark.parametrize("token", [" ", "\n", " \t\n"])
def test_resolve_token_treats_whitespace_only_as_missing(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """Whitespace-only tokens count as missing."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="no GitHub token"):
        resolve_token(token)


async def test_get_repo_success(fake_gh: FakeGitHub) -> None:
    """get_repo fetches and wraps a repository payload."""
    fake_gh.on("GET", "/repos/owner/repo", make_repo_payload("owner/repo", topics=["python"]))
    repo = await get_repo(fake_gh.client, "owner/repo")
    assert repo.full_name == "owner/repo"
    assert repo.topics == ["python"]


async def test_get_repo_failure_wraps_in_config_error(fake_gh: FakeGitHub) -> None:
    """A non-fatal GitHubError from get_repo is wrapped in ConfigError."""
    with pytest.raises(ConfigError, match="cannot access"):
        await get_repo(fake_gh.client, "owner/missing")


async def test_get_repo_lets_401_escape(fake_gh: FakeGitHub) -> None:
    """401 BadCredentialsError escapes unwrapped as FLEET_FATAL."""
    fake_gh.on("GET", "/repos/owner/repo", {"message": "Bad credentials"}, status=401)
    with pytest.raises(BadCredentialsError):
        await get_repo(fake_gh.client, "owner/repo")


async def test_source_secret_timestamps_maps_name_to_updated_at(
    monkeypatch: pytest.MonkeyPatch, fake_gh: FakeGitHub
) -> None:
    """Source secrets are fetched directly (no extra GET /repos/{source}) and parsed."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/source")
    updated = datetime(2026, 6, 1, tzinfo=UTC)
    fake_gh.on(
        "GET",
        "/repos/owner/source/actions/secrets",
        {"secrets": [make_secret_item("TOKEN", updated), make_secret_item("UNDATED")]},
    )

    assert await source_secret_timestamps(fake_gh.client) == {"TOKEN": updated}
    assert fake_gh.calls_to("GET", "/repos/owner/source") == []
    # Calling list_repo_secrets again hits the fleet cache instead of making a second GET.
    again = await fake_gh.client.list_repo_secrets("owner/source")
    assert len(again) == 2
    assert len(fake_gh.calls_to("GET", "/repos/owner/source/actions/secrets")) == 1


async def test_source_secret_timestamps_unset_repo_is_empty(
    monkeypatch: pytest.MonkeyPatch, fake_gh: FakeGitHub
) -> None:
    """With no GITHUB_REPOSITORY the map is empty and no API call is made."""
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert await source_secret_timestamps(fake_gh.client) == {}
    assert fake_gh.calls == []


async def test_source_secret_timestamps_unreadable_falls_back(
    monkeypatch: pytest.MonkeyPatch, fake_gh: FakeGitHub
) -> None:
    """A permission error reading source secrets warns and falls back to empty."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/source")
    fake_gh.on(
        "GET",
        "/repos/owner/source/actions/secrets",
        {"message": "Resource not accessible by integration"},
        status=403,
    )
    with pytest.warns(UserWarning, match="force-secrets"):
        assert await source_secret_timestamps(fake_gh.client) == {}


async def test_source_secret_timestamps_lets_dead_token_escape(
    monkeypatch: pytest.MonkeyPatch, fake_gh: FakeGitHub
) -> None:
    """401 propagates instead of suggesting --force-secrets."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/source")
    fake_gh.on(
        "GET", "/repos/owner/source/actions/secrets", {"message": "Bad credentials"}, status=401
    )
    with pytest.raises(BadCredentialsError):
        await source_secret_timestamps(fake_gh.client)


@pytest.mark.parametrize(
    ("status", "headers", "body"),
    [
        (403, {"Retry-After": "0"}, {"message": "You have exceeded a secondary rate limit."}),
        (429, {"Retry-After": "0"}, {"message": "Too many requests"}),
        (502, {"Retry-After": "0"}, {"message": "Server Error"}),
    ],
    ids=["secondary-rate-limit-403", "429", "5xx"],
)
async def test_retryable_conditions_are_waited_out_beyond_ten_attempts(
    status: int, headers: dict[str, str], body: dict[str, str]
) -> None:
    """Rate limits and 5xx are retried unboundedly until they clear."""
    fake = FakeGitHub(base_backoff=0.0)
    for _ in range(12):
        fake.on("GET", "/repos/o/r", body, status=status, headers=headers, once=True)
    fake.on("GET", "/repos/o/r", make_repo_payload("o/r"))

    repo = await fake.client.get_repo("o/r")
    assert repo.full_name == "o/r"
    assert len(fake.calls_to("GET", "/repos/o/r")) == 13


async def test_non_rate_limit_403_is_not_retried(fake_gh: FakeGitHub) -> None:
    """A permission 403 fails immediately without retrying."""
    fake_gh.on(
        "GET", "/repos/o/r", {"message": "Resource not accessible by integration"}, status=403
    )
    with pytest.raises(GitHubError) as caught:
        await fake_gh.client.get_repo("o/r")
    assert caught.value.status == 403
    assert len(fake_gh.calls_to("GET", "/repos/o/r")) == 1


async def test_retry_honors_github_retry_after_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """When GitHub sends Retry-After on 429, we sleep for that exact duration."""
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    fake = FakeGitHub(base_backoff=1.0)
    fake.on(
        "GET",
        "/repos/o/r",
        {"message": "rate limited"},
        status=429,
        headers={"Retry-After": "17"},
        once=True,
    )
    fake.on("GET", "/repos/o/r", make_repo_payload("o/r"))

    await fake.client.get_repo("o/r")
    assert any(pytest.approx(17.0, abs=0.5) == s for s in sleeps)


async def test_retry_honors_ratelimit_reset_when_retry_after_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When X-RateLimit-Remaining is 0 with X-RateLimit-Reset, wait until reset + 1s."""
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    future = int((datetime.now(tz=UTC) + timedelta(seconds=25)).timestamp())
    fake = FakeGitHub(base_backoff=1.0)
    fake.on(
        "GET",
        "/repos/o/r",
        {"message": "API rate limit exceeded"},
        status=403,
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(future)},
        once=True,
    )
    fake.on("GET", "/repos/o/r", make_repo_payload("o/r"))

    await fake.client.get_repo("o/r")
    assert any(24.0 <= s <= 28.0 for s in sleeps)


async def test_retry_uses_exponential_backoff_with_jitter_when_no_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without Retry-After or X-RateLimit-Reset, retries use jittered exponential backoff."""
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    fake = FakeGitHub(base_backoff=1.0)
    for _ in range(3):
        fake.on("GET", "/repos/o/r", {"message": "Too many requests"}, status=429, once=True)
    fake.on("GET", "/repos/o/r", make_repo_payload("o/r"))

    await fake.client.get_repo("o/r")
    # Equal jitter ranges: attempt 0 -> [0.5, 1.0], attempt 1 -> [1.0, 2.0], attempt 2 -> [2.0, 4.0]
    assert len(sleeps) >= 3
    assert 0.5 <= sleeps[0] <= 1.0
    assert 1.0 <= sleeps[1] <= 2.0
    assert 2.0 <= sleeps[2] <= 4.0


async def test_transport_error_is_retried() -> None:
    """Transient httpx transport errors are retried until the request succeeds."""
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            msg = "connection reset"
            raise httpx.ConnectError(msg)
        return httpx.Response(200, json=make_repo_payload("o/r"))

    async with AsyncGitHubClient(
        "tok",
        options=ClientOptions(base_backoff=0.0),
        transport=httpx.MockTransport(handler),
    ) as gh:
        repo = await gh.get_repo("o/r")
    assert repo.full_name == "o/r"
    assert attempts == 3


def test_parse_retry_after_variants() -> None:
    """Retry-After parses both delta-seconds and HTTP-date formats cleanly."""
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after("42", now=now) == 42.0
    assert parse_retry_after("Mon, 01 Jun 2026 12:00:30 GMT", now=now) == 30.0
    assert parse_retry_after("not-a-date", now=now) is None
    assert parse_retry_after("", now=now) is None


def test_parse_ratelimit_reset_only_when_exhausted() -> None:
    """X-RateLimit-Reset is ignored unless X-RateLimit-Remaining is 0."""
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    reset = str(int((now + timedelta(seconds=10)).timestamp()))
    assert (
        parse_ratelimit_reset({"x-ratelimit-remaining": "5", "x-ratelimit-reset": reset}, now=now)
        is None
    )
    assert (
        parse_ratelimit_reset({"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset}, now=now)
        == 11.0
    )


async def test_cached_get_coalesces_concurrent_requests(fake_gh: FakeGitHub) -> None:
    """Concurrent callers asking for the same fleet resource trigger only one HTTP GET."""
    fake_gh.on("GET", "/orgs/myorg/teams/core", {"id": 42, "slug": "core"})

    results = await asyncio.gather(*(fake_gh.client.get_team("myorg", "core") for _ in range(10)))
    assert all(r["id"] == 42 for r in results)
    assert len(fake_gh.calls_to("GET", "/orgs/myorg/teams/core")) == 1


async def test_paginate_follows_link_next_with_per_page_100(fake_gh: FakeGitHub) -> None:
    """Paginate requests per_page=100 and follows Link rel=next headers."""
    fake_gh.on(
        "GET",
        "/repos/o/r/labels",
        [{"name": "a"}],
        headers={"Link": '<https://api.github.com/repos/o/r/labels?page=2>; rel="next"'},
        once=True,
    )
    fake_gh.on("GET", "/repos/o/r/labels", [{"name": "b"}], once=True)

    items = await fake_gh.client.paginate("/repos/o/r/labels")
    assert [i["name"] for i in items] == ["a", "b"]
    first_call = fake_gh.calls_to("GET", "/repos/o/r/labels")[0]
    assert first_call.params["per_page"] == "100"


async def test_put_secret_encrypts_with_cached_public_key(fake_gh: FakeGitHub) -> None:
    """Secrets are sealed-box encrypted and reuse one cached public-key GET per scope."""
    priv, pub_payload = make_public_key("k-99")
    fake_gh.on("GET", "/repos/o/r/actions/secrets/public-key", pub_payload)
    fake_gh.on("PUT", "/repos/o/r/actions/secrets/FIRST", None, status=204)
    fake_gh.on("PUT", "/repos/o/r/actions/secrets/SECOND", None, status=204)

    await asyncio.gather(
        fake_gh.client.put_secret("/repos/o/r/actions/secrets", "FIRST", "alpha"),
        fake_gh.client.put_secret("/repos/o/r/actions/secrets", "SECOND", "beta"),
    )

    assert len(fake_gh.calls_to("GET", "/repos/o/r/actions/secrets/public-key")) == 1
    first_body = fake_gh.calls_to("PUT", "/repos/o/r/actions/secrets/FIRST")[0].json_body
    assert first_body["key_id"] == "k-99"
    decrypted = public.SealedBox(priv).decrypt(base64.b64decode(first_body["encrypted_value"]))
    assert decrypted == b"alpha"


def test_encrypt_secret_roundtrip() -> None:
    """encrypt_secret produces valid libsodium sealed-box ciphertext."""
    priv, pub_payload = make_public_key()
    cipher = encrypt_secret(pub_payload["key"], "super-secret")
    assert public.SealedBox(priv).decrypt(base64.b64decode(cipher)) == b"super-secret"


async def test_create_repo_in_organization(fake_gh: FakeGitHub) -> None:
    """Org-owned missing repos are created via POST /orgs/{org}/repos with declared visibility."""
    fake_gh.on("GET", "/users/myorg", {"login": "myorg", "type": "Organization"})
    fake_gh.on(
        "POST",
        "/orgs/myorg/repos",
        make_repo_payload("myorg/new-repo", is_org=True, size=0, private=False),
        status=201,
    )

    desired = SharedConfig(settings=Settings(private=False, description="hello", has_wiki=False))
    repo = await fake_gh.client.create_repo("myorg/new-repo", desired)

    assert repo.full_name == "myorg/new-repo"
    sent = fake_gh.calls_to("POST", "/orgs/myorg/repos")[0].json_body
    assert sent["name"] == "new-repo"
    assert sent["private"] is False
    assert sent["auto_init"] is False
    assert sent["description"] == "hello"
    assert sent["has_wiki"] is False


async def test_create_repo_in_personal_account(fake_gh: FakeGitHub) -> None:
    """Personal missing repos verify GET /user matches owner and call POST /user/repos."""
    fake_gh.on("GET", "/users/alice", {"login": "alice", "type": "User"})
    fake_gh.on("GET", "/user", {"login": "alice"})
    fake_gh.on(
        "POST",
        "/user/repos",
        make_repo_payload("alice/tool", is_org=False, size=0, private=True),
        status=201,
    )

    repo = await fake_gh.client.create_repo(
        "alice/tool", SharedConfig(settings=Settings(private=True))
    )
    assert repo.full_name == "alice/tool"
    sent = fake_gh.calls_to("POST", "/user/repos")[0].json_body
    assert sent == {"name": "tool", "auto_init": False, "private": True}


async def test_create_repo_personal_with_app_token_gives_clear_error(fake_gh: FakeGitHub) -> None:
    """When GET /user fails (GitHub App installation token), explain a PAT is needed."""
    fake_gh.on("GET", "/users/alice", {"login": "alice", "type": "User"})
    fake_gh.on("GET", "/user", {"message": "Resource not accessible by integration"}, status=403)

    with pytest.raises(ConfigError, match="user-authenticated token"):
        await fake_gh.client.create_repo(
            "alice/tool", SharedConfig(settings=Settings(private=True))
        )


async def test_create_repo_already_exists_422_gives_clear_error(fake_gh: FakeGitHub) -> None:
    """A 422 'already exists' explains the repo may be private and inaccessible."""
    fake_gh.on("GET", "/users/myorg", {"login": "myorg", "type": "Organization"})
    fake_gh.on(
        "POST",
        "/orgs/myorg/repos",
        {"message": "Repository creation failed.", "errors": [{"message": "name already exists"}]},
        status=422,
    )

    with pytest.raises(ConfigError, match="already exists"):
        await fake_gh.client.create_repo(
            "myorg/secret-repo", SharedConfig(settings=Settings(private=True))
        )


def test_build_create_repo_payload_requires_explicit_visibility_and_maps_values() -> None:
    """Visibility must be explicitly specified; internal is rejected for personal users."""
    with pytest.raises(ConfigError, match="explicitly specified"):
        build_create_repo_payload("r", None, is_org=False)
    with pytest.raises(ConfigError, match="explicitly specified"):
        build_create_repo_payload("r", Settings(description="no vis"), is_org=True)
    assert build_create_repo_payload("r", Settings(private=True), is_org=False)["private"] is True
    assert (
        build_create_repo_payload("r", Settings(visibility="internal"), is_org=True)["visibility"]
        == "internal"
    )
    assert (
        build_create_repo_payload("r", Settings(visibility="public"), is_org=False)["private"]
        is False
    )
    with pytest.raises(ConfigError, match="internal"):
        build_create_repo_payload("r", Settings(visibility="internal"), is_org=False)


async def test_client_not_found_raises_not_found_error(fake_gh: FakeGitHub) -> None:
    """HTTP 404 raises NotFoundError (a subclass of GitHubError)."""
    with pytest.raises(NotFoundError):
        await fake_gh.client.get_repo("o/missing")


def test_get_client_passes_concurrency_option(monkeypatch: pytest.MonkeyPatch) -> None:
    """get_client forwards max_concurrency into ClientOptions."""
    captured: dict[str, object] = {}

    def fake_ctor(token: str, *, options: ClientOptions | None = None, **_kw: object) -> object:
        captured["token"] = token
        captured["options"] = options
        return object()

    monkeypatch.setattr(client_module, "AsyncGitHubClient", fake_ctor)
    get_client("tok", max_concurrency=7)
    assert captured["token"] == "tok"
    assert isinstance(captured["options"], ClientOptions)
    assert captured["options"].max_concurrency == 7


def test_parse_retry_after_and_ratelimit_reset_edge_cases() -> None:
    """Non-finite, zero/past, Unicode, and overflow header values are rejected or capped safely."""
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after("0", now=now) is None
    assert parse_retry_after("-5", now=now) is None
    assert parse_retry_after("inf", now=now) is None
    assert parse_retry_after("nan", now=now) is None
    assert parse_retry_after("Mon, 01 Jun 2026 11:59:00 GMT", now=now) is None
    assert parse_retry_after("999999999", now=now) == client_module.MAX_RATE_LIMIT_WAIT

    assert (
        parse_ratelimit_reset({"x-ratelimit-remaining": "0", "x-ratelimit-reset": "²"}, now=now)
        is None
    )
    assert (
        parse_ratelimit_reset(
            {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "999999999999999"}, now=now
        )
        is None
    )


async def test_paginate_rejects_cross_origin_and_cyclic_links(fake_gh: FakeGitHub) -> None:
    """Cross-origin Link URLs, scheme downgrades, and cyclic Link headers raise GitHubError."""
    fake_gh.on(
        "GET",
        "/repos/o/r/labels",
        [{"name": "a"}],
        headers={"Link": '<https://evil.example.com/steal>; rel="next"'},
        once=True,
    )
    with pytest.raises(GitHubError, match="cross-origin"):
        await fake_gh.client.paginate("/repos/o/r/labels")

    fake_gh.on(
        "GET",
        "/repos/o/r/labels",
        [{"name": "a"}],
        headers={"Link": '<http://api.github.com/repos/o/r/labels?page=2>; rel="next"'},
        once=True,
    )
    with pytest.raises(GitHubError, match="cross-origin"):
        await fake_gh.client.paginate("/repos/o/r/labels")

    loop_link = '<https://api.github.com/repos/o/r/labels?page=2>; rel="next"'
    fake_gh.on("GET", "/repos/o/r/labels", [{"name": "a"}], headers={"Link": loop_link})
    with pytest.raises(GitHubError, match="cyclic"):
        await fake_gh.client.paginate("/repos/o/r/labels")


async def test_request_raw_rejects_dot_segment_traversal(fake_gh: FakeGitHub) -> None:
    """Raw dot-segments in relative API paths are rejected before httpx can normalize them."""
    with pytest.raises(ValueError, match="dot-segment"):
        await fake_gh.client.request_raw("DELETE", "/repos/o/r/labels/..")
    assert client_module.encode_path_segment("..") == "%2E%2E"
    assert client_module.encode_path_segment(".") == "%2E"


async def test_client_follows_301_redirects_and_rejects_unfollowed_3xx() -> None:
    """301 redirects are followed automatically; a 304/3xx that remains non-2xx raises."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/old/name":
            return httpx.Response(
                301, headers={"Location": "https://api.github.com/repos/new/name"}
            )
        if request.url.path == "/repos/new/name":
            return httpx.Response(200, json=make_repo_payload("new/name"))
        return httpx.Response(304)

    async with AsyncGitHubClient(
        "tok",
        options=ClientOptions(base_backoff=0.0),
        transport=httpx.MockTransport(handler),
    ) as gh:
        repo = await gh.get_repo("old/name")
        assert repo.full_name == "new/name"
        with pytest.raises(GitHubError) as caught:
            await gh.request_json("GET", "/repos/o/unmodified")
        assert caught.value.status == 304


async def test_graphql_retries_http_200_rate_limited(fake_gh: FakeGitHub) -> None:
    """GraphQL HTTP-200 RATE_LIMITED errors are retried cleanly."""
    fake_gh.on(
        "POST",
        "/graphql",
        {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]},
        once=True,
    )
    fake_gh.on("POST", "/graphql", {"data": {"viewer": {"login": "octocat"}}})

    data = await fake_gh.client.graphql("query { viewer { login } }")
    assert data == {"viewer": {"login": "octocat"}}
    assert len(fake_gh.calls_to("POST", "/graphql")) == 2


async def test_rate_limit_gate_blocks_semaphore_backlog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Coroutines queued on the semaphore pause behind a newly triggered rate-limit cooldown."""
    sleeps: list[float] = []
    first_in_flight = asyncio.Event()
    release_first = asyncio.Event()
    second_started_after_sleep = False

    async def fake_sleep(seconds: float) -> None:
        nonlocal second_started_after_sleep
        sleeps.append(seconds)
        second_started_after_sleep = True

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/o/first":
            if not first_in_flight.is_set():
                first_in_flight.set()
                await release_first.wait()
                return httpx.Response(
                    429,
                    json={"message": "rate limited"},
                    headers={"Retry-After": "12"},
                )
            return httpx.Response(200, json=make_repo_payload("o/first"))
        # Second request must NOT arrive before the gate sleep runs.
        assert second_started_after_sleep
        return httpx.Response(200, json=make_repo_payload("o/second"))

    async with AsyncGitHubClient(
        "tok",
        options=ClientOptions(max_concurrency=1, base_backoff=1.0),
        transport=httpx.MockTransport(handler),
    ) as gh:
        t1 = asyncio.create_task(gh.get_repo("o/first"))
        await first_in_flight.wait()
        t2 = asyncio.create_task(gh.get_repo("o/second"))
        await asyncio.sleep(0)  # let t2 park on self._semaphore
        release_first.set()
        r1, r2 = await asyncio.gather(t1, t2)
    assert (r1.full_name, r2.full_name) == ("o/first", "o/second")
    assert any(s >= 11.5 for s in sleeps)


async def test_coalesce_evicts_failed_task_and_aclose_drains_inflight() -> None:
    """Failed cached fetches are evicted, and aclose() cancels pending cached tasks cleanly."""
    gate = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path == "/users/flaky":
            if calls == 1:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"login": "flaky"})
        await gate.wait()
        return httpx.Response(200, json={"login": "slow"})

    gh = AsyncGitHubClient(
        "tok",
        options=ClientOptions(base_backoff=0.0),
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(NotFoundError):
        await gh.get_user("flaky")
    # Failed fetch was evicted so a retry succeeds.
    assert (await gh.get_user("flaky"))["login"] == "flaky"

    slow = asyncio.create_task(gh.get_user("slow"))
    await asyncio.sleep(0)
    await gh.aclose()
    with pytest.raises(asyncio.CancelledError):
        await slow


async def test_create_repo_preserves_bad_credentials_error(fake_gh: FakeGitHub) -> None:
    """401 during personal repo creation propagates as BadCredentialsError, not ConfigError."""
    fake_gh.on("GET", "/users/alice", {"login": "alice", "type": "User"})
    fake_gh.on("GET", "/user", {"message": "Bad credentials"}, status=401)
    with pytest.raises(BadCredentialsError):
        await fake_gh.client.create_repo("alice/new", SharedConfig(settings=Settings(private=True)))


async def test_max_retries_caps_permanent_5xx() -> None:
    """A permanently failing 5xx stops after max_retries instead of looping forever."""
    fake = FakeGitHub(base_backoff=0.0)
    fake.client._max_retries = 3  # noqa: SLF001
    fake.on("GET", "/repos/o/r", {"message": "Server Error"}, status=502)

    with pytest.raises(GitHubError) as caught:
        await fake.client.get_repo("o/r")
    assert caught.value.status == 502
    assert len(fake.calls_to("GET", "/repos/o/r")) == 4
