# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Shared stateful in-memory GitHub REST + GraphQL transport and test fixtures."""

import base64
import datetime as dt
import itertools
import json
import re
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

import httpx
import pytest
from nacl import public

from repo_management.client import AsyncGitHubClient, ClientOptions, Repo

if TYPE_CHECKING:
    from collections.abc import Callable

type JsonDict = dict[str, Any]


@pytest.fixture(autouse=True)
def _hermetic_source_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests independent of ambient CI env."""
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)


@dataclass
class RecordedCall:
    """One HTTP request captured by :class:`FakeGitHub`."""

    method: str
    path: str
    params: dict[str, str]
    json_body: object


@dataclass
class RepoState:
    """Mutable in-memory state for one simulated GitHub repository."""

    payload: JsonDict
    branches: list[str] = field(default_factory=lambda: ["main"])
    labels: dict[str, JsonDict] = field(default_factory=dict)
    autolinks: dict[int, JsonDict] = field(default_factory=dict)
    deploy_keys: dict[int, JsonDict] = field(default_factory=dict)
    teams: dict[str, JsonDict] = field(default_factory=dict)
    collaborators: dict[str, JsonDict] = field(default_factory=dict)
    webhooks: dict[int, JsonDict] = field(default_factory=dict)
    rulesets: dict[int, JsonDict] = field(default_factory=dict)
    environments: dict[str, JsonDict] = field(default_factory=dict)
    env_patterns: dict[str, dict[int, JsonDict]] = field(default_factory=dict)
    env_secrets: dict[str, dict[str, JsonDict]] = field(default_factory=dict)
    env_variables: dict[str, dict[str, JsonDict]] = field(default_factory=dict)
    secrets: dict[str, JsonDict] = field(default_factory=dict)
    variables: dict[str, JsonDict] = field(default_factory=dict)
    codeowners: dict[str, str] | None = None
    pages: JsonDict | None = None
    vulnerability_alerts: bool = False
    automated_security_fixes: bool = False
    private_vulnerability_reporting: bool | None = False
    actions: dict[str, JsonDict] = field(
        default_factory=lambda: {
            "": {"enabled": True, "allowed_actions": "all", "sha_pinning_required": False},
            "/selected-actions": {
                "github_owned_allowed": True,
                "verified_allowed": False,
                "patterns_allowed": [],
            },
            "/workflow": {
                "default_workflow_permissions": "read",
                "can_approve_pull_request_reviews": False,
            },
            "/access": {"access_level": "none"},
            "/artifact-and-log-retention": {"days": 90},
            "/fork-pr-contributor-approval": {"approval_policy": "first_time_contributors"},
            "/fork-pr-workflows-private-repos": {
                "run_workflows_from_fork_pull_requests": False,
                "send_write_tokens_to_workflows": False,
                "send_secrets_and_variables": False,
            },
        }
    )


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
) -> JsonDict:
    """Build a realistic GitHub ``GET /repos/{owner}/{repo}`` JSON payload."""
    owner, name = full_name.split("/", 1)
    payload: JsonDict = {
        "full_name": full_name,
        "name": name,
        "owner": {"login": owner, "type": "Organization" if is_org else "User"},
        "archived": archived,
        "fork": fork,
        "size": size,
        "default_branch": default_branch,
        "topics": topics if topics is not None else [],
        "private": extra.get("visibility") == "private"
        if "visibility" in extra
        else bool(extra.get("private", False)),
        "visibility": extra.get(
            "visibility", "private" if extra.get("private", False) else "public"
        ),
        "security_and_analysis": {},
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


class FakeProjectsBoard:
    """Stateful in-memory Projects v2 GraphQL handler for end-to-end roadmap tests."""

    def __init__(self, *, title: str = "Roadmap", number: int = 7) -> None:
        """Start uncreated with two sample roadmap items (one in-flight, one stale-closed)."""
        self.created = False
        self.number = number
        self.title = title
        self.fields: list[JsonDict] = []
        self.status_updates: list[JsonDict] = []
        self.archived_items: list[str] = []
        self.items: list[JsonDict] = [
            {
                "id": "PVTI_1",
                "isArchived": False,
                "fieldValues": {
                    "nodes": [
                        {"field": {"name": "Status"}, "name": "In Progress"},
                        {"field": {"name": "Phase"}, "name": "Now"},
                        {"field": {"name": "Target"}, "date": "2026-12-30"},
                    ]
                },
                "content": {
                    "number": 10,
                    "title": "Ship async",
                    "state": "OPEN",
                    "closedAt": None,
                    "repository": {"name": "r"},
                    "labels": {"nodes": [{"name": "status:in-progress"}]},
                },
            },
            {
                "id": "PVTI_2",
                "isArchived": False,
                "fieldValues": {"nodes": [{"field": {"name": "Status"}, "name": "Todo"}]},
                "content": {
                    "number": 11,
                    "title": "Done long ago",
                    "state": "CLOSED",
                    "closedAt": "2025-01-01T00:00:00Z",
                    "repository": {"name": "r"},
                    "labels": {"nodes": []},
                },
            },
            {
                "id": "PVTI_3",
                "isArchived": False,
                "fieldValues": {"nodes": [{"field": {"name": "Status"}, "name": "Blocked"}]},
                "content": {
                    "number": 12,
                    "title": "Waiting on upstream",
                    "state": "OPEN",
                    "closedAt": None,
                    "repository": {"name": "r"},
                    "labels": {"nodes": [{"name": "status:blocked"}]},
                },
            },
            {
                "id": "PVTI_4",
                "isArchived": False,
                "fieldValues": {"nodes": [{"field": {"name": "Status"}, "name": "Done"}]},
                "content": {
                    "number": 13,
                    "title": "Just landed",
                    "state": "CLOSED",
                    "closedAt": "2026-12-21T00:00:00Z",
                    "repository": {"name": "r"},
                    "labels": {"nodes": []},
                },
            },
        ]

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Dispatch a GitHub GraphQL request against this in-memory board."""
        payload = json.loads(request.read())
        q: str = payload["query"]
        v: JsonDict = payload.get("variables") or {}
        if "mutation" in q:
            return httpx.Response(200, json={"data": self._mutate(q, v)})
        return httpx.Response(200, json={"data": self._query(q)})

    def _mutate(self, q: str, v: JsonDict) -> JsonDict:
        inp: JsonDict = v.get("input") or {}
        if "createProjectV2Field" in q:
            field_node: JsonDict = {
                "__typename": (
                    "ProjectV2SingleSelectField"
                    if inp["dataType"] == "SINGLE_SELECT"
                    else "ProjectV2Field"
                ),
                "id": f"F_{len(self.fields) + 1}",
                "name": inp["name"],
                "dataType": inp["dataType"],
            }
            if inp.get("singleSelectOptions"):
                field_node["options"] = [
                    {"id": f"O_{i}", **opt} for i, opt in enumerate(inp["singleSelectOptions"], 1)
                ]
            self.fields.append(field_node)
            return {"createProjectV2Field": {"projectV2Field": field_node}}
        if "updateProjectV2Field" in q:
            for existing in self.fields:
                if existing["id"] == inp["fieldId"]:
                    existing["options"] = [
                        {"id": f"O_{i}", **opt}
                        for i, opt in enumerate(inp["singleSelectOptions"], 1)
                    ]
            return {"updateProjectV2Field": {"projectV2Field": {"id": inp["fieldId"]}}}
        if "createProjectV2StatusUpdate" in q:
            self.status_updates.append(inp)
            return {"createProjectV2StatusUpdate": {"statusUpdate": {"id": "SU_1"}}}
        if "createProjectV2" in q:
            self.created = True
            return {
                "createProjectV2": {
                    "projectV2": {"id": "PVT_1", "number": self.number, "title": self.title}
                }
            }
        if "archiveProjectV2Item" in q:
            self.archived_items.append(inp["itemId"])
            return {"archiveProjectV2Item": {"item": {"id": inp["itemId"]}}}
        return {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": inp["itemId"]}}}

    def _query(self, q: str) -> JsonDict:
        if "projectsV2(" in q:
            nodes = (
                [
                    {
                        "id": "PVT_1",
                        "number": self.number,
                        "title": self.title,
                        "closed": False,
                        "fields": {"nodes": self.fields},
                    }
                ]
                if self.created
                else []
            )
            return {
                "user": {
                    "id": "U_1",
                    "projectsV2": {
                        "nodes": nodes,
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    },
                }
            }
        if "items(" in q:
            return {
                "user": {
                    "projectV2": {
                        "id": "PVT_1",
                        "title": self.title,
                        "url": f"https://github.com/users/alice/projects/{self.number}",
                        "statusUpdates": {"nodes": []},
                        "fields": {"nodes": self.fields},
                        "items": {
                            "nodes": self.items,
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        },
                    }
                }
            }
        if "projectV2(" not in q:
            return {"user": {"id": "U_1"}}
        node = (
            {
                "id": "PVT_1",
                "number": self.number,
                "title": self.title,
                "fields": {"nodes": self.fields},
            }
            if self.created
            else None
        )
        return {"user": {"projectV2": node}}


class FakeGitHub:
    """Stateful in-memory GitHub API backing a real :class:`AsyncGitHubClient`."""

    def __init__(self, *, base_backoff: float = 0.0, max_concurrency: int = 20) -> None:
        """Build a stateful fake server wired to ``AsyncGitHubClient`` via ``MockTransport``."""
        self.calls: list[RecordedCall] = []
        self.repos: dict[str, RepoState] = {}
        self.users: dict[str, JsonDict] = {
            "org": {"login": "org", "id": 100, "type": "Organization"},
            "alice": {"login": "alice", "id": 101, "type": "User"},
        }
        self.authenticated_user: JsonDict = {"login": "alice", "id": 101, "type": "User"}
        self.apps: dict[str, JsonDict] = {}
        self.org_teams: dict[tuple[str, str], JsonDict] = {}
        self.custom_roles: dict[str, list[JsonDict]] = {}
        self.priv_key = public.PrivateKey.generate()
        self._pub_b64 = base64.b64encode(bytes(self.priv_key.public_key)).decode("ascii")
        self._ids = itertools.count(1)
        self._once: dict[tuple[str, str], deque[Callable[[httpx.Request], httpx.Response]]] = {}
        self._sticky: dict[tuple[str, str], Callable[[httpx.Request], httpx.Response]] = {}
        self._param_routes: list[
            tuple[str, str, dict[str, str], Callable[[httpx.Request], httpx.Response]]
        ] = []
        self._base_backoff = base_backoff
        self._max_concurrency = max_concurrency
        self.client = self.new_client()

    def new_client(self) -> AsyncGitHubClient:
        """Build a fresh :class:`AsyncGitHubClient` backed by this stateful server."""
        return AsyncGitHubClient(
            "test-token",
            options=ClientOptions(
                base_backoff=self._base_backoff, max_concurrency=self._max_concurrency
            ),
            transport=httpx.MockTransport(self._handle),
        )

    def add_repo(
        self,
        full_name: str = "org/repo",
        *,
        is_org: bool = True,
        archived: bool = False,
        fork: bool = False,
        size: int = 10,
        default_branch: str | None = "main",
        topics: list[str] | None = None,
        branches: list[str] | None = None,
        **extra: object,
    ) -> RepoState:
        """Register an existing repository in the stateful server."""
        owner, _ = full_name.split("/", 1)
        self.users.setdefault(
            owner.casefold(),
            {
                "login": owner,
                "id": next(self._ids),
                "type": "Organization" if is_org else "User",
            },
        )
        state = RepoState(
            payload=make_repo_payload(
                full_name,
                is_org=is_org,
                archived=archived,
                fork=fork,
                size=size,
                default_branch=default_branch,
                topics=topics,
                **extra,
            ),
            branches=["main"] if branches is None else list(branches),
        )
        self.repos[full_name.casefold()] = state
        return state

    def decrypt_secret(self, full_name: str, name: str, *, env: str | None = None) -> str:
        """Decrypt a sealed-box secret written via ``PUT .../secrets/{name}``."""
        repo = self.repos[full_name.casefold()]
        bucket = repo.env_secrets[env] if env else repo.secrets
        raw = base64.b64decode(bucket[name.upper()]["encrypted_value"])
        return public.SealedBox(self.priv_key).decrypt(raw).decode("utf-8")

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
        """Override a specific route (for fault injection, pagination headers, or GraphQL)."""
        fn = handler or _make_responder(status, body, headers)
        key = (method.upper(), path)
        if params is not None:
            self._param_routes.append((method.upper(), path, params, fn))
        elif once:
            self._once.setdefault(key, deque()).append(fn)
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
        body = json.loads(request.content) if request.content else {}
        self.calls.append(RecordedCall(method, path, params, body if request.content else None))

        for r_method, r_path, r_params, fn in reversed(self._param_routes):
            if (
                r_method == method
                and r_path == path
                and all(params.get(k) == v for k, v in r_params.items())
            ):
                return fn(request)
        key = (method, path)
        if self._once.get(key):
            return self._once[key].popleft()(request)
        if key in self._sticky:
            return self._sticky[key](request)
        return self._dispatch(method, path, params, body)

    def _dispatch(
        self, method: str, path: str, params: dict[str, str], body: JsonDict
    ) -> httpx.Response:
        if m := re.fullmatch(r"/repos/([^/]+)/([^/]+)(/.*)?", path):
            repo = self.repos.get(f"{unquote(m[1])}/{unquote(m[2])}".casefold())
            return (
                self._dispatch_repo(repo, method, m[3] or "", params, body)
                if repo is not None
                else _not_found(path)
            )
        if (m := re.fullmatch(r"/orgs/([^/]+)/repos", path)) and method == "POST":
            return self._create_repo(unquote(m[1]), body, is_org=True)
        if path == "/user/repos" and method == "POST":
            return self._create_repo(str(self.authenticated_user["login"]), body, is_org=False)
        if m := re.fullmatch(r"/orgs/([^/]+)/teams/([^/]+)/repos/([^/]+)/([^/]+)", path):
            return self._handle_team_grant(method, m[2], f"{m[3]}/{m[4]}", body)
        return self._dispatch_directory(method, path)

    def _dispatch_directory(self, method: str, path: str) -> httpx.Response:
        if path == "/user" and method == "GET":
            return httpx.Response(200, json=self.authenticated_user)
        if m := re.fullmatch(r"/users/([^/]+)", path):
            item = self.users.get(unquote(m[1]).casefold())
        elif m := re.fullmatch(r"/apps/([^/]+)", path):
            item = self.apps.get(unquote(m[1]).casefold())
        elif m := re.fullmatch(r"/orgs/([^/]+)/custom-repository-roles", path):
            item = {"custom_roles": self.custom_roles.get(unquote(m[1]).casefold(), [])}
        elif m := re.fullmatch(r"/orgs/([^/]+)/teams/([^/]+)", path):
            item = self.org_teams.get((unquote(m[1]).casefold(), unquote(m[2]).casefold()))
        else:
            item = None
        return httpx.Response(200, json=item) if item is not None else _not_found(path)

    def _create_repo(self, owner: str, body: JsonDict, *, is_org: bool) -> httpx.Response:
        full = f"{owner}/{body['name']}"
        if full.casefold() in self.repos:
            return httpx.Response(422, json={"message": "name already exists on this account"})
        extra = {k: v for k, v in body.items() if k not in ("name", "auto_init")}
        state = self.add_repo(full, is_org=is_org, size=0, branches=[], **extra)
        return httpx.Response(201, json=state.payload)

    def _handle_team_grant(
        self, method: str, slug: str, full_name: str, body: JsonDict
    ) -> httpx.Response:
        repo = self.repos.get(full_name.casefold())
        if repo is None:
            return _not_found(full_name)
        key = unquote(slug).casefold()
        if method == "PUT":
            perm = body["permission"]
            repo.teams[key] = {"slug": unquote(slug), "permissions": {perm: True}}
            return httpx.Response(204)
        if method == "DELETE":
            repo.teams.pop(key, None)
            return httpx.Response(204)
        return _not_found(full_name)

    def _dispatch_repo(  # noqa: C901, PLR0911, PLR0912
        self, repo: RepoState, method: str, sub: str, params: dict[str, str], body: JsonDict
    ) -> httpx.Response:
        if (
            repo.payload.get("archived")
            and method != "GET"
            and not (sub == "" and method == "PATCH" and body == {"archived": False})
        ):
            return httpx.Response(403, json={"message": "Repository was archived so is read-only."})
        if sub == "":
            return self._handle_repo_root(repo, method, body)
        if sub == "/topics":
            if method == "GET":
                return httpx.Response(200, json={"names": list(repo.payload.get("topics") or [])})
            if method == "PUT":
                repo.payload["topics"] = list(body["names"])
                return httpx.Response(200, json={"names": repo.payload["topics"]})
        if sub == "/branches" and method == "GET":
            return httpx.Response(200, json=[{"name": b} for b in repo.branches])
        if sub == "/teams" and method == "GET":
            return httpx.Response(200, json=list(repo.teams.values()))
        if sub.startswith("/labels"):
            return self._handle_labels(repo, method, sub, body)
        if sub.startswith("/autolinks"):
            return self._handle_id_collection(
                repo.autolinks,
                method,
                sub,
                "/autolinks",
                body,
                create_fn=lambda i, b: {"id": i, **b},
            )
        if sub.startswith("/keys"):
            return self._handle_id_collection(
                repo.deploy_keys,
                method,
                sub,
                "/keys",
                body,
                create_fn=lambda i, b: {"id": i, **b},
            )
        if sub.startswith("/hooks"):
            return self._handle_hooks(repo, method, sub, body)
        if sub.startswith("/collaborators"):
            return self._handle_collaborators(repo, method, sub, params, body)
        if sub == "/contents/.github/CODEOWNERS":
            return self._handle_codeowners(repo, method, body)
        if sub == "/pages":
            return self._handle_pages(repo, method, body)
        if sub.startswith("/actions/permissions"):
            key = sub.removeprefix("/actions/permissions")
            if method == "GET":
                return httpx.Response(200, json=repo.actions[key])
            if method == "PUT":
                repo.actions[key] = dict(body)
                return httpx.Response(204)
        if sub in (
            "/vulnerability-alerts",
            "/automated-security-fixes",
            "/private-vulnerability-reporting",
        ):
            return self._handle_security(repo, method, sub)
        if sub.startswith("/rulesets"):
            return self._handle_rulesets(repo, method, sub, body)
        if sub.startswith("/actions/secrets"):
            return self._handle_secrets(
                repo.secrets, method, sub.removeprefix("/actions/secrets"), body
            )
        if sub.startswith("/actions/variables"):
            return self._handle_variables(
                repo.variables, method, sub.removeprefix("/actions/variables"), body
            )
        if sub.startswith("/environments"):
            return self._handle_environments(repo, method, sub, body)
        return _not_found(sub)

    def _handle_repo_root(self, repo: RepoState, method: str, body: JsonDict) -> httpx.Response:
        if method == "GET":
            return httpx.Response(200, json=repo.payload)
        if method == "PATCH":
            if "security_and_analysis" in body:
                sa = dict(repo.payload.get("security_and_analysis") or {})
                sa.update(body["security_and_analysis"])
                repo.payload["security_and_analysis"] = sa
            else:
                repo.payload.update(body)
                if "visibility" in body:
                    repo.payload["private"] = body["visibility"] == "private"
                elif "private" in body:
                    repo.payload["visibility"] = "private" if body["private"] else "public"
            return httpx.Response(200, json=repo.payload)
        return _not_found("/")

    def _handle_labels(
        self, repo: RepoState, method: str, sub: str, body: JsonDict
    ) -> httpx.Response:
        if sub == "/labels" and method == "GET":
            return httpx.Response(200, json=list(repo.labels.values()))
        if sub == "/labels" and method == "POST":
            entry = {
                "name": body["name"],
                "color": body["color"],
                "description": body.get("description"),
            }
            repo.labels[body["name"].casefold()] = entry
            return httpx.Response(201, json=entry)
        key = unquote(sub.removeprefix("/labels/")).casefold()
        if method == "PATCH" and key in repo.labels:
            old = repo.labels.pop(key)
            new_name = body.get("new_name", old["name"])
            updated = {
                "name": new_name,
                "color": body.get("color", old["color"]),
                "description": body.get("description", old.get("description")),
            }
            repo.labels[new_name.casefold()] = updated
            return httpx.Response(200, json=updated)
        if method == "DELETE":
            repo.labels.pop(key, None)
            return httpx.Response(204)
        return _not_found(sub)

    def _handle_id_collection(
        self,
        store: dict[int, JsonDict],
        method: str,
        sub: str,
        prefix: str,
        body: JsonDict,
        *,
        create_fn: Callable[[int, JsonDict], JsonDict],
    ) -> httpx.Response:
        if sub == prefix and method == "GET":
            return httpx.Response(200, json=list(store.values()))
        if sub == prefix and method == "POST":
            item_id = next(self._ids)
            store[item_id] = create_fn(item_id, body)
            return httpx.Response(201, json=store[item_id])
        if method == "DELETE":
            store.pop(int(sub.removeprefix(f"{prefix}/")), None)
            return httpx.Response(204)
        return _not_found(sub)

    def _handle_hooks(
        self, repo: RepoState, method: str, sub: str, body: JsonDict
    ) -> httpx.Response:
        if sub == "/hooks" and method == "GET":
            return httpx.Response(200, json=list(repo.webhooks.values()))
        if sub == "/hooks" and method == "POST":
            hid = next(self._ids)
            cfg = {k: ("********" if k == "secret" else v) for k, v in body["config"].items()}
            repo.webhooks[hid] = {
                "id": hid,
                "events": body["events"],
                "active": body["active"],
                "config": cfg,
            }
            return httpx.Response(201, json=repo.webhooks[hid])
        hid = int(sub.removeprefix("/hooks/"))
        if method == "PATCH" and hid in repo.webhooks:
            cfg = {k: ("********" if k == "secret" else v) for k, v in body["config"].items()}
            repo.webhooks[hid] = {
                "id": hid,
                "events": body["events"],
                "active": body["active"],
                "config": cfg,
            }
            return httpx.Response(200, json=repo.webhooks[hid])
        if method == "DELETE":
            repo.webhooks.pop(hid, None)
            return httpx.Response(204)
        return _not_found(sub)

    def _handle_collaborators(
        self,
        repo: RepoState,
        method: str,
        sub: str,
        params: dict[str, str],
        body: JsonDict,
    ) -> httpx.Response:
        if sub == "/collaborators" and method == "GET":
            aff = params.get("affiliation")
            return httpx.Response(
                200,
                json=[
                    c
                    for c in repo.collaborators.values()
                    if aff != "direct" or c.get("direct", True)
                ],
            )
        if m := re.fullmatch(r"/collaborators/([^/]+)/permission", sub):
            c = repo.collaborators.get(unquote(m[1]).casefold())
            role = c["role_name"] if c is not None else "none"
            return httpx.Response(200, json={"permission": role, "role_name": role})
        user = unquote(sub.removeprefix("/collaborators/"))
        key = user.casefold()
        if method == "GET":
            return httpx.Response(204) if key in repo.collaborators else _not_found(sub)
        if method == "PUT":
            repo.collaborators[key] = {
                "login": user,
                "role_name": body["permission"],
                "direct": True,
            }
            return httpx.Response(204)
        if method == "DELETE":
            repo.collaborators.pop(key, None)
            return httpx.Response(204)
        return _not_found(sub)

    def _handle_codeowners(self, repo: RepoState, method: str, body: JsonDict) -> httpx.Response:
        if method == "GET":
            return (
                httpx.Response(200, json=repo.codeowners) if repo.codeowners else _not_found("co")
            )
        if method == "PUT":
            repo.codeowners = {"content": body["content"], "sha": f"sha-{next(self._ids)}"}
            return httpx.Response(200, json={"content": repo.codeowners})
        if method == "DELETE":
            repo.codeowners = None
            return httpx.Response(200, json={})
        return _not_found("codeowners")

    def _handle_pages(self, repo: RepoState, method: str, body: JsonDict) -> httpx.Response:
        if method == "GET":
            return httpx.Response(200, json=repo.pages) if repo.pages else _not_found("/pages")
        if method == "POST":
            repo.pages = dict(body)
            return httpx.Response(201, json=repo.pages)
        if method == "PUT":
            repo.pages = {**(repo.pages or {}), **body}
            return httpx.Response(204)
        if method == "DELETE":
            repo.pages = None
            return httpx.Response(204)
        return _not_found("/pages")

    def _handle_security(self, repo: RepoState, method: str, sub: str) -> httpx.Response:
        if method != "GET":
            enabled = method == "PUT"
            if sub == "/vulnerability-alerts":
                repo.vulnerability_alerts = enabled
            elif sub == "/automated-security-fixes":
                repo.automated_security_fixes = enabled
            else:
                repo.private_vulnerability_reporting = enabled
            return httpx.Response(204)
        if sub == "/vulnerability-alerts":
            return httpx.Response(204 if repo.vulnerability_alerts else 404)
        if sub == "/automated-security-fixes":
            return httpx.Response(200, json={"enabled": repo.automated_security_fixes})
        if repo.private_vulnerability_reporting is None:
            return _not_found(sub)
        return httpx.Response(200, json={"enabled": repo.private_vulnerability_reporting})

    def _handle_rulesets(
        self, repo: RepoState, method: str, sub: str, body: JsonDict
    ) -> httpx.Response:
        if sub == "/rulesets" and method == "GET":
            return httpx.Response(
                200, json=[{"id": r["id"], "name": r["name"]} for r in repo.rulesets.values()]
            )
        if sub == "/rulesets" and method == "POST":
            rid = next(self._ids)
            repo.rulesets[rid] = {"id": rid, **body}
            return httpx.Response(201, json=repo.rulesets[rid])
        rid = int(sub.removeprefix("/rulesets/"))
        if method == "GET":
            return (
                httpx.Response(200, json=repo.rulesets[rid])
                if rid in repo.rulesets
                else _not_found(sub)
            )
        if method == "PUT":
            repo.rulesets[rid] = {"id": rid, **body}
            return httpx.Response(200, json=repo.rulesets[rid])
        if method == "DELETE":
            repo.rulesets.pop(rid, None)
            return httpx.Response(204)
        return _not_found(sub)

    def _handle_secrets(
        self, store: dict[str, JsonDict], method: str, sub: str, body: JsonDict
    ) -> httpx.Response:
        if sub == "/public-key" and method == "GET":
            return httpx.Response(200, json={"key_id": "key-1", "key": self._pub_b64})
        if sub == "" and method == "GET":
            return httpx.Response(
                200,
                json={
                    "secrets": [
                        {"name": v["name"], "updated_at": v["updated_at"]} for v in store.values()
                    ]
                },
            )
        name = unquote(sub.removeprefix("/"))
        if method == "PUT":
            store[name.upper()] = {
                "name": name,
                "encrypted_value": body["encrypted_value"],
                "updated_at": dt.datetime.now(tz=dt.UTC).isoformat(),
            }
            return httpx.Response(201)
        if method == "DELETE":
            store.pop(name.upper(), None)
            return httpx.Response(204)
        return _not_found(sub)

    def _handle_variables(
        self, store: dict[str, JsonDict], method: str, sub: str, body: JsonDict
    ) -> httpx.Response:
        if sub == "" and method == "GET":
            return httpx.Response(200, json={"variables": list(store.values())})
        if sub == "" and method == "POST":
            store[body["name"].upper()] = {"name": body["name"], "value": body["value"]}
            return httpx.Response(201)
        name = unquote(sub.removeprefix("/"))
        if method == "PATCH":
            store[name.upper()] = {"name": body["name"], "value": body["value"]}
            return httpx.Response(204)
        if method == "DELETE":
            store.pop(name.upper(), None)
            return httpx.Response(204)
        return _not_found(sub)

    def _handle_environments(
        self, repo: RepoState, method: str, sub: str, body: JsonDict
    ) -> httpx.Response:
        if sub == "/environments" and method == "GET":
            return httpx.Response(200, json={"environments": list(repo.environments.values())})
        m = re.fullmatch(r"/environments/([^/]+)(/.*)?", sub)
        if not m:
            return _not_found(sub)
        env_name, tail = unquote(m[1]), m[2] or ""
        if tail == "":
            resp = self._handle_environment_root(repo, env_name, method, body)
        elif tail.startswith("/deployment-branch-policies"):
            resp = self._handle_env_patterns(repo, env_name, method, tail, body)
        elif tail.startswith("/secrets"):
            resp = self._handle_secrets(
                repo.env_secrets.setdefault(env_name, {}),
                method,
                tail.removeprefix("/secrets"),
                body,
            )
        elif tail.startswith("/variables"):
            resp = self._handle_variables(
                repo.env_variables.setdefault(env_name, {}),
                method,
                tail.removeprefix("/variables"),
                body,
            )
        else:
            resp = _not_found(sub)
        return resp

    def _handle_env_patterns(
        self, repo: RepoState, env_name: str, method: str, tail: str, body: JsonDict
    ) -> httpx.Response:
        store = repo.env_patterns.setdefault(env_name, {})
        if tail == "/deployment-branch-policies" and method == "GET":
            return httpx.Response(200, json={"branch_policies": list(store.values())})
        return self._handle_id_collection(
            store,
            method,
            tail,
            "/deployment-branch-policies",
            body,
            create_fn=lambda i, b: {"id": i, "name": b["name"], "type": b.get("type", "branch")},
        )

    def _handle_environment_root(
        self, repo: RepoState, env_name: str, method: str, body: JsonDict
    ) -> httpx.Response:
        if method == "PUT":
            rules: list[JsonDict] = []
            if body.get("wait_timer"):
                rules.append({"type": "wait_timer", "wait_timer": body["wait_timer"]})
            if body.get("reviewers") or body.get("prevent_self_review"):
                rules.append(
                    {
                        "type": "required_reviewers",
                        "prevent_self_review": bool(body.get("prevent_self_review", False)),
                        "reviewers": [
                            {"type": r["type"], "reviewer": {"id": r["id"]}}
                            for r in (body.get("reviewers") or [])
                        ],
                    }
                )
            repo.environments[env_name] = {
                "name": env_name,
                "protection_rules": rules,
                "deployment_branch_policy": body.get("deployment_branch_policy"),
            }
            repo.env_patterns.setdefault(env_name, {})
            repo.env_secrets.setdefault(env_name, {})
            repo.env_variables.setdefault(env_name, {})
            return httpx.Response(200, json=repo.environments[env_name])
        if method == "DELETE":
            repo.environments.pop(env_name, None)
            repo.env_patterns.pop(env_name, None)
            repo.env_secrets.pop(env_name, None)
            repo.env_variables.pop(env_name, None)
            return httpx.Response(204)
        return _not_found(env_name)


def _not_found(path: str) -> httpx.Response:
    return httpx.Response(404, json={"message": f"Not Found: {path}"})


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
    """Return a fresh stateful :class:`FakeGitHub` instance."""
    return FakeGitHub()
