# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for GitHub Pages configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from repo_management.changes import WAVE_FOLLOW_UP, Action, Change
from repo_management.client import NotFoundError

if TYPE_CHECKING:
    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import Pages, SharedConfig


class PagesManager:
    """Reconcile GitHub Pages configuration: create, update, or disable to match the config."""

    domain = "pages"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return at most one change to create, update, or disable Pages."""
        pages = desired.pages
        if pages is None:
            return []

        url = f"{repo.url}/pages"
        current = await self._get(client, url)

        if not pages.enabled:
            return [] if current is None else [self._disable(client, url, current)]
        if current is None:
            return [self._create(client, url, pages)]

        fields = _wanted_fields(pages)
        if all(current.get(field) == value for field, value in fields.items()):
            return []
        return [self._update(client, url, fields, current)]

    async def _get(self, client: AsyncGitHubClient, url: str) -> dict[str, Any] | None:
        try:
            return await client.request("GET", url)
        except NotFoundError:
            return None

    def _create(self, client: AsyncGitHubClient, url: str, pages: Pages) -> Change:
        fields = _wanted_fields(pages)
        create_body = {key: fields[key] for key in ("build_type", "source") if key in fields}
        follow_up = {key: value for key, value in fields.items() if key not in create_body}

        async def apply() -> None:
            await client.request("POST", url, json=create_body)
            if follow_up:
                await client.request("PUT", url, json=follow_up)

        return Change(
            domain=self.domain,
            action=Action.CREATE,
            target="pages",
            before=None,
            after=fields,
            apply=apply,
            # Follow-up wave so initial contents commits (e.g. CODEOWNERS) land first.
            wave=WAVE_FOLLOW_UP,
        )

    def _update(
        self,
        client: AsyncGitHubClient,
        url: str,
        fields: dict[str, Any],
        current: dict[str, Any],
    ) -> Change:
        async def apply() -> None:
            await client.request("PUT", url, json=fields)

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target="pages",
            before={field: current.get(field) for field in fields},
            after=fields,
            apply=apply,
            wave=WAVE_FOLLOW_UP,
        )

    def _disable(self, client: AsyncGitHubClient, url: str, current: dict[str, Any]) -> Change:
        async def apply() -> None:
            await client.request("DELETE", url)

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target="pages",
            before=_summary(current),
            after=None,
            apply=apply,
        )


def _wanted_fields(pages: Pages) -> dict[str, Any]:
    fields: dict[str, Any] = {"build_type": pages.build_type}
    if pages.source is not None:
        fields["source"] = {"branch": pages.source.branch, "path": pages.source.path}
    if pages.cname is not None:
        fields["cname"] = pages.cname
    if pages.https_enforced is not None:
        fields["https_enforced"] = pages.https_enforced
    return fields


def _summary(current: dict[str, Any]) -> dict[str, Any]:
    return {
        "build_type": current.get("build_type"),
        "source": current.get("source"),
        "cname": current.get("cname"),
        "https_enforced": current.get("https_enforced"),
    }
