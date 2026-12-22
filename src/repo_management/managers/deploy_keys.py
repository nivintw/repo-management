# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository deploy keys.

GitHub's deploy-key API has no update endpoint, so when a key's ``title`` or ``read_only``
differs for the same normalized key content, this manager emits a DELETE (``wave=0``) paired
with a replacement CREATE (``wave=1``) so the delete finishes before the recreate runs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from repo_management.changes import WAVE_DEFAULT, WAVE_FOLLOW_UP, Action, Change
from repo_management.config import normalize_deploy_key

if TYPE_CHECKING:
    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import DeployKey, SharedConfig


class DeployKeysManager:
    """Reconcile the deploy keys a config lists; prune unlisted ones only when authoritative."""

    domain = "deploy_keys"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return changes to create and delete+recreate keys, and (if authoritative) prune."""
        if desired.deploy_keys is None:
            return []

        live = await client.paginate(f"{repo.url}/keys")
        existing = {normalize_deploy_key(str(key["key"])): key for key in live}
        wanted = desired.deploy_keys
        changes: list[Change] = []

        for item in wanted:
            current = existing.get(normalize_deploy_key(item.key))
            if current is None:
                changes.append(self._create(client, repo, item))
            elif _deploy_key_differs(current, item):
                changes.append(self._delete(client, repo, current))
                changes.append(self._create(client, repo, item, wave=WAVE_FOLLOW_UP))

        if desired.deploy_keys_mode == "authoritative":
            wanted_keys = {normalize_deploy_key(item.key) for item in wanted}
            changes.extend(
                self._delete(client, repo, key)
                for content, key in existing.items()
                if content not in wanted_keys
            )

        return changes

    def _create(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        item: DeployKey,
        *,
        wave: int = WAVE_DEFAULT,
    ) -> Change:
        async def apply() -> None:
            await client.request(
                "POST",
                f"{repo.url}/keys",
                json={
                    "title": item.title,
                    "key": item.key.strip(),
                    "read_only": item.read_only,
                },
            )

        return Change(
            domain=self.domain,
            action=Action.CREATE,
            target=f"deploy_key:{item.title}",
            before=None,
            after=_summary(item.title, read_only=item.read_only),
            apply=apply,
            wave=wave,
        )

    def _delete(self, client: AsyncGitHubClient, repo: Repo, key: dict[str, Any]) -> Change:
        key_id = int(key["id"])
        title = str(key["title"])
        read_only = bool(key["read_only"])

        async def apply() -> None:
            await client.request("DELETE", f"{repo.url}/keys/{key_id}")

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target=f"deploy_key:{title}",
            before=_summary(title, read_only=read_only),
            after=None,
            apply=apply,
        )


def _deploy_key_differs(current: dict[str, Any], item: DeployKey) -> bool:
    """Whether the same-content key needs a delete+recreate to match title/read_only."""
    return str(current["title"]) != item.title or bool(current["read_only"]) != item.read_only


def _summary(title: str, *, read_only: bool) -> dict[str, Any]:
    return {"title": title, "read_only": read_only}
