# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Shared async secret/variable diff helpers.

Reused by ``SecretsManager``, ``VariablesManager``, and ``EnvironmentsManager`` for both
repo-scoped (``/repos/{owner}/{repo}/actions/{secrets,variables}``) and environment-scoped
(``/repos/{owner}/{repo}/environments/{env}/{secrets,variables}``) endpoints.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from repo_management.changes import Action, Change
from repo_management.client import encode_path_segment
from repo_management.config import ConfigError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from repo_management.client import AsyncGitHubClient
    from repo_management.config import Secret, Variable


@dataclass(frozen=True)
class SecretsPolicy:
    """When to re-push an *existing* secret whose value can't be read back to diff.

    - ``force`` re-pushes every declared secret unconditionally (rotation).
    - ``source_secrets`` — a ``{source-secret-name: updated_at}`` map from the source repo (see
      :func:`repo_management.client.source_secret_timestamps`) — re-pushes only the secrets
      whose source changed more recently than the target's own ``updated_at``.
    """

    force: bool = False
    source_secrets: Mapping[str, dt.datetime] | None = None


@dataclass(frozen=True)
class SecretVariableScope:
    """Endpoint coordinates shared across secret/variable diff helpers."""

    client: AsyncGitHubClient
    base_path: str
    domain: str
    target_prefix: str = ""


async def plan_secrets(
    scope: SecretVariableScope,
    desired: list[Secret],
    *,
    policy: SecretsPolicy | None = None,
    live_secrets: list[dict[str, Any]] | None = None,
) -> list[Change]:
    """Diff ``desired`` secrets against live secrets under ``scope.base_path``."""
    if not desired:
        return []
    policy = policy or SecretsPolicy()
    items = (
        live_secrets
        if live_secrets is not None
        else await scope.client.paginate(scope.base_path, items_key="secrets")
    )
    existing = {str(secret["name"]).upper(): secret for secret in items}
    changes: list[Change] = []
    for secret in desired:
        live = existing.get(secret.name.upper())
        if secret.absent:
            if live is not None:
                changes.append(_delete_secret(scope, str(live["name"])))
        elif live is None:
            changes.append(_upsert_secret(scope, secret, exists=False))
        elif policy.force or _source_is_newer(
            secret, _parse_updated_at(live.get("updated_at")), policy.source_secrets
        ):
            renamed = secret.model_copy(update={"name": str(live["name"])})
            changes.append(_upsert_secret(scope, renamed, exists=True))
    return changes


def _parse_updated_at(raw: object) -> dt.datetime | None:
    if isinstance(raw, dt.datetime):
        return raw
    if isinstance(raw, str) and raw:
        return dt.datetime.fromisoformat(raw)
    return None


def _source_is_newer(
    secret: Secret,
    target_updated: dt.datetime | None,
    source_secrets: Mapping[str, dt.datetime] | None,
) -> bool:
    """Whether ``secret``'s source changed more recently than the target's last write."""
    if not source_secrets or secret.value_from_env is None or target_updated is None:
        return False
    source_updated = source_secrets.get(secret.value_from_env)
    return source_updated is not None and source_updated > target_updated


def _delete_secret(scope: SecretVariableScope, name: str) -> Change:
    url = f"{scope.base_path}/{encode_path_segment(name)}"

    async def apply() -> None:
        await scope.client.request("DELETE", url)

    return Change(
        domain=scope.domain,
        action=Action.DELETE,
        target=f"{scope.target_prefix}secret:{name}",
        before="(exists)",
        after=None,
        apply=apply,
    )


def _upsert_secret(scope: SecretVariableScope, secret: Secret, *, exists: bool) -> Change:
    async def apply() -> None:
        await scope.client.put_secret(scope.base_path, secret.name, secret.resolve())

    def preflight() -> None:
        secret.resolve()

    return Change(
        domain=scope.domain,
        action=Action.UPDATE if exists else Action.CREATE,
        target=f"{scope.target_prefix}secret:{secret.name}",
        before="(exists)" if exists else None,
        after="(set)",
        apply=apply,
        secret=True,
        preflight=preflight,
    )


async def plan_variables(scope: SecretVariableScope, desired: list[Variable]) -> list[Change]:
    """Diff ``desired`` variables against live variables under ``scope.base_path``."""
    if not desired:
        return []
    live = await scope.client.paginate(scope.base_path, items_key="variables")
    existing = {str(variable["name"]).upper(): variable for variable in live}
    changes: list[Change] = []

    for item in desired:
        current = existing.get(item.name.upper())
        if item.absent:
            if current is not None:
                changes.append(_delete_variable(scope, current))
            continue
        try:
            value = item.resolve()
        except ConfigError as exc:
            changes.append(
                unresolved_variable(item.name, str(exc), scope.domain, scope.target_prefix)
            )
            continue
        if current is None:
            changes.append(_create_variable(scope, item.name, value))
        elif str(current["value"]) != value:
            changes.append(_update_variable(scope, current, value))
    return changes


def unresolved_variable(name: str, message: str, domain: str, target_prefix: str = "") -> Change:
    """Build a diagnostic :class:`Change` for a variable whose desired value can't be resolved."""
    return Change.diagnostic(domain, f"{target_prefix}variable:{name}", message)


def _create_variable(scope: SecretVariableScope, name: str, value: str) -> Change:
    async def apply() -> None:
        await scope.client.request("POST", scope.base_path, json={"name": name, "value": value})

    return Change(
        domain=scope.domain,
        action=Action.CREATE,
        target=f"{scope.target_prefix}variable:{name}",
        before=None,
        after=value,
        apply=apply,
    )


def _update_variable(scope: SecretVariableScope, current: dict[str, Any], value: str) -> Change:
    name = str(current["name"])
    url = f"{scope.base_path}/{encode_path_segment(name)}"

    async def apply() -> None:
        await scope.client.request("PATCH", url, json={"name": name, "value": value})

    return Change(
        domain=scope.domain,
        action=Action.UPDATE,
        target=f"{scope.target_prefix}variable:{name}",
        before=str(current["value"]),
        after=value,
        apply=apply,
    )


def _delete_variable(scope: SecretVariableScope, variable: dict[str, Any]) -> Change:
    name = str(variable["name"])
    url = f"{scope.base_path}/{encode_path_segment(name)}"

    async def apply() -> None:
        await scope.client.request("DELETE", url)

    return Change(
        domain=scope.domain,
        action=Action.DELETE,
        target=f"{scope.target_prefix}variable:{name}",
        before=str(variable["value"]),
        after=None,
        apply=apply,
    )
