# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository Actions secrets.

Secret values are write-only in the GitHub API, so an existing secret's value cannot be read
back to diff it. Consequences:

- A secret **not yet on the repo** is created.
- A secret that **already exists** is left untouched by default — since we can't tell whether
  its value is current, re-writing it on every apply is pure churn.
- A secret marked ``absent: true`` is deleted if it exists. An unlisted secret is never
  touched: management is per item, not per section.

When an *existing* secret is nonetheless re-pushed — via ``force``, or via a source-timestamp
comparison — is decided by :class:`~repo_management.managers._secret_variable.SecretsPolicy`.
Values are never shown in plans; ``Repository.create_secret`` performs the libsodium encryption.

The diff logic itself lives in :mod:`repo_management.managers._secret_variable`, shared with the
environments manager's per-environment secrets, which get the same ``SecretsPolicy``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from repo_management.managers._secret_variable import SecretsPolicy, plan_secrets

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from github.Repository import Repository

    from repo_management.changes import Change
    from repo_management.config import SharedConfig


class SecretsManager:
    """Reconcile listed Actions secrets: create, (optionally) re-push, or delete if ``absent``."""

    domain = "secrets"

    def __init__(
        self, *, force: bool = False, source_secrets: Mapping[str, datetime] | None = None
    ) -> None:
        """Build the manager; see :class:`SecretsPolicy` for what these knobs do."""
        self._policy = SecretsPolicy(force=force, source_secrets=source_secrets)

    def plan(self, repo: Repository, desired: SharedConfig) -> list[Change]:
        """Return redacted changes to create, optionally re-push, and delete secrets."""
        return plan_secrets(repo, desired.secrets or [], domain=self.domain, policy=self._policy)
