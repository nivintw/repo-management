# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository autolink references.

GitHub's autolinks API has no update endpoint: it only supports create, list, and delete.
A changed ``url_template`` or ``is_alphanumeric`` for an existing ``key_prefix`` is planned as
a DELETE (``wave=0``) followed by a replacement CREATE (``wave=1``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from repo_management.changes import WAVE_DEFAULT, WAVE_FOLLOW_UP, Action, Change

if TYPE_CHECKING:
    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import Autolink, SharedConfig


class AutolinksManager:
    """Reconcile listed autolinks; ``absent: true`` deletes one.

    Unlisted autolinks are deleted only under ``autolinks_mode: authoritative``.
    """

    domain = "autolinks"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return changes to create and delete autolinks to match the config."""
        if desired.autolinks is None:
            return []

        live = await client.paginate(f"{repo.url}/autolinks")
        existing = {str(autolink["key_prefix"]): autolink for autolink in live}
        wanted = desired.autolinks
        changes: list[Change] = []

        for item in wanted:
            current = existing.get(item.key_prefix)
            if item.url_template is None:
                if current is not None:
                    changes.append(self._delete(client, repo, current))
            elif current is None:
                changes.append(self._create(client, repo, item, item.url_template))
            elif _autolink_differs(current, item, item.url_template):
                changes.append(self._delete(client, repo, current))
                changes.append(
                    self._create(client, repo, item, item.url_template, wave=WAVE_FOLLOW_UP)
                )

        if desired.autolinks_mode == "authoritative":
            listed = {item.key_prefix for item in wanted}
            changes.extend(
                self._delete(client, repo, autolink)
                for prefix, autolink in existing.items()
                if prefix not in listed
            )

        return changes

    def _create(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        item: Autolink,
        url_template: str,
        *,
        wave: int = WAVE_DEFAULT,
    ) -> Change:
        async def apply() -> None:
            await client.request(
                "POST",
                f"{repo.url}/autolinks",
                json={
                    "key_prefix": item.key_prefix,
                    "url_template": url_template,
                    "is_alphanumeric": item.is_alphanumeric,
                },
            )

        return Change(
            domain=self.domain,
            action=Action.CREATE,
            target=f"autolink:{item.key_prefix}",
            before=None,
            after=_summary(url_template, is_alphanumeric=item.is_alphanumeric),
            apply=apply,
            wave=wave,
        )

    def _delete(self, client: AsyncGitHubClient, repo: Repo, autolink: dict[str, Any]) -> Change:
        autolink_id = int(autolink["id"])
        key_prefix = str(autolink["key_prefix"])
        url_template = str(autolink["url_template"])
        is_alphanumeric = bool(autolink.get("is_alphanumeric", True))

        async def apply() -> None:
            await client.request("DELETE", f"{repo.url}/autolinks/{autolink_id}")

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target=f"autolink:{key_prefix}",
            before=_summary(url_template, is_alphanumeric=is_alphanumeric),
            after=None,
            apply=apply,
        )


def _autolink_differs(current: dict[str, Any], item: Autolink, url_template: str) -> bool:
    """Whether an autolink needs replacing, since there is no in-place update."""
    if str(current["url_template"]) != url_template:
        return True
    return bool(current.get("is_alphanumeric", True)) != item.is_alphanumeric


def _summary(url_template: str, *, is_alphanumeric: bool) -> dict[str, object]:
    return {"url_template": url_template, "is_alphanumeric": is_alphanumeric}
