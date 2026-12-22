# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Shared pytest fixtures and HTTP transport fakes for the async test suite."""

from __future__ import annotations

import base64
import itertools
import json
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from nacl import public

from repo_management.client import AsyncGitHubClient, ClientOptions, Repo

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime


@pytest.fixture(autouse=True)
def _hermetic_source_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite independent of ambient CI env."""
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)


@dataclass
class RecordedCall:
    """One HTTP request captured by :class:`FakeGitHub`."""

    method: str
    path: str
    params: dict[str, str]
    json_body: Any


class FakeGitHub:
    """In-memory ``httpx.MockTransport`` backing a real :class:`AsyncGitHubClient`."""

    def __init__(self, *, base_backoff: float = 0.0, max_concurrency: int = 20) -> None:
        """Build an empty fake server and a real client wired to its mock transport."""
        self.calls: list[RecordedCall] = []
        self._routes: dict[tuple[str, str], deque[Callable[[httpx.Request], httpx.Response]]] = {}
        self._sticky: dict[tuple[str, str], Callable[[httpx.Request], httpx.Response]] = {}
        self._param_routes: list[
            tuple[str, str, dict[str, str], Callable[[httpx.Request], httpx.Response]]
        ] = []
        self.client = AsyncGitHubClient(
            "test-token",
            options=ClientOptions(base_backoff=base_backoff, max_concurrency=max_concurrency),
            transport=httpx.MockTransport(self._handle),
        )

    def on(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        handler: Callable[[httpx.Request], httpx.Response] | None = None,
        once: bool = False,
    ) -> FakeGitHub:
        """Register a route response (sticky by default, or queued once when ``once=True``)."""
        fn = handler or _make_responder(status, body, headers)
        key = (method.upper(), path)
        if params is not None:
            self._param_routes.append((method.upper(), path, params, fn))
        elif once:
            self._routes.setdefault(key, deque()).append(fn)
        else:
            self._sticky[key] = fn
        return self

    def calls_to(self, method: str, path: str) -> list[RecordedCall]:
        """Return every recorded request matching ``(method, path)``."""
        upper = method.upper()
        return [c for c in self.calls if c.method == upper and c.path == path]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        method = request.method.upper()
        path = request.url.path
        params = dict(request.url.params)
        raw_body = request.content
        parsed = json.loads(raw_body) if raw_body else None
        self.calls.append(RecordedCall(method, path, params, parsed))

        for r_method, r_path, r_params, fn in reversed(self._param_routes):
            if (
                r_method == method
                and r_path == path
                and all(params.get(k) == v for k, v in r_params.items())
            ):
                return fn(request)

        key = (method, path)
        queue = self._routes.get(key)
        if queue:
            return queue.popleft()(request)
        if key in self._sticky:
            return self._sticky[key](request)
        return httpx.Response(404, json={"message": f"Not Found: {method} {path}"})


def _make_responder(
    status: int, body: object, headers: dict[str, str] | None
) -> Callable[[httpx.Request], httpx.Response]:
    def _respond(_request: httpx.Request) -> httpx.Response:
        if body is None:
            return httpx.Response(status, headers=headers)
        if isinstance(body, (bytes, str)):
            return httpx.Response(status, content=body, headers=headers)
        return httpx.Response(status, json=body, headers=headers)

    return _respond


@pytest.fixture
def fake_gh() -> FakeGitHub:
    """Return a fresh :class:`FakeGitHub` instance."""
    return FakeGitHub()


def make_repo_payload(
    full_name: str = "org/repo",
    *,
    is_org: bool = True,
    archived: bool = False,
    fork: bool = False,
    size: int = 10,
    default_branch: str | None = "main",
    topics: list[str] | None = None,
    **extra: object,
) -> dict[str, Any]:
    """Build a realistic GitHub ``GET /repos/{owner}/{repo}`` JSON payload."""
    owner, name = full_name.split("/", 1)
    payload: dict[str, Any] = {
        "full_name": full_name,
        "name": name,
        "owner": {"login": owner, "type": "Organization" if is_org else "User"},
        "archived": archived,
        "fork": fork,
        "size": size,
        "default_branch": default_branch,
        "topics": topics if topics is not None else [],
    }
    payload.update(extra)
    return payload


def make_repo(
    full_name: str = "org/repo",
    *,
    is_org: bool = True,
    archived: bool = False,
    fork: bool = False,
    size: int = 10,
    default_branch: str | None = "main",
    topics: list[str] | None = None,
    **extra: object,
) -> Repo:
    """Build a :class:`Repo` from realistic GitHub JSON."""
    return Repo.from_api(
        make_repo_payload(
            full_name,
            is_org=is_org,
            archived=archived,
            fork=fork,
            size=size,
            default_branch=default_branch,
            topics=topics,
            **extra,
        )
    )


def make_public_key(key_id: str = "key-1") -> tuple[public.PrivateKey, dict[str, str]]:
    """Generate a real NaCl keypair and GitHub public-key API payload."""
    priv = public.PrivateKey.generate()
    pub_b64 = base64.b64encode(bytes(priv.public_key)).decode("ascii")
    return priv, {"key_id": key_id, "key": pub_b64}


def make_secret_item(name: str, updated_at: datetime | None = None) -> dict[str, Any]:
    """Build a GitHub Actions secret listing entry."""
    entry: dict[str, Any] = {"name": name}
    if updated_at is not None:
        entry["updated_at"] = updated_at.isoformat()
    return entry


_HOOK_IDS = itertools.count(1)


def make_hook_item(
    url: str,
    events: list[str],
    *,
    active: bool = True,
    content_type: str = "json",
    insecure_ssl: str = "0",
    hook_id: int | None = None,
) -> dict[str, Any]:
    """Build a GitHub webhook JSON entry."""
    return {
        "id": next(_HOOK_IDS) if hook_id is None else hook_id,
        "events": events,
        "active": active,
        "config": {"url": url, "content_type": content_type, "insecure_ssl": insecure_ssl},
    }


def make_environment_item(
    name: str,
    *,
    wait_timer: int | None = None,
    reviewers: list[dict[str, Any]] | None = None,
    prevent_self_review: bool | None = None,
    branch_policy: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Build a GitHub deployment environment JSON entry."""
    rules: list[dict[str, Any]] = []
    if wait_timer is not None:
        rules.append({"type": "wait_timer", "wait_timer": wait_timer})
    if reviewers is not None or prevent_self_review is not None:
        rules.append(
            {
                "type": "required_reviewers",
                "prevent_self_review": prevent_self_review or False,
                "reviewers": [
                    {"type": r["type"], "reviewer": {"id": r["id"]}} for r in (reviewers or [])
                ],
            }
        )
    return {
        "name": name,
        "protection_rules": rules,
        "deployment_branch_policy": branch_policy,
    }
