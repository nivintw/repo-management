# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for team → repository permission grants."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from repo_management.changes import Action, Change
from repo_management.client import encode_path_segment
from repo_management.config import ConfigError

if TYPE_CHECKING:
    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import SharedConfig, TeamAccess

# Repository roles from most to least privileged — the granular permission is the highest flag
# set in a team's `permissions` object (the legacy scalar `permission` collapses roles).
_ROLES = ("admin", "maintain", "push", "triage", "pull")


class TeamsManager:
    """Grant and re-permission listed teams; revoke unlisted ones only when authoritative."""

    domain = "teams"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return changes to grant and re-permission teams, and (if authoritative) revoke."""
        if desired.teams is None:
            return []

        if not repo.is_org:
            msg = "a 'teams' section requires an org-owned repository (teams are org-scoped)"
            raise ConfigError(msg)

        org_login = repo.owner
        live = await client.paginate(f"{repo.url}/teams")
        existing = {str(team["slug"]): _role(team) for team in live}
        roles = {slug.casefold(): role for slug, role in existing.items()}
        changes: list[Change] = []
        for team in desired.teams:
            change = self._grant_change(
                client, repo, org_login, team, roles.get(team.slug.casefold())
            )
            if change is not None:
                changes.append(change)

        if desired.teams_mode != "authoritative":
            return changes

        wanted = {team.slug.casefold() for team in desired.teams}
        changes.extend(
            self._revoke(client, repo, org_login, slug)
            for slug in existing
            if slug.casefold() not in wanted
        )
        return changes

    def _grant_change(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        org_login: str,
        team: TeamAccess,
        current: str | None,
    ) -> Change | None:
        if current == team.permission:
            return None

        url = (
            f"/orgs/{encode_path_segment(org_login)}/teams/{encode_path_segment(team.slug)}"
            f"{repo.url}"
        )

        async def apply() -> None:
            await client.request("PUT", url, json={"permission": team.permission})

        is_new = current is None
        return Change(
            domain=self.domain,
            action=Action.CREATE if is_new else Action.UPDATE,
            target=f"team:{team.slug}",
            before=None if is_new else current,
            after=team.permission,
            apply=apply,
        )

    def _revoke(self, client: AsyncGitHubClient, repo: Repo, org_login: str, slug: str) -> Change:
        url = f"/orgs/{encode_path_segment(org_login)}/teams/{encode_path_segment(slug)}{repo.url}"

        async def apply() -> None:
            await client.request("DELETE", url)

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target=f"team:{slug}",
            before=slug,
            after=None,
            apply=apply,
        )


def _role(team: dict[str, Any]) -> str:
    """Derive a team's granular repo role from its API listing entry."""
    permissions = team.get("permissions") or {}
    for role in _ROLES:
        if permissions.get(role):
            return role
    return str(team.get("permission", "pull"))
