# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository Actions variables.

Unlike secrets, variable values are readable, so an existing variable's value can be
diffed: it is updated only when the desired value actually differs. Management is per item: a
variable marked ``absent: true`` is deleted if it exists, and an unlisted one is never touched.
Values are not sensitive and are shown in plain text in plans.

The diff logic itself lives in :mod:`repo_management.managers._secret_variable`, shared with
the environments manager's per-environment variables.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from repo_management.managers._secret_variable import plan_variables

if TYPE_CHECKING:
    from github.Repository import Repository

    from repo_management.changes import Change
    from repo_management.config import SharedConfig


class VariablesManager:
    """Reconcile listed Actions variables; unlisted variables are left untouched."""

    domain = "variables"

    def plan(self, repo: Repository, desired: SharedConfig) -> list[Change]:
        """Return changes to create, update, or delete (if ``absent``) the listed variables."""
        return plan_variables(repo, desired.variables or [], domain=self.domain)
