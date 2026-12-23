# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for AsyncGitHubClient and GraphQLClient: auth, retries, caching, pagination, repos."""

import asyncio
import base64
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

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
    Repo,
    build_create_repo_payload,
    encode_path_segment,
    encrypt_secret,
    get_client,
    get_repo,
    is_rate_limit_response,
    parse_ratelimit_reset,
    parse_retry_after,
    repo_path,
    resolve_token,
    source_secret_timestamps,
)
from repo_management.config import ConfigError, Settings, SharedConfig
from repo_management.graphql import GraphQLClient

NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("arg", "env", "expected"),
    [("tok", None, "tok"), ("tok\n", None, "tok"), (None, "envtok", "envtok")],
)
def test_resolve_token_valid(
    monkeypatch: pytest.MonkeyPatch, arg: str | None, env: str | None, expected: str
) -> None:
    """Explicit tokens (with trailing newline) and GITHUB_TOKEN resolve cleanly."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    if env is not None:
        monkeypatch.setenv("GITHUB_TOKEN", env)
    assert resolve_token(arg) == expected


@pytest.mark.parametrize(
    ("arg", "env", "match", "hidden"),
    [
        (None, None, "no GitHub token", None),
        (" ", None, "no GitHub token", None),
        ("\n", None, "no GitHub token", None),
        (" \t\n", None, "no GitHub token", None),
        ("to k", None, "from --token", "to k"),
        ("tok\x00en", None, "from --token", "tok\x00en"),
        ("tok\nen", None, "from --token", "tok\nen"),
        ("tok—en", None, "from --token", "tok—en"),
        (None, "to k", "from GITHUB_TOKEN", "to k"),
    ],
)
def test_resolve_token_errors(
    monkeypatch: pytest.MonkeyPatch,
    arg: str | None,
    env: str | None,
    match: str,
    hidden: str | None,
) -> None:
    """Missing, blank, and unsendable tokens fail with source attribution and no secret leak."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    if env is not None:
        monkeypatch.setenv("GITHUB_TOKEN", env)
    with pytest.raises(ConfigError, match=match) as caught:
        resolve_token(arg)
    if hidden is not None:
        assert hidden not in str(caught.value)


async def test_get_client_builds_and_forwards_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """get_client builds an async context manager from token/env and forwards max_concurrency."""
    async with get_client("tok") as gh:
        assert isinstance(gh, AsyncGitHubClient)
    monkeypatch.setenv("GITHUB_TOKEN", "envtok")
    async with get_client() as gh:
        assert isinstance(gh, AsyncGitHubClient)

    captured: dict[str, object] = {}

    def _ctor(token: str, *, options: ClientOptions | None = None, **_kw: object) -> object:
        captured.update(token=token, options=options)
        return object()

    monkeypatch.setattr(client_module, "AsyncGitHubClient", _ctor)
    get_client("tok", max_concurrency=7)
    assert captured["token"] == "tok"
    assert isinstance(captured["options"], ClientOptions)
    assert captured["options"].max_concurrency == 7


@pytest.mark.parametrize(("seg", "out"), [(".", "%2E"), ("..", "%2E%2E"), ("a/b c", "a%2Fb%20c")])
def test_encode_path_segment(seg: str, out: str) -> None:
    """Dot-segments and reserved characters are percent-encoded safely."""
    assert encode_path_segment(seg) == out


@pytest.mark.parametrize("bad", ["nope", "a/b/c", "/repo", "owner/"])
def test_repo_path_rejects_invalid_names(bad: str) -> None:
    """repo_path rejects anything that isn't strictly 'owner/repo'."""
    with pytest.raises(ConfigError, match="invalid repository name"):
        repo_path(bad)


def test_repo_model_and_encrypt_secret() -> None:
    """Repo exposes normalized properties and encrypt_secret round-trips via NaCl SealedBox."""
    raw = make_repo_payload(
        "myorg/svc",
        is_org=True,
        topics=["python"],
        security_and_analysis={"secret_scanning": {"status": "enabled"}},
    )
    repo = Repo.from_api(raw)
    assert (repo.is_org, repo.url, repo.topics) == (True, "/repos/myorg/svc", ["python"])
    assert repo.security_and_analysis == {"secret_scanning": {"status": "enabled"}}

    priv, pub_payload = make_public_key()
    cipher = encrypt_secret(pub_payload["key"], "super-secret")
    assert public.SealedBox(priv).decrypt(base64.b64decode(cipher)) == b"super-secret"


