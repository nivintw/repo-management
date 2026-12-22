# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository collaborators.

In ``authoritative`` mode, lists direct collaborators once via
``GET /repos/{owner}/{repo}/collaborators?affiliation=direct`` (``per_page=100``), reusing each
direct collaborator's ``role_name`` directly and falling back to concurrent point lookups only
for declared collaborators who are not direct grants. In ``add-only`` mode, checks declared
collaborators concurrently via point lookups without paginating all org members.
"""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from repo_management.changes import Action, Change
from repo_management.client import GitHubError, encode_path_segment, response_data

if TYPE_CHECKING:
    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import Collaborator, SharedConfig

# GitHub's role name reports read/write; the config (and add API) use pull/push.
# triage/maintain/admin are reported verbatim.
_API_TO_CONFIG = {"read": "pull", "write": "push"}
_PERMISSION_ORDER = ("admin", "maintain", "push", "triage", "pull")
_NONE = "none"


class CollaboratorsManager:
    """Add and re-permission direct collaborators; remove unlisted ones only when authoritative."""

    domain = "collaborators"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return changes to add and re-permission collaborators, and (if authoritative) remove."""
        if desired.collaborators is None:
            return []

        authoritative = desired.collaborators_mode == "authoritative"
        direct_users: list[dict[str, Any]] = (
            await client.paginate(f"{repo.url}/collaborators", params={"affiliation": "direct"})
            if authoritative
            else []
        )
        direct_roles = {str(user["login"]).casefold(): _extract_role(user) for user in direct_users}

        async def _check_one(collaborator: Collaborator) -> Change | None:
            key = collaborator.username.casefold()
            if key in direct_roles:
                current = direct_roles[key]
            else:
                current = await _lookup_role(client, repo, collaborator.username)
            return self._collaborator_change(client, repo, collaborator, current)

        checked = await asyncio.gather(*(_check_one(c) for c in desired.collaborators))
        changes = [change for change in checked if change is not None]

        if not authoritative:
            return changes

        wanted = {collaborator.username.casefold() for collaborator in desired.collaborators}
        changes.extend(
            self._remove(client, repo, str(user["login"]))
            for user in direct_users
            if str(user["login"]).casefold() not in wanted
        )
        return changes

    def _remove(self, client: AsyncGitHubClient, repo: Repo, username: str) -> Change:
        url = f"{repo.url}/collaborators/{encode_path_segment(username)}"

        async def apply() -> None:
            await client.request("DELETE", url)

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target=f"collaborator:{username}",
            before=username,
            after=None,
            apply=apply,
        )

    def _collaborator_change(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        collaborator: Collaborator,
        current: str,
    ) -> Change | None:
        want = collaborator.permission
        if current == want:
            return None

        url = f"{repo.url}/collaborators/{encode_path_segment(collaborator.username)}"

        async def apply() -> None:
            await client.request("PUT", url, json={"permission": want})

        is_new = current == _NONE
        return Change(
            domain=self.domain,
            action=Action.CREATE if is_new else Action.UPDATE,
            target=f"collaborator:{collaborator.username}",
            before=None if is_new else current,
            after=want,
            apply=apply,
        )


async def _lookup_role(client: AsyncGitHubClient, repo: Repo, username: str) -> str:
    """Return ``username``'s current collaborator role, or ``"none"`` if not a collaborator."""
    user_url = f"{repo.url}/collaborators/{encode_path_segment(username)}"
    probe = await client.request_raw("GET", user_url)
    if probe.status_code == HTTPStatus.NOT_FOUND:
        return _NONE
    if not probe.is_success:
        raise GitHubError(probe.status_code, response_data(probe), probe.headers)
    data = await client.request("GET", f"{user_url}/permission")
    role = data.get("role_name")
    if isinstance(role, str) and role:
        return _API_TO_CONFIG.get(role, role)
    permission = data.get("permission")
    if isinstance(permission, str) and permission:
        return _API_TO_CONFIG.get(permission, permission)
    return _NONE


def _extract_role(user: dict[str, Any]) -> str:
    """Read a collaborator's config-normalized role from the list-collaborators payload."""
    role = user.get("role_name")
    if isinstance(role, str) and role:
        return _API_TO_CONFIG.get(role, role)
    permissions = user.get("permissions") or {}
    for perm in _PERMISSION_ORDER:
        if permissions.get(perm):
            return perm
    return _NONE
