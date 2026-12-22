# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository Actions variables."""

from __future__ import annotations

from typing import TYPE_CHECKING

from repo_management.managers._secret_variable import SecretVariableScope, plan_variables

if TYPE_CHECKING:
    from repo_management.changes import Change
    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import SharedConfig


class VariablesManager:
    """Reconcile listed Actions variables; unlisted variables are left untouched."""

    domain = "variables"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return changes to create, update, or delete (if ``absent``) the listed variables."""
        scope = SecretVariableScope(client, f"{repo.url}/actions/variables", self.domain)
        return await plan_variables(scope, desired.variables or [])