@dataclass(frozen=True)
class _PayloadCase:
    settings: Settings | None
    expected: dict[str, Any] | str
    is_org: bool = False


@pytest.mark.parametrize(
    "case",
    [
        _PayloadCase(Settings(private=True), {"name": "r", "auto_init": False, "private": True}),
        _PayloadCase(
            Settings(visibility="public", description="hi", has_wiki=False),
            {
                "name": "r",
                "auto_init": False,
                "private": False,
                "description": "hi",
                "has_wiki": False,
            },
        ),
        _PayloadCase(
            Settings(visibility="internal"),
            {"name": "r", "auto_init": False, "visibility": "internal"},
            is_org=True,
        ),
        _PayloadCase(None, "explicitly specified"),
        _PayloadCase(Settings(description="no vis"), "explicitly specified", is_org=True),
        _PayloadCase(Settings(visibility="internal"), "internal"),
    ],
)
def test_build_create_repo_payload(case: _PayloadCase) -> None:
    """Create-repo payload maps explicit visibility/fields and rejects invalid combinations."""
    if isinstance(case.expected, str):
        with pytest.raises(ConfigError, match=case.expected):
            build_create_repo_payload("r", case.settings, is_org=case.is_org)
    else:
        assert build_create_repo_payload("r", case.settings, is_org=case.is_org) == case.expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("42", 42.0),
        ("Mon, 01 Jun 2026 12:00:30 GMT", 30.0),
        ("Mon, 01 Jun 2026 12:00:20", 20.0),
        ("999999999", client_module.MAX_RATE_LIMIT_WAIT),
        ("0", None),
        ("-5", None),
        ("inf", None),
        ("nan", None),
        ("Mon, 01 Jun 2026 11:59:00 GMT", None),
        ("not-a-date", None),
        ("", None),
    ],
)
def test_parse_retry_after(raw: str, expected: float | None) -> None:
    """Retry-After parses positive delta-seconds and future HTTP-dates, capping overflows."""
    assert parse_retry_after(raw, now=NOW) == expected


def _rl(rem: str, reset: str | None = None) -> dict[str, str]:
    headers = {"x-ratelimit-remaining": rem}
    if reset is not None:
        headers["x-ratelimit-reset"] = reset
    return headers


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (_rl("0", str(int((NOW + timedelta(seconds=10)).timestamp()))), 11.0),
        (_rl("0", str(int((NOW - timedelta(seconds=5)).timestamp()))), 1.0),
        (_rl("5", str(int((NOW + timedelta(seconds=10)).timestamp()))), None),
        (_rl("0", "²"), None),
        (_rl("0", "999999999999999"), None),
        (_rl("0"), None),
    ],
)
def test_parse_ratelimit_reset(headers: dict[str, str], expected: float | None) -> None:
    """X-RateLimit-Reset yields wait+1s only when remaining==0 and timestamp is valid."""
    assert parse_ratelimit_reset(headers, now=NOW) == expected


@pytest.mark.parametrize(
    ("status", "headers", "body", "expected"),
    [
        (429, {}, {}, True),
        (403, {"retry-after": "10"}, {}, True),
        (403, {"x-ratelimit-remaining": "0"}, {}, True),
        (403, {}, {"message": "You have exceeded a secondary rate limit."}, True),
        (403, {}, {"message": "Triggered an abuse detection mechanism"}, True),
        (403, {}, {"message": "Resource not accessible by integration"}, False),
        (403, {}, "plain text forbidden", False),
        (404, {}, {"message": "Not Found"}, False),
        (502, {}, {"message": "Bad Gateway"}, False),
    ],
)
def test_is_rate_limit_response(
    status: int, headers: dict[str, str], body: object, expected: object
) -> None:
    """Rate-limit classification distinguishes 429/limit-403 from permission 403 and others."""
    assert is_rate_limit_response(status, headers, body) is expected


