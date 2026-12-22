# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository settings, features, and merge options."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from repo_management.changes import WAVE_ARCHIVE, WAVE_UNARCHIVE, Action, Change

if TYPE_CHECKING:
    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import Settings, SharedConfig

# Settings fields that are not PATCH /repos/{owner}/{repo} scalar fields and get their own call.
_SPECIAL_FIELDS = {"topics"}

# GitHub's API requires the *_title field in the same PATCH whenever its *_message
# counterpart is present -- even if the title's value isn't itself changing. The
# Settings model's validator guarantees both are declared whenever the message is,
# so `wanted` always has the paired title's value available to backfill with.
_PAIRED_TITLE_FIELD = {
    "squash_merge_commit_message": "squash_merge_commit_title",
    "merge_commit_message": "merge_commit_title",
}


class SettingsManager:
    """Reconcile scalar repository settings and the topics list."""

    domain = "settings"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return settings changes (unarchive first, archive last) plus topics."""
        settings = desired.settings
        if settings is None:
            return []

        changes = await self._edit_changes(client, repo, settings)
        if settings.topics is not None:
            topics = await self._topics_change(client, repo, settings.topics)
            if topics is not None:
                changes.append(topics)
        return changes

    async def _edit_changes(
        self, client: AsyncGitHubClient, repo: Repo, settings: Settings
    ) -> list[Change]:
        wanted: dict[str, Any] = settings.model_dump(exclude_none=True, exclude=_SPECIAL_FIELDS)
        # An empty repository has no branches yet; GitHub returns 422 if asked to switch
        # default_branch before the first commit exists. Check GET /branches?per_page=1 only
        # when size == 0 and default_branch actually differs so tiny (<1 KB) non-empty repos
        # still converge while genuinely empty repos skip cleanly.
        if (
            repo.size == 0
            and "default_branch" in wanted
            and repo.raw.get("default_branch") != wanted["default_branch"]
        ):
            branches = await client.request_json(
                "GET", f"{repo.url}/branches", params={"per_page": 1}
            )
            if not branches:
                wanted.pop("default_branch")

        before: dict[str, Any] = {}
        for key, value in wanted.items():
            current = repo.archived if key == "archived" else repo.raw.get(key)
            if current != value:
                before[key] = current
        after = {k: v for k, v in wanted.items() if k in before}
        if not after:
            return []

        changes: list[Change] = []
        archive_change = self._extract_archive_change(client, repo, before, after)
        if archive_change is not None and archive_change.wave == WAVE_UNARCHIVE:
            changes.append(archive_change)
        if after:
            changes.append(self._settings_patch(client, repo, wanted, before, after))
        if archive_change is not None and archive_change.wave == WAVE_ARCHIVE:
            changes.append(archive_change)
        return changes

    def _extract_archive_change(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        before: dict[str, Any],
        after: dict[str, Any],
    ) -> Change | None:
        # Split `archived` transitions into their own wave: unarchiving runs first (WAVE_UNARCHIVE)
        # so the repository becomes writable before every other change; archiving runs last
        # (WAVE_ARCHIVE) so every other setting and domain manager finishes first.
        if "archived" not in after:
            return None
        archive_before = before.pop("archived")
        want_archived = bool(after.pop("archived"))
        wave = WAVE_ARCHIVE if want_archived else WAVE_UNARCHIVE

        async def apply_archive() -> None:
            await client.request("PATCH", repo.url, json={"archived": want_archived})

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target="archived",
            before=archive_before,
            after=want_archived,
            apply=apply_archive,
            wave=wave,
        )

    def _settings_patch(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        wanted: dict[str, Any],
        before: dict[str, Any],
        after: dict[str, Any],
    ) -> Change:
        payload = dict(after)
        for message_field, title_field in _PAIRED_TITLE_FIELD.items():
            if message_field in payload and title_field not in payload:
                payload[title_field] = wanted[title_field]

        async def apply_settings() -> None:
            await client.request("PATCH", repo.url, json=payload)

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target="settings",
            before=before,
            after=after,
            apply=apply_settings,
        )

    async def _topics_change(
        self, client: AsyncGitHubClient, repo: Repo, want: list[str]
    ) -> Change | None:
        # GET /repos/{owner}/{repo} normally includes `topics`, avoiding an extra GET /topics call;
        # fall back to GET /topics only if a partial repo payload omitted the key.
        if isinstance(repo.raw.get("topics"), list):
            current = repo.topics
        else:
            data = await client.request("GET", f"{repo.url}/topics")
            names = data.get("names")
            current = [str(name) for name in names] if isinstance(names, list) else []
        if sorted(current) == sorted(want):
            return None

        async def apply() -> None:
            await client.request("PUT", f"{repo.url}/topics", json={"names": want})

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target="topics",
            before=sorted(current),
            after=sorted(want),
            apply=apply,
        )
