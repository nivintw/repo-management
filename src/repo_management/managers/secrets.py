# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository Actions secrets."""

from __future__ import annotations

from typing import TYPE_CHECKING

from repo_management.managers._secret_variable import (
    SecretsPolicy,
    SecretVariableScope,
    plan_secrets,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from repo_management.changes import Change
    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import SharedConfig


class SecretsManager:
    """Reconcile listed Actions secrets: create, (optionally) re-push, or delete if ``absent``."""

    domain = "secrets"

    def __init__(
        self, *, force: bool = False, source_secrets: Mapping[str, datetime] | None = None
    ) -> None:
        """Build the manager; see :class:`SecretsPolicy` for what these knobs do."""
        self._policy = SecretsPolicy(force=force, source_secrets=source_secrets)

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return redacted changes to create, optionally re-push, and delete secrets."""
        wanted = desired.secrets or []
        if not wanted:
            return []
        # Uses client.list_repo_secrets so the source repo reuses the list already fetched by
        # source_secret_timestamps instead of issuing a second GET /actions/secrets.
        live = await client.list_repo_secrets(repo.full_name)
        scope = SecretVariableScope(client, f"{repo.url}/actions/secrets", self.domain)
        return await plan_secrets(scope, wanted, policy=self._policy, live_secrets=live)