@pytest.mark.parametrize(
    ("status", "headers", "body"),
    [
        (403, {"Retry-After": "0"}, {"message": "You have exceeded a secondary rate limit."}),
        (429, {"Retry-After": "0"}, {"message": "Too many requests"}),
        (502, {"Retry-After": "0"}, {"message": "Server Error"}),
    ],
)
async def test_retryable_conditions_wait_out_beyond_ten_attempts(
    status: int, headers: dict[str, str], body: dict[str, str]
) -> None:
    """Rate limits and transient 5xx retry across >10 attempts until they clear."""
    fake = FakeGitHub(base_backoff=0.0)
    for _ in range(12):
        fake.on("GET", "/repos/o/r", body, status=status, headers=headers, once=True)
    fake.on("GET", "/repos/o/r", make_repo_payload("o/r"))
    assert (await fake.client.get_repo("o/r")).full_name == "o/r"
    assert len(fake.calls_to("GET", "/repos/o/r")) == 13


async def test_non_retryable_403_and_max_retries_cap(fake_gh: FakeGitHub) -> None:
    """Permission 403 fails immediately; permanent 5xx/429 stop at max_retries."""
    fake_gh.on("GET", "/repos/o/denied", {"message": "Forbidden"}, status=403)
    with pytest.raises(GitHubError) as exc_403:
        await fake_gh.client.get_repo("o/denied")
    assert exc_403.value.status == 403
    assert len(fake_gh.calls_to("GET", "/repos/o/denied")) == 1

    for status, limit in ((502, 3), (429, 2)):
        async with AsyncGitHubClient(
            "tok",
            options=ClientOptions(base_backoff=0.0, max_retries=limit),
            transport=httpx.MockTransport(
                lambda _r, s=status: httpx.Response(s, json={"message": "x"})
            ),
        ) as gh:
            with pytest.raises(GitHubError) as caught:
                await gh.get_repo("o/r")
            assert caught.value.status == status


async def test_retry_delay_headers_and_exponential_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry waits honor Retry-After, then X-RateLimit-Reset, else jittered exponential backoff."""
    sleeps: list[float] = []

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", _sleep)

    fake1 = FakeGitHub(base_backoff=1.0)
    fake1.on(
        "GET",
        "/repos/o/r",
        {"message": "limit"},
        status=429,
        headers={"Retry-After": "17"},
        once=True,
    )
    fake1.on("GET", "/repos/o/r", make_repo_payload("o/r"))
    await fake1.client.get_repo("o/r")
    assert any(pytest.approx(17.0, abs=0.5) == s for s in sleeps)

    sleeps.clear()
    future = int((datetime.now(tz=UTC) + timedelta(seconds=25)).timestamp())
    fake2 = FakeGitHub(base_backoff=1.0)
    fake2.on(
        "GET",
        "/repos/o/r",
        {"message": "API rate limit exceeded"},
        status=403,
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(future)},
        once=True,
    )
    fake2.on("GET", "/repos/o/r", make_repo_payload("o/r"))
    await fake2.client.get_repo("o/r")
    assert any(24.0 <= s <= 28.0 for s in sleeps)

    sleeps.clear()
    fake3 = FakeGitHub(base_backoff=1.0)
    for _ in range(3):
        fake3.on("GET", "/repos/o/r", {"message": "Too many requests"}, status=429, once=True)
    fake3.on("GET", "/repos/o/r", make_repo_payload("o/r"))
    await fake3.client.get_repo("o/r")
    assert 0.5 <= sleeps[0] <= 1.0
    assert 1.0 <= sleeps[1] <= 2.0
    assert 2.0 <= sleeps[2] <= 4.0


async def test_rate_limit_gate_blocks_semaphore_backlog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Coroutines queued on the semaphore pause behind a newly triggered rate-limit cooldown."""
    sleeps: list[float] = []
    first_in_flight, release_first = asyncio.Event(), asyncio.Event()
    gate_ran = False

    async def _sleep(seconds: float) -> None:
        nonlocal gate_ran
        sleeps.append(seconds)
        gate_ran = True

    monkeypatch.setattr(asyncio, "sleep", _sleep)

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/o/first":
            if not first_in_flight.is_set():
                first_in_flight.set()
                await release_first.wait()
                return httpx.Response(429, json={"message": "limit"}, headers={"Retry-After": "12"})
            return httpx.Response(200, json=make_repo_payload("o/first"))
        assert gate_ran
        return httpx.Response(200, json=make_repo_payload("o/second"))

    async with AsyncGitHubClient(
        "tok",
        options=ClientOptions(max_concurrency=1, base_backoff=1.0),
        transport=httpx.MockTransport(_handler),
    ) as gh:
        t1 = asyncio.create_task(gh.get_repo("o/first"))
        await first_in_flight.wait()
        t2 = asyncio.create_task(gh.get_repo("o/second"))
        await asyncio.sleep(0)
        release_first.set()
        r1, r2 = await asyncio.gather(t1, t2)
    assert (r1.full_name, r2.full_name) == ("o/first", "o/second")
    assert any(s >= 11.5 for s in sleeps)


