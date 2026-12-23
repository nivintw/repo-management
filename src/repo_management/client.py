# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Async GitHub REST & GraphQL client built on ``httpx.AsyncClient`` and ``pynacl``.

Provides a single pooled HTTP/2 client per run with:

- **Zero artificial sleeps** between reads or writes (bounded by a concurrency semaphore).
- **Rate-limit & transient retry policy:** honors ``Retry-After`` (seconds or HTTP-date) and
  ``X-RateLimit-Reset`` when GitHub provides a wait time; falls back to exponential backoff with
  equal jitter otherwise. A shared rate-limit gate pauses sibling coroutines until the window
  clears instead of piling more requests into the same limit.
- **Fleet-wide in-flight-coalesced caching** for shared lookups (users, apps, teams, custom
  repository roles, secret public keys, and source-repo secrets) so concurrent repo plans never
  fetch the same resource twice.
- **Repository lookup & creation** (``POST /orgs/{org}/repos`` for organizations,
  ``POST /user/repos`` for personal accounts).
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import email.utils
import math
import os
import random
import re
import time
import warnings
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import quote

import httpx
from nacl import encoding, public

from repo_management.config import ConfigError

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Hashable, Mapping
    from types import TracebackType

    from repo_management.config import Settings, SharedConfig

TOKEN_ENV = "GITHUB_TOKEN"  # noqa: S105 — env var name, not a secret
SOURCE_REPO_ENV = "GITHUB_REPOSITORY"
DEFAULT_BASE_URL = "https://api.github.com"
API_VERSION = "2022-11-28"
DEFAULT_CONCURRENCY = 20
DEFAULT_BASE_BACKOFF = 1.0
DEFAULT_MAX_BACKOFF = 120.0
DEFAULT_MAX_RETRIES = 20
MAX_RATE_LIMIT_WAIT = 3600.0
MAX_PAGES = 1000
DEFAULT_TIMEOUT = 30.0
PER_PAGE = 100

_LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_RATE_LIMIT_MARKERS = ("rate limit", "abuse detection")
_RNG = random.SystemRandom()

# Fields accepted directly by GitHub's POST /orgs/{org}/repos and POST /user/repos endpoints.
_CREATE_REPO_FIELDS = (
    "description",
    "homepage",
    "has_issues",
    "has_wiki",
    "has_projects",
    "has_discussions",
    "is_template",
    "allow_squash_merge",
    "allow_merge_commit",
    "allow_rebase_merge",
    "allow_auto_merge",
    "delete_branch_on_merge",
    "allow_update_branch",
    "squash_merge_commit_title",
    "squash_merge_commit_message",
    "merge_commit_title",
    "merge_commit_message",
)


