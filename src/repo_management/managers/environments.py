# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for deployment environments: protection rules plus scoped secrets/variables.

Lists environments with ``per_page=100``, resolves all reviewers concurrently through the
fleet-wide cache on :class:`AsyncGitHubClient`, and plans all environments and their
secrets/variables/branch-policies concurrently.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from repo_management.changes import WAVE_FOLLOW_UP, Action, Change
from repo_management.client import NotFoundError, encode_path_segment
from repo_management.config import ConfigError
from repo_management.managers._secret_variable import (
    SecretsPolicy,
    SecretVariableScope,
    plan_secrets,
    plan_variables,
    unresolved_variable,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import (
        DeploymentBranchPattern,
        Environment,
        Reviewer,
        Secret,
        SharedConfig,
        Variable,
    )


class EnvironmentsManager:
    """Reconcile deployment environments: a declared section is authoritative and complete."""

    domain = "environments"

    def __init__(
        self, *, force: bool = False, source_secrets: Mapping[str, datetime] | None = None
    ) -> None:
        """Build the manager; environment secrets follow the same :class:`SecretsPolicy`."""
        self._policy = SecretsPolicy(force=force, source_secrets=source_secrets)

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return changes to create, update, and delete environments to match the config."""
        if desired.environments is None:
            return []

        live = await client.paginate(f"{repo.url}/environments", items_key="environments")
        existing = {str(env["name"]).casefold(): env for env in live}

        per_env = await asyncio.gather(
            *(
                self._plan_environment(client, repo, item, existing.get(item.name.casefold()))
                for item in desired.environments
            )
        )
        changes = [change for group in per_env for change in group]

        wanted = {item.name.casefold() for item in desired.environments}
        changes.extend(
            self._delete(client, repo, str(env["name"]))
            for key, env in existing.items()
            if key not in wanted
        )
        return changes

    async def _plan_environment(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        item: Environment,
        current: dict[str, Any] | None,
    ) -> list[Change]:
        reviewers = await self._resolve_reviewers(client, repo, item.reviewers)
        if current is None:
            return self._create(client, repo, item, reviewers)

        live_name = str(current["name"])
        item = item.model_copy(update={"name": live_name})

        changes: list[Change] = []
        rule_change = self._rule_change(client, repo, item, current, reviewers)
        if rule_change is not None:
            changes.append(rule_change)

        prefix = f"environment:{item.name}:"
        env_url = _env_url(repo, item.name)
        policy = item.deployment_branch_policy
        secret_changes, var_changes, pattern_changes = await asyncio.gather(
            plan_secrets(
                SecretVariableScope(client, f"{env_url}/secrets", self.domain, prefix),
                item.secrets or [],
                policy=self._policy,
            ),
            plan_variables(
                SecretVariableScope(client, f"{env_url}/variables", self.domain, prefix),
                item.variables or [],
            ),
            self._pattern_changes(client, repo, item.name, policy.patterns)
            if policy is not None and policy.patterns is not None
            else _empty_changes(),
        )
        changes.extend(secret_changes)
        changes.extend(var_changes)
        changes.extend(pattern_changes)
        return changes

    async def _pattern_changes(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        env_name: str,
        patterns: list[DeploymentBranchPattern],
    ) -> list[Change]:
        current_list = await self._list_patterns(client, repo, env_name)
        current = {(str(p["name"]), str(p["type"])): p for p in current_list}
        wanted = {(pattern.name, pattern.type) for pattern in patterns}
        changes = [
            self._create_pattern(client, repo, env_name, pattern)
            for pattern in patterns
            if (pattern.name, pattern.type) not in current
        ]
        changes.extend(
            self._delete_pattern(client, repo, env_name, entry)
            for key, entry in current.items()
            if key not in wanted
        )
        return changes

    async def _list_patterns(
        self, client: AsyncGitHubClient, repo: Repo, env_name: str
    ) -> list[dict[str, Any]]:
        try:
            return await client.paginate(_patterns_url(repo, env_name), items_key="branch_policies")
        except NotFoundError:
            return []

    def _create_pattern(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        env_name: str,
        pattern: DeploymentBranchPattern,
    ) -> Change:
        url = _patterns_url(repo, env_name)
        body = {"name": pattern.name, "type": pattern.type}

        async def apply() -> None:
            await client.request("POST", url, json=body)

        return Change(
            domain=self.domain,
            action=Action.CREATE,
            target=f"environment:{env_name}:pattern:{pattern.type}:{pattern.name}",
            before=None,
            after=body,
            apply=apply,
            # Follow-up wave so an environment rule update turning on custom_branch_policies
            # finishes before new patterns are registered.
            wave=WAVE_FOLLOW_UP,
        )

    def _delete_pattern(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        env_name: str,
        entry: dict[str, Any],
    ) -> Change:
        pattern_id = int(entry["id"])
        name = str(entry["name"])
        type_ = str(entry["type"])
        url = f"{_patterns_url(repo, env_name)}/{pattern_id}"

        async def apply() -> None:
            await client.request("DELETE", url)

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target=f"environment:{env_name}:pattern:{type_}:{name}",
            before={"name": name, "type": type_},
            after=None,
            apply=apply,
            wave=WAVE_FOLLOW_UP,
        )

    async def _resolve_reviewers(
        self, client: AsyncGitHubClient, repo: Repo, reviewers: list[Reviewer] | None
    ) -> list[dict[str, Any]] | None:
        if reviewers is None:
            return None
        return list(
            await asyncio.gather(
                *(self._resolve_reviewer(client, repo, reviewer) for reviewer in reviewers)
            )
        )

    async def _resolve_reviewer(
        self, client: AsyncGitHubClient, repo: Repo, reviewer: Reviewer
    ) -> dict[str, Any]:
        if reviewer.type == "User":
            data = await client.get_user(reviewer.login or "")
            return {"type": "User", "id": int(data["id"])}
        if not repo.is_org:
            msg = (
                f"environment reviewer of type 'Team' (slug={reviewer.slug!r}) requires an "
                "org-owned repository"
            )
            raise ConfigError(msg)
        data = await client.get_team(repo.owner, reviewer.slug or "")
        return {"type": "Team", "id": int(data["id"])}

    def _rule_change(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        item: Environment,
        current: dict[str, Any],
        reviewers: list[dict[str, Any]] | None,
    ) -> Change | None:
        before = _current_rules(current)
        after = _overlay_rules(before, item, reviewers)
        if _normalize(after) == _normalize(before):
            return None

        url = _env_url(repo, item.name)
        payload = _put_environment_payload(after)

        async def apply() -> None:
            await client.request("PUT", url, json=payload)

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target=f"environment:{item.name}",
            before=before,
            after=after,
            apply=apply,
        )

    def _create(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        item: Environment,
        reviewers: list[dict[str, Any]] | None,
    ) -> list[Change]:
        rules = _overlay_rules(_DEFAULT_RULES, item, reviewers)
        item = item.model_copy(
            update={
                "secrets": _present(item.secrets),
                "variables": _present(item.variables),
            }
        )
        policy = item.deployment_branch_policy
        patterns = policy.patterns if policy is not None else None
        env_url = _env_url(repo, item.name)
        put_payload = _put_environment_payload(rules)

        async def apply() -> None:
            await client.request("PUT", env_url, json=put_payload)
            secret_changes, var_changes = await asyncio.gather(
                plan_secrets(
                    SecretVariableScope(client, f"{env_url}/secrets", self.domain),
                    item.secrets or [],
                ),
                plan_variables(
                    SecretVariableScope(client, f"{env_url}/variables", self.domain),
                    item.variables or [],
                ),
            )
            for change in var_changes:
                if change.unresolved:
                    msg = change.error or "unresolved variable value"
                    raise ConfigError(msg)
            pattern_tasks = [
                client.request(
                    "POST",
                    _patterns_url(repo, item.name),
                    json={"name": pattern.name, "type": pattern.type},
                )
                for pattern in patterns or []
            ]
            await asyncio.gather(
                *(change.apply() for change in secret_changes),
                *(change.apply() for change in var_changes),
                *pattern_tasks,
            )

        after: dict[str, Any] = dict(rules)
        if item.secrets is not None:
            after["secrets"] = sorted(secret.name for secret in item.secrets)
        diagnostics: list[Change] = []
        if item.variables is not None:
            after["variables"], diagnostics = self._variable_display(item)
        if patterns is not None:
            after["patterns"] = [{"name": p.name, "type": p.type} for p in patterns]

        create = Change(
            domain=self.domain,
            action=Action.CREATE,
            target=f"environment:{item.name}",
            before=None,
            after=after,
            apply=apply,
            preflight=lambda: _resolve_secret_values(item),
        )
        return [create, *diagnostics]

    def _variable_display(self, item: Environment) -> tuple[dict[str, str], list[Change]]:
        prefix = f"environment:{item.name}:"
        resolved: dict[str, str] = {}
        diagnostics: list[Change] = []
        for variable in item.variables or []:
            try:
                resolved[variable.name] = variable.resolve()
            except ConfigError as exc:
                resolved[variable.name] = f"(unresolved: {exc})"
                diagnostics.append(
                    unresolved_variable(variable.name, str(exc), self.domain, prefix)
                )
        return resolved, diagnostics

    def _delete(self, client: AsyncGitHubClient, repo: Repo, name: str) -> Change:
        url = _env_url(repo, name)

        async def apply() -> None:
            await client.request("DELETE", url)

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target=f"environment:{name}",
            before=f"environment:{name}",
            after=None,
            apply=apply,
        )


async def _empty_changes() -> list[Change]:
    return []


def _resolve_secret_values(item: Environment) -> None:
    for secret in item.secrets or []:
        secret.resolve()


def _present[T: (Secret, Variable)](items: list[T] | None) -> list[T] | None:
    return None if items is None else [item for item in items if not item.absent]


def _env_url(repo: Repo, env_name: str) -> str:
    return f"{repo.url}/environments/{encode_path_segment(env_name)}"


def _patterns_url(repo: Repo, env_name: str) -> str:
    return f"{_env_url(repo, env_name)}/deployment-branch-policies"


_DEFAULT_RULES: dict[str, Any] = {
    "wait_timer": 0,
    "reviewers": [],
    "prevent_self_review": False,
    "deployment_branch_policy": None,
}


def _overlay_rules(
    before: dict[str, Any], item: Environment, reviewers: list[dict[str, Any]] | None
) -> dict[str, Any]:
    after = dict(before)
    if item.wait_timer is not None:
        after["wait_timer"] = item.wait_timer
    if reviewers is not None:
        after["reviewers"] = reviewers
    if item.prevent_self_review is not None:
        after["prevent_self_review"] = item.prevent_self_review
    if item.deployment_branch_policy is not None:
        after["deployment_branch_policy"] = {
            "protected_branches": item.deployment_branch_policy.protected_branches,
            "custom_branch_policies": item.deployment_branch_policy.custom_branch_policies,
        }
    return after


def _current_rules(current: dict[str, Any]) -> dict[str, Any]:
    wait_timer = 0
    reviewers: list[dict[str, Any]] = []
    prevent_self_review = False
    for rule in current.get("protection_rules") or []:
        rule_type = rule.get("type")
        if rule_type == "wait_timer":
            wait_timer = int(rule.get("wait_timer") or 0)
        elif rule_type == "required_reviewers":
            prevent_self_review = bool(rule.get("prevent_self_review", False))
            reviewers = [
                {"type": reviewer["type"], "id": int(reviewer["reviewer"]["id"])}
                for reviewer in (rule.get("reviewers") or [])
            ]

    policy = current.get("deployment_branch_policy")
    return {
        "wait_timer": wait_timer,
        "reviewers": reviewers,
        "prevent_self_review": prevent_self_review,
        "deployment_branch_policy": (
            {
                "protected_branches": bool(policy["protected_branches"]),
                "custom_branch_policies": bool(policy["custom_branch_policies"]),
            }
            if isinstance(policy, dict)
            else None
        ),
    }


def _normalize(rules: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(rules)
    normalized["reviewers"] = sorted(
        (reviewer["type"], reviewer["id"]) for reviewer in rules["reviewers"]
    )
    return normalized


def _put_environment_payload(rules: dict[str, Any]) -> dict[str, Any]:
    return {
        "wait_timer": rules["wait_timer"],
        "reviewers": [{"type": r["type"], "id": r["id"]} for r in rules["reviewers"]],
        "prevent_self_review": rules["prevent_self_review"],
        "deployment_branch_policy": rules["deployment_branch_policy"],
    }
