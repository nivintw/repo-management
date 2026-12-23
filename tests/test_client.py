# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for AsyncGitHubClient: rate limits, retries, pagination, caching, and repo creation."""

import asyncio
import datetime as dt

import httpx
import pytest
from conftest import FakeGitHub

from repo_management.client import (
    AsyncGitHubClient,
    BadCredentialsError,
    ClientOptions,
    GitHubError,
    NotFoundError,
    build_create_repo_payload,
    encode_path_segment,
    get_repo,
    is_rate_limit_response,
    parse_ratelimit_reset,
    parse_retry_after,
    repo_path,
    resolve_token,
    source_secret_timestamps,
)
from repo_management.config import ConfigError, Settings, SharedConfig


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  ghp_valid123\n", "ghp_valid123"),
        ("", None),
        ("bad token", None),
        ("ghp_nonascii_\u00e9", None),
        ("ghp_ctrl\x00", None),
    ],
)
def test_resolve_token(monkeypatch: pytest.MonkeyPatch, raw: str, expected: str | None) -> None:
    """resolve_token trims whitespace and rejects empty or non-header-safe tokens."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    if expected is None:
        with pytest.raises(ConfigError):
            resolve_token(raw)
    else:
        assert resolve_token(raw) == expected


@pytest.mark.parametrize(
    ("segment", "encoded"),
    [(".", "%2E"), ("..", "%2E%2E"), ("a/b c", "a%2Fb%20c")],
)
def test_path_encoding_and_traversal_defense(segment: str, encoded: str) -> None:
    """Dot-segments and reserved chars are encoded; raw traversal paths are rejected."""
    assert encode_path_segment(segment) == encoded
    assert repo_path("org/repo") == "/repos/org/repo"
    with pytest.raises(ConfigError):
        repo_path("not-a-slug")


@pytest.mark.parametrize(
    ("settings", "is_org", "expected"),
    [
        (
            Settings(visibility="internal", description="hi"),
            True,
            {"name": "r", "auto_init": False, "visibility": "internal", "description": "hi"},
        ),
        (Settings(visibility="private"), False, {"name": "r", "auto_init": False, "private": True}),
        (Settings(private=False), True, {"name": "r", "auto_init": False, "private": False}),
        (None, True, ConfigError),
        (Settings(description="no vis"), True, ConfigError),
        (Settings(visibility="internal"), False, ConfigError),
    ],
)
def test_build_create_repo_payload(
    settings: Settings | None, *, is_org: bool, expected: dict[str, object] | type[Exception]
) -> None:
    """Missing visibility is always rejected; org/user visibility fields map cleanly."""
    if isinstance(expected, type):
        with pytest.raises(expected):
            build_create_repo_payload("r", settings, is_org=is_org)
    else:
        assert build_create_repo_payload("r", settings, is_org=is_org) == expected


def test_rate_limit_header_parsing() -> None:
    """Retry-After, X-RateLimit-Reset, and rate-limit detection handle valid and bogus headers."""
    now = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.UTC)
    assert parse_retry_after("42", now=now) == 42.0
    assert parse_retry_after("999999", now=now) == 3600.0
    assert parse_retry_after("Thu, 01 Jan 2026 00:01:00 GMT", now=now) == 60.0
    for bad in ("", "0", "-5", "nan", "inf", "not-a-date", "Wed, 31 Dec 2025 23:00:00 GMT"):
        assert parse_retry_after(bad, now=now) is None

    reset_ts = str(int((now + dt.timedelta(seconds=30)).timestamp()))
    assert (
        parse_ratelimit_reset(
            {"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset_ts}, now=now
        )
        == 31.0
    )
    assert (
        parse_ratelimit_reset(
            {"x-ratelimit-remaining": "5", "x-ratelimit-reset": reset_ts}, now=now
        )
        is None
    )
    assert (
        parse_ratelimit_reset({"x-ratelimit-remaining": "0", "x-ratelimit-reset": "abc"}, now=now)
        is None
    )

    assert is_rate_limit_response(429, {}, None) is True
    assert is_rate_limit_response(403, {"retry-after": "5"}, None) is True
    assert (
        is_rate_limit_response(403, {}, {"message": "You have exceeded a secondary rate limit"})
        is True
    )
    assert (
        is_rate_limit_response(403, {}, {"message": "Resource not accessible by integration"})
        is False
    )
    assert is_rate_limit_response(404, {}, None) is False


async def test_retry_policy_rate_limit_gate_5xx_transport_and_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Honor Retry-After, reset, and jittered backoff; retry 5xx/transport; abort on 401."""
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    fake = FakeGitHub(base_backoff=1.0)
    # 429 Retry-After -> 403 secondary rate limit (no header, jittered backoff) -> 502 -> 200
    fake.on(
        "GET",
        "/repos/org/r",
        {"message": "slow down"},
        status=429,
        headers={"Retry-After": "12"},
        once=True,
    )
    fake.on("GET", "/repos/org/r", {"message": "secondary rate limit"}, status=403, once=True)
    fake.on("GET", "/repos/org/r", {"message": "bad gateway"}, status=502, once=True)
    fake.on("GET", "/repos/org/r", {"ok": True})

    assert await fake.client.request("GET", "/repos/org/r") == {"ok": True}
    assert sleeps[0] == pytest.approx(12.0, abs=0.5)
    assert len(sleeps) >= 3

    # Transport error is retried up to max_retries then re-raised
    attempts = 0

    def _flaky(_req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            msg = "transient"
            raise httpx.ConnectError(msg)
        return httpx.Response(200, json={"recovered": True})

    fake.on("GET", "/flaky", handler=_flaky)
    assert await fake.client.request("GET", "/flaky") == {"recovered": True}

    # 401 raises BadCredentialsError immediately; non-rate-limit 403 raises GitHubError
    fake.on("GET", "/unauth", {"message": "Bad credentials"}, status=401)
    with pytest.raises(BadCredentialsError):
        await fake.client.request("GET", "/unauth")
    fake.on("GET", "/denied", {"message": "Forbidden"}, status=403)
    with pytest.raises(GitHubError) as exc_info:
        await fake.client.request("GET", "/denied")
    assert exc_info.value.status == 403

    # Defense-in-depth rejects raw traversal paths before hitting httpx
    with pytest.raises(ValueError, match="dot-segment"):
        await fake.client.request("GET", "/repos/org/repo/labels/..")


async def test_pagination_multi_page_and_security_guards(fake_gh: FakeGitHub) -> None:
    """Follow same-origin Link headers and reject cross-origin or cyclic pagination links."""
    fake_gh.on(
        "GET",
        "/repos/org/r/labels",
        [{"name": "a"}],
        headers={"Link": '<https://api.github.com/repos/org/r/labels?page=2>; rel="next"'},
        once=True,
    )
    fake_gh.on("GET", "/repos/org/r/labels", [{"name": "b"}], params={"page": "2"})
    assert await fake_gh.client.paginate("/repos/org/r/labels") == [{"name": "a"}, {"name": "b"}]

    # Cross-origin Link rejected (prevents Bearer token exfiltration)
    fake_gh.on(
        "GET",
        "/cross",
        [{"id": 1}],
        headers={"Link": '<https://evil.example/leak>; rel="next"'},
    )
    with pytest.raises(GitHubError, match="cross-origin"):
        await fake_gh.client.paginate("/cross")

    # Cyclic Link rejected
    fake_gh.on(
        "GET",
        "/cycle",
        [{"id": 1}],
        headers={"Link": '<https://api.github.com/cycle?page=2>; rel="next"'},
    )
    with pytest.raises(GitHubError, match="cyclic"):
        await fake_gh.client.paginate("/cycle")


async def test_coalesced_cache_error_eviction_and_aclose(fake_gh: FakeGitHub) -> None:
    """Share one in-flight cached_get, evict failures so retries work, and clean up in aclose."""
    fake_gh.on("GET", "/users/bob", {"id": 1, "login": "bob"})
    r1, r2 = await asyncio.gather(fake_gh.client.get_user("bob"), fake_gh.client.get_user("bob"))
    assert r1 == r2
    assert len(fake_gh.calls_to("GET", "/users/bob")) == 1

    # Failed lookup is evicted from cache so a subsequent call succeeds
    fake_gh.on("GET", "/apps/flaky-app", {"message": "not found"}, status=404, once=True)
    fake_gh.on("GET", "/apps/flaky-app", {"id": 9, "slug": "flaky-app"})
    with pytest.raises(NotFoundError):
        await fake_gh.client.get_app("flaky-app")
    assert (await fake_gh.client.get_app("flaky-app"))["id"] == 9
    await fake_gh.client.aclose()


async def test_graphql_rate_limit_retry_and_errors(fake_gh: FakeGitHub) -> None:
    """GraphQL retries HTTP-200 RATE_LIMITED errors and raises GitHubError on other errors."""
    fake_gh.on(
        "POST", "/graphql", {"errors": [{"type": "RATE_LIMITED", "message": "slow"}]}, once=True
    )
    fake_gh.on("POST", "/graphql", {"data": {"viewer": {"login": "alice"}}})
    assert await fake_gh.client.graphql("query { viewer { login } }") == {
        "viewer": {"login": "alice"}
    }

    fake_gh.on("POST", "/graphql", {"errors": [{"message": "boom"}]})
    with pytest.raises(GitHubError, match="boom"):
        await fake_gh.client.graphql("query { viewer { login } }")


async def test_create_repo_personal_and_error_paths(fake_gh: FakeGitHub) -> None:
    """Handle personal accounts, mismatched owners, App-token 403, and 422 collisions."""
    desired = SharedConfig(settings=Settings(visibility="private"))
    repo = await fake_gh.client.create_repo("alice/personal", desired)
    assert repo.full_name == "alice/personal"
    assert not repo.is_org

    # 422 collision (e.g. private repo hidden from token)
    with pytest.raises(ConfigError, match="already exists"):
        await fake_gh.client.create_repo("alice/personal", desired)

    # Personal repo owned by someone else
    fake_gh.users["bob"] = {"login": "bob", "id": 202, "type": "User"}
    with pytest.raises(ConfigError, match="does not match owner"):
        await fake_gh.client.create_repo("bob/other", desired)

    # GitHub App token cannot call GET /user (fresh client so cached /user isn't reused)
    fake_gh.on("GET", "/user", {"message": "Resource not accessible by integration"}, status=403)
    async with fake_gh.new_client() as app_client:
        with pytest.raises(ConfigError, match="PAT"):
            await app_client.create_repo("alice/second", desired)

    # Missing owner 404 & get_repo helper error wrapping
    with pytest.raises(ConfigError, match="not found"):
        await fake_gh.client.create_repo("ghost/repo", desired)
    with pytest.raises(ConfigError, match="cannot access repository"):
        await get_repo(fake_gh.client, "org/missing")


async def test_source_secret_timestamps_degrades_on_403(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unreadable source secrets warn and return empty map rather than aborting."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/vault")
    fake_gh.on("GET", "/repos/org/vault/actions/secrets", {"message": "forbidden"}, status=403)
    with pytest.warns(UserWarning, match="--force-secrets"):
        assert await source_secret_timestamps(fake_gh.client) == {}

    # Bounded max_retries stops retrying instead of looping forever
    bounded = AsyncGitHubClient(
        "tok",
        options=ClientOptions(base_backoff=0.0, max_retries=1),
        transport=httpx.MockTransport(lambda _r: httpx.Response(503, json={"message": "down"})),
    )
    async with bounded:
        with pytest.raises(GitHubError) as exc_info:
            await bounded.request("GET", "/down")
        assert exc_info.value.status == 503