class GitHubError(Exception):
    """Raised when the GitHub API rejects a request with a non-retryable error."""

    def __init__(
        self,
        status: int,
        data: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Build an error carrying HTTP status, parsed response payload, and headers."""
        self.status = status
        self.data = data
        self.headers = dict(headers) if headers is not None else {}
        super().__init__(api_message(self))


class BadCredentialsError(GitHubError):
    """Raised on HTTP 401 — a rejected token fails every repo alike and aborts the run."""


class NotFoundError(GitHubError):
    """Raised on HTTP 404."""


# Ends the whole run instead of one repo: a rejected token won't recover and fails every repo alike.
FLEET_FATAL = (BadCredentialsError,)


def encode_path_segment(value: str) -> str:
    """Percent-encode a single URL path segment, neutralizing ``.`` and ``..`` dot-segments.

    ``urllib.parse.quote("..", safe="")`` leaves ``..`` unchanged because ``.`` is RFC 3986
    unreserved, which ``httpx`` would normalize up a path segment (turning e.g.
    ``DELETE /repos/o/r/labels/..`` into ``DELETE /repos/o/r``). Encoding dot-segments prevents
    path traversal on both config-supplied and API-returned names.
    """
    if value == ".":
        return "%2E"
    if value == "..":
        return "%2E%2E"
    return quote(value, safe="")


def repo_path(full_name: str) -> str:
    """Build ``/repos/{owner}/{name}`` with each segment safely encoded."""
    owner, sep, name = full_name.partition("/")
    if not sep or "/" in name or not owner or not name:
        msg = f"invalid repository name {full_name!r}: expected 'owner/repo'"
        raise ConfigError(msg)
    return f"/repos/{encode_path_segment(owner)}/{encode_path_segment(name)}"


def api_message(exc: GitHubError) -> str:
    """Render a GitHub API rejection: the whole response body (a 422's detail is in ``errors``)."""
    return str(exc.data) if exc.data not in (None, "") else f"HTTP {exc.status}"


@dataclass(frozen=True)
class Repo:
    """Lightweight immutable view of a GitHub repository payload."""

    full_name: str
    owner: str
    name: str
    owner_type: str
    archived: bool
    fork: bool
    size: int
    default_branch: str | None
    raw: dict[str, Any]

    @property
    def is_org(self) -> bool:
        """Whether the repository belongs to a GitHub organization."""
        return self.owner_type == "Organization"

    @property
    def url(self) -> str:
        """API path prefix for this repository."""
        return f"/repos/{encode_path_segment(self.owner)}/{encode_path_segment(self.name)}"

    @property
    def topics(self) -> list[str]:
        """Topics already included in the ``GET /repos/{owner}/{repo}`` response."""
        raw_topics = self.raw.get("topics")
        return list(raw_topics) if isinstance(raw_topics, list) else []

    @property
    def security_and_analysis(self) -> dict[str, Any] | None:
        """The ``security_and_analysis`` sub-object from the repo payload, if present."""
        value = self.raw.get("security_and_analysis")
        return value if isinstance(value, dict) else None

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Repo:
        """Build a :class:`Repo` from a GitHub REST repository JSON object."""
        full_name = str(data["full_name"])
        owner_obj = data.get("owner") or {}
        owner = str(owner_obj.get("login") or full_name.split("/", 1)[0])
        name = str(data.get("name") or full_name.split("/", 1)[1])
        owner_type = str(owner_obj.get("type") or "User")
        return cls(
            full_name=full_name,
            owner=owner,
            name=name,
            owner_type=owner_type,
            archived=bool(data.get("archived", False)),
            fork=bool(data.get("fork", False)),
            size=int(data.get("size", 0)),
            default_branch=data.get("default_branch"),
            raw=data,
        )


def resolve_token(token: str | None = None) -> str:
    """Validate and return a header-safe GitHub token from ``token`` or ``GITHUB_TOKEN``.

    Raises:
        ConfigError: If no token is available, or the token isn't header-safe.
    """
    source = "--token" if token else TOKEN_ENV
    # A token read from a file often carries a trailing newline; it's never part of the credential.
    resolved = (token or os.environ.get(TOKEN_ENV) or "").strip()
    if not resolved:
        msg = f"no GitHub token: pass one explicitly or set {TOKEN_ENV}"
        raise ConfigError(msg)
    # Rejected here: httpx would otherwise raise a generic header error per repo.
    if (
        not resolved.isascii()
        or not resolved.isprintable()
        or any(char.isspace() for char in resolved)
    ):
        msg = (
            f"the GitHub token from {source} contains whitespace, non-ASCII or non-printable "
            "characters and can't be sent as an HTTP header; check how it was set"
        )
        raise ConfigError(msg)
    return resolved


def encrypt_secret(public_key_b64: str, plaintext: str) -> str:
    """Encrypt a secret value using GitHub's libsodium sealed-box scheme."""
    key = public.PublicKey(public_key_b64.encode("utf-8"), encoding.Base64Encoder)
    encrypted = public.SealedBox(key).encrypt(plaintext.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


def build_create_repo_payload(
    name: str, settings: Settings | None, *, is_org: bool
) -> dict[str, Any]:
    """Build the JSON payload for ``POST /orgs/{org}/repos`` or ``POST /user/repos``.

    Requires ``settings.visibility`` or ``settings.private`` to be explicitly declared — never
    guesses or defaults a new repository's visibility.
    """
    if settings is None or (settings.visibility is None and settings.private is None):
        msg = (
            f"cannot create repository {name!r}: settings.visibility (or settings.private) "
            "must be explicitly specified"
        )
        raise ConfigError(msg)

    payload: dict[str, Any] = {"name": name, "auto_init": False}
    if settings.visibility is not None:
        if is_org:
            payload["visibility"] = settings.visibility
        elif settings.visibility == "internal":
            msg = "visibility 'internal' is only valid for organization-owned repositories"
            raise ConfigError(msg)
        else:
            payload["private"] = settings.visibility == "private"
    else:
        payload["private"] = settings.private

    dumped = settings.model_dump(exclude_none=True)
    for field in _CREATE_REPO_FIELDS:
        if field in dumped:
            payload[field] = dumped[field]
    return payload


def parse_retry_after(value: str, *, now: dt.datetime | None = None) -> float | None:
    """Parse an HTTP ``Retry-After`` header (delta-seconds or HTTP-date) into positive seconds.

    Returns ``None`` when the header is unparsable, non-finite, or not in the future (so callers
    fall back to ``X-RateLimit-Reset`` or exponential backoff rather than spinning with 0 delay).
    """
    stripped = value.strip()
    if not stripped:
        return None
    try:
        seconds = float(stripped)
    except ValueError:
        seconds = None
    if seconds is not None:
        if not math.isfinite(seconds) or seconds <= 0:
            return None
        return min(MAX_RATE_LIMIT_WAIT, seconds)
    try:
        target = email.utils.parsedate_to_datetime(stripped)
    except TypeError, ValueError:
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=dt.UTC)
    current = now if now is not None else dt.datetime.now(tz=dt.UTC)
    delta = (target - current).total_seconds()
    if delta <= 0:
        return None
    return min(MAX_RATE_LIMIT_WAIT, delta)


def parse_ratelimit_reset(
    headers: Mapping[str, str], *, now: dt.datetime | None = None
) -> float | None:
    """Return seconds until ``X-RateLimit-Reset`` (+1s skew buffer) when quota is exhausted."""
    if headers.get("x-ratelimit-remaining") != "0":
        return None
    raw = (headers.get("x-ratelimit-reset") or "").strip()
    if not raw or not raw.isascii() or not raw.isdigit():
        return None
    try:
        reset = dt.datetime.fromtimestamp(int(raw), tz=dt.UTC)
    except OverflowError, OSError, ValueError:
        return None
    current = now if now is not None else dt.datetime.now(tz=dt.UTC)
    delta = (reset - current).total_seconds()
    wait = delta + 1.0 if delta > 0 else 1.0
    return min(MAX_RATE_LIMIT_WAIT, wait)


def is_rate_limit_response(status: int, headers: Mapping[str, str], body: object) -> bool:
    """Whether an HTTP response signals a GitHub primary or secondary rate limit."""
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return True
    if status != HTTPStatus.FORBIDDEN:
        return False
    if "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0":
        return True
    if isinstance(body, dict):
        message = str(body.get("message") or "").lower()
        return any(marker in message for marker in _RATE_LIMIT_MARKERS)
    return False


def response_data(response: httpx.Response) -> object:
    """Decode JSON response body when present, falling back to text or ``None``."""
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return response.text


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    default_port = 443 if url.scheme == "https" else 80 if url.scheme == "http" else None
    port = url.port if url.port is not None else default_port
    return (url.scheme.lower(), url.host.lower(), port)


def _next_link(headers: Mapping[str, str], *, base_url: httpx.URL) -> str | None:
    """Extract and same-origin-validate the ``rel="next"`` URL from an HTTP ``Link`` header."""
    link = headers.get("link")
    if not link:
        return None
    match = _LINK_NEXT_RE.search(link)
    if not match:
        return None
    raw = match.group(1)
    parsed = httpx.URL(raw)
    if parsed.is_absolute_url and _origin(parsed) != _origin(base_url):
        msg = f"refusing cross-origin pagination Link URL: {raw!r}"
        raise GitHubError(HTTPStatus.BAD_GATEWAY, msg, headers)
    return raw


def _validate_request_path(path: str) -> None:
    """Reject raw ``.`` or ``..`` path segments in relative API paths as defense in depth."""
    if not path.startswith("/"):
        return
    raw_path = path.split("?", 1)[0].split("#", 1)[0]
    if any(segment in {".", ".."} for segment in raw_path.split("/")):
        msg = f"refusing API path containing dot-segment traversal: {path!r}"
        raise ValueError(msg)


@dataclass(frozen=True)
class ClientOptions:
    """Tuning knobs for :class:`AsyncGitHubClient`."""

    base_url: str = DEFAULT_BASE_URL
    max_concurrency: int = DEFAULT_CONCURRENCY
    base_backoff: float = DEFAULT_BASE_BACKOFF
    max_backoff: float = DEFAULT_MAX_BACKOFF
    max_retries: int = DEFAULT_MAX_RETRIES
    timeout: float = DEFAULT_TIMEOUT
    http2: bool | None = None


class AsyncGitHubClient:
    """Async GitHub REST + GraphQL client with rate-limit backoff and fleet-wide caching."""

    def __init__(
        self,
        token: str,
        *,
        options: ClientOptions | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Build the client; use ``async with`` so the underlying ``httpx.AsyncClient`` closes."""
        opts = options or ClientOptions()
        self._base_url = opts.base_url.rstrip("/")
        self._parsed_base_url = httpx.URL(self._base_url)
        self._base_backoff = opts.base_backoff
        self._max_backoff = opts.max_backoff
        self._max_retries = max(0, opts.max_retries)
        self._semaphore = asyncio.Semaphore(max(1, opts.max_concurrency))
        # Shared monotonic deadline when any coroutine hits a rate limit so concurrent callers
        # wait out the window together instead of piling into the same rate-limit penalty.
        self._resume_at = 0.0
        self._gate_waiters = 0
        # In-flight-coalesced cache keyed by logical resource tuple.
        self._cache: dict[Hashable, asyncio.Task[Any]] = {}
        use_http2 = (transport is None) if opts.http2 is None else opts.http2
        self._http = httpx.AsyncClient(
            base_url=self._base_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": "repo-management",
            },
            timeout=opts.timeout,
            http2=use_http2,
            follow_redirects=True,
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        """Enter the async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the underlying ``httpx.AsyncClient``."""
        await self.aclose()

    async def aclose(self) -> None:
        """Cancel any in-flight cached tasks and close the underlying HTTP connection pool."""
        pending = [task for task in self._cache.values() if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._cache.clear()
        await self._http.aclose()

    def _backoff_delay(self, attempt: int) -> float:
        """Exponential backoff with equal jitter when GitHub provides no wait duration."""
        if self._base_backoff <= 0:
            return 0.0
        cap = min(self._max_backoff, self._base_backoff * (2 ** min(attempt, 30)))
        return _RNG.uniform(cap / 2, cap)

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        """Honor GitHub's ``Retry-After`` / ``X-RateLimit-Reset``; else jittered exponential."""
        retry_after = response.headers.get("retry-after")
        if retry_after is not None:
            parsed = parse_retry_after(retry_after)
            if parsed is not None:
                return parsed
        reset = parse_ratelimit_reset(response.headers)
        if reset is not None:
            return reset
        return self._backoff_delay(attempt)

    async def _wait_for_rate_limit_gate(self) -> float:
        """Pause if any coroutine recently triggered a rate-limit cooldown.

        Returns the monotonic deadline that was waited out so callers re-checking the gate after
        acquiring the concurrency semaphore can tell whether a *newer* cooldown started while
        they were queued.
        """
        seen = 0.0
        while True:
            deadline = self._resume_at
            if deadline <= seen:
                return seen
            remaining = deadline - time.monotonic()
            seen = deadline
            if remaining <= 0:
                return seen
            self._gate_waiters += 1
            try:
                # Spread concurrent waiters slightly so gate release doesn't fire a synchronized
                # burst back into GitHub's secondary rate limiter.
                jitter = (
                    _RNG.uniform(0.0, min(0.5, self._base_backoff))
                    if self._gate_waiters > 1 and self._base_backoff > 0
                    else 0.0
                )
                await asyncio.sleep(remaining + jitter)
            finally:
                self._gate_waiters -= 1

    def _push_rate_limit_gate(self, delay: float) -> None:
        if delay > 0:
            self._resume_at = max(self._resume_at, time.monotonic() + delay)

    def _should_retry_response(
        self, response: httpx.Response, attempt: int
    ) -> tuple[bool, bool, float]:
        """Return ``(retry, push_gate, delay)`` for an HTTP response, raising on 401."""
        status = response.status_code
        if status == HTTPStatus.UNAUTHORIZED:
            raise BadCredentialsError(status, response_data(response), response.headers)

        if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            if attempt >= self._max_retries:
                return False, False, 0.0
            return True, False, self._retry_delay(response, attempt)

        if status in (HTTPStatus.TOO_MANY_REQUESTS, HTTPStatus.FORBIDDEN):
            data = response_data(response)
            if is_rate_limit_response(status, response.headers, data):
                if attempt >= self._max_retries:
                    return False, False, 0.0
                return True, True, self._retry_delay(response, attempt)

        return False, False, 0.0

    async def request_raw(
        self,
        method: str,
        path: str,
        *,
        json: object = None,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Issue an HTTP request with bounded retry on rate limits, 5xx, and transport errors.

        Non-retryable 4xx responses are returned as-is so callers like ``request`` or status-code
        probes (e.g. 204 vs 404 on vulnerability-alerts) can inspect them.
        """
        _validate_request_path(path)
        attempt = 0
        while True:
            waited_deadline = await self._wait_for_rate_limit_gate()
            try:
                async with self._semaphore:
                    # Re-check inside the semaphore: a sibling may have tripped a newer rate-limit
                    # cooldown while we were queued behind the semaphore.
                    if self._resume_at > waited_deadline and self._resume_at > time.monotonic():
                        continue
                    response = await self._http.request(
                        method, path, json=json, params=params, headers=headers
                    )
            except httpx.TransportError:
                if attempt >= self._max_retries:
                    raise
                delay = self._backoff_delay(attempt)
                attempt += 1
                if delay > 0:
                    await asyncio.sleep(delay)
                continue

            retry, push_gate, delay = self._should_retry_response(response, attempt)
            if not retry:
                return response
            attempt += 1
            if push_gate:
                self._push_rate_limit_gate(delay)
            elif delay > 0:
                await asyncio.sleep(delay)

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        json: object = None,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> object:
        """Issue an HTTP request, raising :class:`GitHubError` on non-2xx, returning JSON."""
        response = await self.request_raw(method, path, json=json, params=params, headers=headers)
        data = response_data(response)
        if response.status_code == HTTPStatus.NOT_FOUND:
            raise NotFoundError(response.status_code, data, response.headers)
        if not response.is_success:
            raise GitHubError(response.status_code, data, response.headers)
        return data

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: object = None,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Issue an HTTP request expecting a JSON object (or empty 204 body → ``{}``)."""
        data = await self.request_json(method, path, json=json, params=params, headers=headers)
        if data is None:
            return {}
        if not isinstance(data, dict):
            msg = f"expected a JSON object from {method} {path}, got {type(data).__name__}"
            raise TypeError(msg)
        return data

    async def paginate(
        self,
        path: str,
        *,
        items_key: str | None = None,
        params: Mapping[str, str | int] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch every page of a GitHub list endpoint with ``per_page=100``."""
        parsed = httpx.URL(path)
        clean_path = str(parsed.copy_with(query=None))
        merged_params: dict[str, str | int] = {
            "per_page": PER_PAGE,
            **dict(parsed.params.items()),
            **(dict(params) if params else {}),
        }

        items: list[dict[str, Any]] = []
        next_url: str | None = clean_path
        first = True
        seen_urls: set[str] = set()
        pages = 0
        while next_url is not None:
            if pages >= MAX_PAGES:
                msg = f"pagination exceeded {MAX_PAGES} pages for {path!r}"
                raise GitHubError(HTTPStatus.BAD_GATEWAY, msg)
            response = await self.request_raw(
                "GET", next_url, params=merged_params if first else None
            )
            first = False
            pages += 1
            data = response_data(response)
            if response.status_code == HTTPStatus.NOT_FOUND:
                raise NotFoundError(response.status_code, data, response.headers)
            if not response.is_success:
                raise GitHubError(response.status_code, data, response.headers)
            if items_key is not None:
                page_items = data.get(items_key, []) if isinstance(data, dict) else []
            else:
                page_items = data if isinstance(data, list) else []
            items.extend(page_items)
            candidate = _next_link(response.headers, base_url=self._parsed_base_url)
            if candidate is not None and candidate in seen_urls:
                msg = f"cyclic pagination Link detected for {path!r}: {candidate!r}"
                raise GitHubError(HTTPStatus.BAD_GATEWAY, msg, response.headers)
            if candidate is not None:
                seen_urls.add(candidate)
            next_url = candidate
        return items

    async def graphql(
        self, document: str, variables: Mapping[str, object] | None = None
    ) -> dict[str, Any]:
        """Execute a GraphQL query/mutation and return its ``data`` payload."""
        payload: dict[str, Any] = {"query": document}
        if variables:
            payload["variables"] = dict(variables)
        attempt = 0
        while True:
            response = await self.request_raw("POST", "/graphql", json=payload)
            body = response_data(response)
            if response.status_code == HTTPStatus.NOT_FOUND:
                raise NotFoundError(response.status_code, body, response.headers)
            if not response.is_success:
                raise GitHubError(response.status_code, body, response.headers)
            if not isinstance(body, dict):
                msg = f"unexpected GraphQL response: {body!r}"
                raise GitHubError(response.status_code, msg, response.headers)
            errors = body.get("errors")
            if errors:
                if (
                    isinstance(errors, list)
                    and any(
                        isinstance(err, dict) and err.get("type") == "RATE_LIMITED"
                        for err in errors
                    )
                    and attempt < self._max_retries
                ):
                    delay = self._retry_delay(response, attempt)
                    self._push_rate_limit_gate(delay)
                    attempt += 1
                    continue
                raise GitHubError(response.status_code, body, response.headers)
            data = body.get("data")
            if not isinstance(data, dict):
                msg = f"unexpected GraphQL response: {body!r}"
                raise GitHubError(response.status_code, msg, response.headers)
            return data

    async def _coalesce[T](self, key: Hashable, fetch: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """Run ``fetch`` once per ``key`` across concurrent callers, sharing the in-flight task."""
        task = self._cache.get(key)
        if task is None:
            task = asyncio.create_task(fetch())
            self._cache[key] = task

            def _cleanup(done: asyncio.Task[Any]) -> None:
                if done.cancelled():
                    if self._cache.get(key) is done:
                        self._cache.pop(key, None)
                    return
                if done.exception() is not None and self._cache.get(key) is done:
                    self._cache.pop(key, None)

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def cached_get(self, path: str) -> dict[str, Any]:
        """GET a fleet-shared resource once across all concurrent repos."""
        return await self._coalesce(("get", path), lambda: self.request("GET", path))

    async def get_user(self, login: str) -> dict[str, Any]:
        """Fetch ``GET /users/{login}``, cached fleet-wide."""
        return await self.cached_get(f"/users/{encode_path_segment(login)}")

    async def get_authenticated_user(self) -> dict[str, Any]:
        """Fetch ``GET /user``, cached fleet-wide."""
        return await self.cached_get("/user")

    async def get_app(self, slug: str) -> dict[str, Any]:
        """Fetch ``GET /apps/{slug}``, cached fleet-wide."""
        return await self.cached_get(f"/apps/{encode_path_segment(slug)}")

    async def get_team(self, org: str, slug: str) -> dict[str, Any]:
        """Fetch ``GET /orgs/{org}/teams/{slug}``, cached fleet-wide."""
        return await self.cached_get(
            f"/orgs/{encode_path_segment(org)}/teams/{encode_path_segment(slug)}"
        )

    async def get_custom_roles(self, org: str) -> dict[str, Any]:
        """Fetch ``GET /orgs/{org}/custom-repository-roles``, cached fleet-wide."""
        return await self.cached_get(f"/orgs/{encode_path_segment(org)}/custom-repository-roles")

    async def get_public_key(self, secrets_base_path: str) -> dict[str, Any]:
        """Fetch ``GET {secrets_base_path}/public-key``, cached per repo/environment."""
        return await self.cached_get(f"{secrets_base_path}/public-key")

    async def list_repo_secrets(self, full_name: str) -> list[dict[str, Any]]:
        """List a repository's Actions secrets, cached so the source repo isn't fetched twice."""
        path = f"{repo_path(full_name)}/actions/secrets"
        key = ("repo_secrets", full_name.casefold())
        return await self._coalesce(
            key,
            lambda: self.paginate(path, items_key="secrets"),
        )

    async def put_secret(self, secrets_base_path: str, name: str, plaintext: str) -> None:
        """Encrypt ``plaintext`` with the cached public key and PUT the secret."""
        pub = await self.get_public_key(secrets_base_path)
        encrypted = encrypt_secret(pub["key"], plaintext)
        quoted = encode_path_segment(name)
        await self.request(
            "PUT",
            f"{secrets_base_path}/{quoted}",
            json={"encrypted_value": encrypted, "key_id": pub["key_id"]},
        )

    async def get_repo(self, full_name: str) -> Repo:
        """Fetch a repository by ``owner/name``, raising :class:`NotFoundError` on 404."""
        data = await self.request("GET", repo_path(full_name))
        return Repo.from_api(data)

    async def _create_repo_endpoint(self, full_name: str, owner: str, *, is_org: bool) -> str:
        if is_org:
            return f"/orgs/{encode_path_segment(owner)}/repos"
        try:
            viewer = await self.get_authenticated_user()
        except FLEET_FATAL:
            raise
        except GitHubError as exc:
            msg = (
                f"cannot create personal repository {full_name!r}: GitHub requires a "
                "user-authenticated token (PAT) for POST /user/repos — a GitHub App "
                f"installation token cannot create personal repositories ({api_message(exc)})"
            )
            raise ConfigError(msg) from exc
        viewer_login = str(viewer.get("login") or "")
        if viewer_login.casefold() != owner.casefold():
            msg = (
                f"cannot create personal repository {full_name!r}: authenticated user "
                f"{viewer_login!r} does not match owner {owner!r}"
            )
            raise ConfigError(msg)
        return "/user/repos"

    async def create_repo(self, full_name: str, desired: SharedConfig) -> Repo:
        """Create a missing repository under its organization or authenticated user account."""
        owner, name = full_name.split("/", 1)
        try:
            account = await self.get_user(owner)
        except FLEET_FATAL:
            raise
        except NotFoundError as exc:
            msg = f"cannot create repository {full_name!r}: owner {owner!r} not found"
            raise ConfigError(msg) from exc

        is_org = account.get("type") == "Organization"
        payload = build_create_repo_payload(name, desired.settings, is_org=is_org)
        endpoint = await self._create_repo_endpoint(full_name, owner, is_org=is_org)

        try:
            data = await self.request("POST", endpoint, json=payload)
        except FLEET_FATAL:
            raise
        except GitHubError as exc:
            detail = api_message(exc)
            if exc.status == HTTPStatus.UNPROCESSABLE_ENTITY and "already exists" in detail.lower():
                msg = (
                    f"cannot create repository {full_name!r}: repository already exists "
                    "(it may be a private repository this token lacks access to)"
                )
                raise ConfigError(msg) from exc
            if exc.status == HTTPStatus.FORBIDDEN and not is_org:
                msg = (
                    f"cannot create personal repository {full_name!r}: {detail} "
                    "(creating personal repositories requires a user PAT with repo creation access)"
                )
                raise ConfigError(msg) from exc
            raise
        return Repo.from_api(data)


def get_client(
    token: str | None = None,
    *,
    max_concurrency: int = DEFAULT_CONCURRENCY,
) -> AsyncGitHubClient:
    """Build an authenticated :class:`AsyncGitHubClient` from ``token`` or ``GITHUB_TOKEN``."""
    return AsyncGitHubClient(
        resolve_token(token), options=ClientOptions(max_concurrency=max_concurrency)
    )


async def get_repo(client: AsyncGitHubClient, full_name: str) -> Repo:
    """Fetch a repository by ``owner/name``, wrapping non-fatal API errors in ``ConfigError``."""
    try:
        return await client.get_repo(full_name)
    except FLEET_FATAL:
        raise
    except GitHubError as exc:
        msg = f"cannot access repository {full_name!r}: {api_message(exc)}"
        raise ConfigError(msg) from exc


async def source_secret_timestamps(client: AsyncGitHubClient) -> dict[str, dt.datetime]:
    """Map each source Actions secret name to when it was last updated.

    Reads directly from ``GET /repos/{GITHUB_REPOSITORY}/actions/secrets`` via
    :meth:`AsyncGitHubClient.list_repo_secrets` (no separate ``GET /repos/{source}`` round-trip,
    and cached so ``SecretsManager`` reuses the same list when the source repo is in the fleet).

    Returns an empty map when ``GITHUB_REPOSITORY`` is unset (e.g. a local run) or the source
    secrets can't be read (the token lacks the permission). Callers then fall back to the
    write-only skip-if-exists policy rather than failing.
    """
    source = os.environ.get(SOURCE_REPO_ENV)
    if not source:
        return {}
    try:
        secrets = await client.list_repo_secrets(source)
    except FLEET_FATAL:
        raise  # its own error, not a misleading "rerun with --force-secrets" hint
    except GitHubError as exc:
        warnings.warn(
            f"cannot read source secret timestamps from {source!r} ({api_message(exc)}); "
            "existing secrets will NOT be re-pushed this run — rerun with --force-secrets to "
            "force a rotation to propagate",
            stacklevel=2,
        )
        return {}
    timestamps: dict[str, dt.datetime] = {}
    for secret in secrets:
        raw_updated = secret.get("updated_at")
        if raw_updated:
            timestamps[str(secret["name"])] = dt.datetime.fromisoformat(raw_updated)
    return timestamps
