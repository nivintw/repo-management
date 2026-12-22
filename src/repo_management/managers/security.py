# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository security posture toggles.

The five ``Security`` fields map to four independent GitHub endpoints, fetched concurrently:
one combined change for the ``security_and_analysis`` sub-object (already present in the repo
payload — no extra GET), one for vulnerability alerts, one for automated security fixes, and
one for private vulnerability reporting. A 404 from PVR is treated as "currently disabled".
"""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING

from repo_management.changes import WAVE_FOLLOW_UP, Action, Change
from repo_management.client import GitHubError, NotFoundError, response_data

if TYPE_CHECKING:
    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import Security, SharedConfig


class SecurityManager:
    """Reconcile secret scanning, vulnerability alerts, security fixes, and PVR."""

    domain = "security"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return changes for each independently-differing security toggle."""
        security = desired.security
        if security is None:
            return []

        sec_analysis = self._security_and_analysis_change(client, repo, security)
        async_candidates = await asyncio.gather(
            self._vulnerability_alerts_change(client, repo, want=security.vulnerability_alerts),
            self._automated_security_fixes_change(
                client, repo, want=security.automated_security_fixes
            ),
            self._private_vulnerability_reporting_change(
                client, repo, want=security.private_vulnerability_reporting
            ),
        )
        candidates = [sec_analysis, *async_candidates]
        return [change for change in candidates if change is not None]

    def _security_and_analysis_change(
        self, client: AsyncGitHubClient, repo: Repo, security: Security
    ) -> Change | None:
        wanted = {
            "secret_scanning": security.secret_scanning,
            "secret_scanning_push_protection": security.secret_scanning_push_protection,
        }
        if all(want is None for want in wanted.values()):
            return None

        current = repo.security_and_analysis or {}
        before: dict[str, str | None] = {}
        after: dict[str, str] = {}
        for field, want in wanted.items():
            if want is None:
                continue
            want_status = "enabled" if want else "disabled"
            entry = current.get(field)
            current_status = entry.get("status") if isinstance(entry, dict) else None
            if current_status != want_status:
                before[field] = current_status
                after[field] = want_status
        if not after:
            return None

        payload = {field: {"status": status} for field, status in after.items()}

        async def apply() -> None:
            await client.request("PATCH", repo.url, json={"security_and_analysis": payload})

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target="security_and_analysis",
            before=before,
            after=after,
            apply=apply,
            # Follow-up wave so PATCH /repos/{owner}/{repo} never races SettingsManager's PATCH.
            wave=WAVE_FOLLOW_UP,
        )

    async def _vulnerability_alerts_change(
        self, client: AsyncGitHubClient, repo: Repo, *, want: bool | None
    ) -> Change | None:
        if want is None:
            return None
        url = f"{repo.url}/vulnerability-alerts"
        response = await client.request_raw("GET", url)
        if response.status_code == HTTPStatus.NO_CONTENT:
            current = True
        elif response.status_code == HTTPStatus.NOT_FOUND:
            current = False
        else:
            raise GitHubError(response.status_code, response_data(response), response.headers)
        if current == want:
            return None

        async def apply() -> None:
            await client.request("PUT" if want else "DELETE", url)

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target="vulnerability_alerts",
            before=current,
            after=want,
            apply=apply,
        )

    async def _automated_security_fixes_change(
        self, client: AsyncGitHubClient, repo: Repo, *, want: bool | None
    ) -> Change | None:
        if want is None:
            return None
        url = f"{repo.url}/automated-security-fixes"
        data = await client.request("GET", url)
        current = bool(data["enabled"])
        if current == want:
            return None

        async def apply() -> None:
            await client.request("PUT" if want else "DELETE", url)

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target="automated_security_fixes",
            before=current,
            after=want,
            apply=apply,
            # Automated security fixes require vulnerability alerts to be enabled first.
            wave=WAVE_FOLLOW_UP,
        )

    async def _private_vulnerability_reporting_change(
        self, client: AsyncGitHubClient, repo: Repo, *, want: bool | None
    ) -> Change | None:
        if want is None:
            return None
        url = f"{repo.url}/private-vulnerability-reporting"
        try:
            data = await client.request("GET", url)
        except NotFoundError:
            current = False
        else:
            current = bool(data["enabled"])
        if current == want:
            return None

        async def apply() -> None:
            await client.request("PUT" if want else "DELETE", url)

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target="private_vulnerability_reporting",
            before=current,
            after=want,
            apply=apply,
        )