async def test_transport_error_retries_then_raises_at_max_retries() -> None:
    """Transient transport errors retry until recovery, or raise once max_retries is reached."""
    attempts = 0

    def _flaky(_req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            msg = "connection reset"
            raise httpx.ConnectError(msg)
        return httpx.Response(200, json=make_repo_payload("o/r"))

    async with AsyncGitHubClient(
        "tok", options=ClientOptions(base_backoff=0.0), transport=httpx.MockTransport(_flaky)
    ) as gh:
        assert (await gh.get_repo("o/r")).full_name == "o/r"
    assert attempts == 3

    def _down(_req: httpx.Request) -> httpx.Response:
        msg = "network down"
        raise httpx.ConnectError(msg)

    async with AsyncGitHubClient(
        "tok",
        options=ClientOptions(base_backoff=0.0, max_retries=1),
        transport=httpx.MockTransport(_down),
    ) as gh:
        with pytest.raises(httpx.ConnectError):
            await gh.get_repo("o/r")


async def test_redirects_error_shapes_and_path_traversal_guard() -> None:
    """301 redirects follow; 304/404/text/non-dict responses and dot-segment paths fail cleanly."""

    def _handler(request: httpx.Request) -> httpx.Response:
        match request.url.path:
            case "/repos/old/name":
                return httpx.Response(
                    301, headers={"Location": "https://api.github.com/repos/new/name"}
                )
            case "/repos/new/name":
                return httpx.Response(200, json=make_repo_payload("new/name"))
            case "/repos/o/unmodified":
                return httpx.Response(304)
            case "/repos/o/text-err":
                return httpx.Response(400, content=b"not-json")
            case "/repos/o/list":
                return httpx.Response(200, json=[1, 2, 3])
            case _:
                return httpx.Response(404, json={"message": "Not Found"})

    async with AsyncGitHubClient(
        "tok", options=ClientOptions(base_backoff=0.0), transport=httpx.MockTransport(_handler)
    ) as gh:
        assert (await gh.get_repo("old/name")).full_name == "new/name"
        with pytest.raises(NotFoundError):
            await gh.get_repo("o/missing")
        with pytest.raises(GitHubError) as exc_304:
            await gh.request_json("GET", "/repos/o/unmodified")
        assert exc_304.value.status == 304
        with pytest.raises(GitHubError, match="not-json"):
            await gh.request_json("GET", "/repos/o/text-err")
        with pytest.raises(TypeError, match="expected a JSON object"):
            await gh.request("GET", "/repos/o/list")
        with pytest.raises(ValueError, match="dot-segment"):
            await gh.request_raw("DELETE", "/repos/o/r/labels/..")


async def test_paginate_links_and_max_pages(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paginate requests per_page=100, follows rel=next, ignores rel=prev, and caps MAX_PAGES."""
    fake_gh.on(
        "GET",
        "/repos/o/r/labels",
        [{"name": "a"}],
        headers={"Link": '<https://api.github.com/repos/o/r/labels?page=2>; rel="next"'},
        once=True,
    )
    fake_gh.on(
        "GET",
        "/repos/o/r/labels",
        [{"name": "b"}],
        headers={"Link": '<https://api.github.com/repos/o/r/labels?page=1>; rel="prev"'},
        once=True,
    )
    assert [i["name"] for i in await fake_gh.client.paginate("/repos/o/r/labels")] == ["a", "b"]
    assert fake_gh.calls_to("GET", "/repos/o/r/labels")[0].params["per_page"] == "100"

    monkeypatch.setattr(client_module, "MAX_PAGES", 2)
    page = 0

    def _infinite(_req: httpx.Request) -> httpx.Response:
        nonlocal page
        page += 1
        return httpx.Response(
            200,
            json=[{"n": page}],
            headers={
                "Link": f'<https://api.github.com/repos/o/r/labels?page={page + 1}>; rel="next"'
            },
        )

    fake_gh.on("GET", "/repos/o/r/labels", handler=_infinite)
    with pytest.raises(GitHubError, match="exceeded 2 pages"):
        await fake_gh.client.paginate("/repos/o/r/labels")


@pytest.mark.parametrize(
    ("status", "headers", "exc_type", "match"),
    [
        (
            200,
            {"Link": '<https://evil.example.com/steal>; rel="next"'},
            GitHubError,
            "cross-origin",
        ),
        (
            200,
            {"Link": '<http://api.github.com/repos/o/r/labels?page=2>; rel="next"'},
            GitHubError,
            "cross-origin",
        ),
        (
            200,
            {"Link": '<https://api.github.com/repos/o/r/labels?page=2>; rel="next"'},
            GitHubError,
            "cyclic",
        ),
        (404, None, NotFoundError, "Not Found"),
        (500, None, GitHubError, "HTTP 500"),
    ],
)
async def test_paginate_guards_and_errors(
    fake_gh: FakeGitHub,
    status: int,
    headers: dict[str, str] | None,
    exc_type: type[Exception],
    match: str,
) -> None:
    """Cross-origin, downgraded, cyclic links, and HTTP errors fail loudly in paginate."""
    body = (
        [{"name": "a"}] if status == 200 else ({"message": "Not Found"} if status == 404 else None)
    )
    fake_gh.client._max_retries = 0  # noqa: SLF001
    fake_gh.on("GET", "/repos/o/r/labels", body, status=status, headers=headers)
    with pytest.raises(exc_type, match=match):
        await fake_gh.client.paginate("/repos/o/r/labels")


async def test_coalesced_caching_put_secret_and_aclose(fake_gh: FakeGitHub) -> None:
    """Fleet getters and secret keys coalesce concurrent calls; failures evict; aclose cancels."""
    fake_gh.on("GET", "/orgs/myorg/teams/core", {"id": 42, "slug": "core"})
    fake_gh.on("GET", "/apps/my-app", {"id": 7, "slug": "my-app"})
    fake_gh.on("GET", "/orgs/myorg/custom-repository-roles", {"custom_roles": []})
    priv, pub = make_public_key("k-99")
    fake_gh.on("GET", "/repos/o/r/actions/secrets/public-key", pub)
    fake_gh.on("PUT", "/repos/o/r/actions/secrets/FIRST", None, status=204)
    fake_gh.on("PUT", "/repos/o/r/actions/secrets/SECOND", None, status=204)

    teams = await asyncio.gather(*(fake_gh.client.get_team("myorg", "core") for _ in range(8)))
    assert all(t["id"] == 42 for t in teams)
    assert len(fake_gh.calls_to("GET", "/orgs/myorg/teams/core")) == 1
    assert (await fake_gh.client.get_app("my-app"))["id"] == 7
    assert await fake_gh.client.get_custom_roles("myorg") == {"custom_roles": []}

    await asyncio.gather(
        fake_gh.client.put_secret("/repos/o/r/actions/secrets", "FIRST", "alpha"),
        fake_gh.client.put_secret("/repos/o/r/actions/secrets", "SECOND", "beta"),
    )
    assert len(fake_gh.calls_to("GET", "/repos/o/r/actions/secrets/public-key")) == 1
    sent = fake_gh.calls_to("PUT", "/repos/o/r/actions/secrets/FIRST")[0].json_body
    assert sent["key_id"] == "k-99"
    assert public.SealedBox(priv).decrypt(base64.b64decode(sent["encrypted_value"])) == b"alpha"

    gate, calls = asyncio.Event(), 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path == "/users/flaky":
            if calls == 1:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"login": "flaky"})
        await gate.wait()
        return httpx.Response(200, json={"login": "slow"})

    gh = AsyncGitHubClient(
        "tok", options=ClientOptions(base_backoff=0.0), transport=httpx.MockTransport(_handler)
    )
    with pytest.raises(NotFoundError):
        await gh.get_user("flaky")
    assert (await gh.get_user("flaky"))["login"] == "flaky"
    slow = asyncio.create_task(gh.get_user("slow"))
    await asyncio.sleep(0)
    await gh.aclose()
    with pytest.raises(asyncio.CancelledError):
        await slow


async def test_graphql_client_query_and_rate_limit_retry(fake_gh: FakeGitHub) -> None:
    """GraphQLClient forwards variables, unwraps data, and retries HTTP-200 RATE_LIMITED."""
    fake_gh.on(
        "POST",
        "/graphql",
        {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]},
        once=True,
    )
    fake_gh.on("POST", "/graphql", {"data": {"viewer": {"login": "octocat"}}})

    result = await GraphQLClient(fake_gh.client).query("query($n:Int!){ viewer{ login } }", n=1)
    assert result == {"viewer": {"login": "octocat"}}
    calls = fake_gh.calls_to("POST", "/graphql")
    assert len(calls) == 2
    assert calls[0].json_body == {
        "query": "query($n:Int!){ viewer{ login } }",
        "variables": {"n": 1},
    }


@pytest.mark.parametrize(
    ("status", "body", "exc_type", "match"),
    [
        (200, {"errors": [{"message": "boom"}]}, GitHubError, "boom"),
        (200, "not-a-dict", GitHubError, "unexpected GraphQL response"),
        (200, {"data": None}, GitHubError, "unexpected GraphQL response"),
        (404, {"message": "Not Found"}, NotFoundError, "Not Found"),
        (403, {"message": "Forbidden"}, GitHubError, "Forbidden"),
    ],
)
async def test_graphql_errors(
    fake_gh: FakeGitHub, status: int, body: object, exc_type: type[Exception], match: str
) -> None:
    """GraphQL errors, malformed payloads, and HTTP failures raise the right exception."""
    fake_gh.on("POST", "/graphql", body, status=status)
    with pytest.raises(exc_type, match=match):
        await GraphQLClient(fake_gh.client).query("query { viewer { login } }")


async def test_get_repo_outcomes(fake_gh: FakeGitHub) -> None:
    """get_repo returns Repo on 200, wraps 404 in ConfigError, and lets 401 escape."""
    fake_gh.on("GET", "/repos/owner/ok", make_repo_payload("owner/ok", topics=["python"]))
    fake_gh.on("GET", "/repos/owner/auth", {"message": "Bad credentials"}, status=401)
    repo = await get_repo(fake_gh.client, "owner/ok")
    assert (repo.full_name, repo.topics) == ("owner/ok", ["python"])
    with pytest.raises(ConfigError, match="cannot access"):
        await get_repo(fake_gh.client, "owner/missing")
    with pytest.raises(BadCredentialsError):
        await get_repo(fake_gh.client, "owner/auth")


@dataclass(frozen=True)
class _CreateCase:
    full_name: str
    owner_type: str
    endpoint: str
    settings: Settings
    expected: dict[str, Any]


@pytest.mark.parametrize(
    "case",
    [
        _CreateCase(
            "myorg/new-repo",
            "Organization",
            "/orgs/myorg/repos",
            Settings(private=False, description="hello", has_wiki=False),
            {
                "name": "new-repo",
                "auto_init": False,
                "private": False,
                "description": "hello",
                "has_wiki": False,
            },
        ),
        _CreateCase(
            "alice/tool",
            "User",
            "/user/repos",
            Settings(private=True),
            {"name": "tool", "auto_init": False, "private": True},
        ),
    ],
)
async def test_create_repo_success(fake_gh: FakeGitHub, case: _CreateCase) -> None:
    """Org and personal missing repos hit their respective creation endpoints with full payloads."""
    owner = case.full_name.split("/", 1)[0]
    is_org = case.owner_type == "Organization"
    fake_gh.on("GET", f"/users/{owner}", {"login": owner, "type": case.owner_type})
    if not is_org:
        fake_gh.on("GET", "/user", {"login": owner})
    fake_gh.on(
        "POST", case.endpoint, make_repo_payload(case.full_name, is_org=is_org, size=0), status=201
    )
    repo = await fake_gh.client.create_repo(case.full_name, SharedConfig(settings=case.settings))
    assert repo.full_name == case.full_name
    assert fake_gh.calls_to("POST", case.endpoint)[0].json_body == case.expected


_USER_ALICE = ("GET", "/users/alice", {"login": "alice", "type": "User"}, 200)
_USER_ORG = ("GET", "/users/myorg", {"login": "myorg", "type": "Organization"}, 200)


@pytest.mark.parametrize(
    ("full_name", "routes", "exc_type", "match"),
    [
        ("ghost/r", [], ConfigError, "owner 'ghost' not found"),
        (
            "alice/tool",
            [_USER_ALICE, ("GET", "/user", {"message": "Forbidden"}, 403)],
            ConfigError,
            "user-authenticated token",
        ),
        (
            "alice/tool",
            [_USER_ALICE, ("GET", "/user", {"login": "bob"}, 200)],
            ConfigError,
            "does not match owner",
        ),
        (
            "alice/tool",
            [_USER_ALICE, ("GET", "/user", {"message": "Bad creds"}, 401)],
            BadCredentialsError,
            "Bad creds",
        ),
        (
            "myorg/r",
            [
                _USER_ORG,
                (
                    "POST",
                    "/orgs/myorg/repos",
                    {"errors": [{"message": "name already exists"}]},
                    422,
                ),
            ],
            ConfigError,
            "already exists",
        ),
        (
            "alice/tool",
            [
                _USER_ALICE,
                ("GET", "/user", {"login": "alice"}, 200),
                ("POST", "/user/repos", {"message": "Forbidden"}, 403),
            ],
            ConfigError,
            "requires a user PAT",
        ),
        (
            "myorg/r",
            [_USER_ORG, ("POST", "/orgs/myorg/repos", {"message": "Bad creds"}, 401)],
            BadCredentialsError,
            "Bad creds",
        ),
    ],
)
async def test_create_repo_errors(
    fake_gh: FakeGitHub,
    full_name: str,
    routes: list[tuple[str, str, object, int]],
    exc_type: type[Exception],
    match: str,
) -> None:
    """create_repo turns ownership/permission failures into ConfigError; 401 escapes."""
    for method, path, body, status in routes:
        fake_gh.on(method, path, body, status=status)
    with pytest.raises(exc_type, match=match):
        await fake_gh.client.create_repo(full_name, SharedConfig(settings=Settings(private=True)))


async def test_source_secret_timestamps(
    monkeypatch: pytest.MonkeyPatch, fake_gh: FakeGitHub
) -> None:
    """source_secret_timestamps caches reads, handles unset env/403 fallback, and lets 401 out."""
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    assert await source_secret_timestamps(fake_gh.client) == {}
    assert fake_gh.calls == []

    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/source")
    updated = datetime(2026, 6, 1, tzinfo=UTC)
    fake_gh.on(
        "GET",
        "/repos/owner/source/actions/secrets",
        {"secrets": [make_secret_item("TOKEN", updated), make_secret_item("UNDATED")]},
    )
    assert await source_secret_timestamps(fake_gh.client) == {"TOKEN": updated}
    assert fake_gh.calls_to("GET", "/repos/owner/source") == []
    assert len(await fake_gh.client.list_repo_secrets("owner/source")) == 2
    assert len(fake_gh.calls_to("GET", "/repos/owner/source/actions/secrets")) == 1

    fake_403 = FakeGitHub()
    fake_403.on("GET", "/repos/owner/source/actions/secrets", {"message": "Forbidden"}, status=403)
    with pytest.warns(UserWarning, match="force-secrets"):
        assert await source_secret_timestamps(fake_403.client) == {}

    fake_401 = FakeGitHub()
    fake_401.on("GET", "/repos/owner/source/actions/secrets", {"message": "Bad creds"}, status=401)
    with pytest.raises(BadCredentialsError):
        await source_secret_timestamps(fake_401.client)
