# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository Actions permissions and workflow permissions."""

import asyncio
from typing import TYPE_CHECKING, Any

from repo_management.changes import WAVE_DEFAULT, WAVE_FOLLOW_UP, Action, Change

if TYPE_CHECKING:
    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import SelectedActions, SharedConfig


class ActionsManager:
    """Reconcile Actions enablement/policy and workflow permissions."""

    domain = "actions"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return changes across the seven Actions settings endpoints, fetched concurrently.

        Each endpoint is diffed independently, and an endpoint whose config fields are all
        unset is skipped without a GET (see :meth:`_partial_change`). The top-level
        ``/actions/permissions`` write runs in ``WAVE_DEFAULT`` while the dependent sub-endpoints
        run in ``WAVE_FOLLOW_UP`` so enabling Actions or switching ``allowed_actions: selected``
        always commits first.
        """
        actions = desired.actions
        if actions is None:
            return []

        fork_private = actions.fork_pr_workflows_private_repos
        tasks = [
            self._partial_change(
                client,
                target="permissions",
                url=f"{repo.url}/actions/permissions",
                wanted={
                    "enabled": actions.enabled,
                    "allowed_actions": actions.allowed_actions,
                    "sha_pinning_required": actions.sha_pinning_required,
                },
                wave=WAVE_DEFAULT,
            ),
            self._selected_actions_change(client, repo, actions.selected_actions),
            self._partial_change(
                client,
                target="workflow permissions",
                url=f"{repo.url}/actions/permissions/workflow",
                wanted={
                    "default_workflow_permissions": actions.default_workflow_permissions,
                    "can_approve_pull_request_reviews": actions.can_approve_pull_request_reviews,
                },
                wave=WAVE_FOLLOW_UP,
            ),
            self._partial_change(
                client,
                target="external access",
                url=f"{repo.url}/actions/permissions/access",
                wanted={"access_level": actions.access_level},
                wave=WAVE_FOLLOW_UP,
            ),
            self._partial_change(
                client,
                target="artifact and log retention",
                url=f"{repo.url}/actions/permissions/artifact-and-log-retention",
                wanted={"days": actions.artifact_and_log_retention_days},
                wave=WAVE_FOLLOW_UP,
            ),
            self._partial_change(
                client,
                target="fork PR contributor approval",
                url=f"{repo.url}/actions/permissions/fork-pr-contributor-approval",
                wanted={"approval_policy": actions.fork_pr_contributor_approval},
                wave=WAVE_FOLLOW_UP,
            ),
            self._partial_change(
                client,
                target="fork PR workflows (private repos)",
                url=f"{repo.url}/actions/permissions/fork-pr-workflows-private-repos",
                wanted=fork_private.model_dump() if fork_private is not None else {},
                wave=WAVE_FOLLOW_UP,
            ),
        ]
        candidates = await asyncio.gather(*tasks)
        return [change for change in candidates if change is not None]

    async def _partial_change(
        self,
        client: AsyncGitHubClient,
        *,
        target: str,
        url: str,
        wanted: dict[str, Any],
        wave: int,
    ) -> Change | None:
        """Diff a subset of fields on a GET/PUT endpoint, preserving whichever are unmanaged."""
        if not wanted or all(want is None for want in wanted.values()):
            return None
        data = await client.request("GET", url)
        before: dict[str, Any] = {}
        after: dict[str, Any] = {}
        payload: dict[str, Any] = {}
        for field, want in wanted.items():
            current = data.get(field)
            if want is None:
                if current is not None:
                    payload[field] = current
                continue
            payload[field] = want
            if current != want:
                before[field] = current
                after[field] = want
        if not after:
            return None

        async def apply() -> None:
            await client.request("PUT", url, json=payload)

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target=target,
            before=before,
            after=after,
            apply=apply,
            wave=wave,
        )

    async def _selected_actions_change(
        self, client: AsyncGitHubClient, repo: Repo, want: SelectedActions | None
    ) -> Change | None:
        if want is None:
            return None
        url = f"{repo.url}/actions/permissions/selected-actions"
        data = await client.request("GET", url)
        wanted = want.model_dump(mode="json")
        wanted["patterns_allowed"] = sorted(wanted["patterns_allowed"])
        before = {field: data.get(field) for field in wanted}
        if isinstance(live_patterns := before.get("patterns_allowed"), list):
            before["patterns_allowed"] = sorted(live_patterns)
        if before == wanted:
            return None

        async def apply() -> None:
            await client.request("PUT", url, json=wanted)

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target="selected actions",
            before=before,
            after=wanted,
            apply=apply,
            wave=WAVE_FOLLOW_UP,
        )
