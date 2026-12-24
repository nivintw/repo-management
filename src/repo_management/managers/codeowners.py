# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for a repository's ``CODEOWNERS`` file.

Manages the single canonical ``.github/CODEOWNERS`` blob through the Contents API. A declared
``codeowners`` section is authoritative: the file is created/updated to exactly the rendered
entries, and an empty list (``codeowners: []``) is the authoritative "no owners" state, which
deletes the file if present. An unset section is unmanaged, consistent with every other
manager.
"""

import base64
from typing import TYPE_CHECKING

from repo_management.changes import Action, Change
from repo_management.client import NotFoundError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import CodeownersEntry, SharedConfig

_PATH = ".github/CODEOWNERS"
_DEFAULT_HEADER = "managed by nivintw/repo-management; use caution before editing manually"
_MESSAGE = "chore: Reconcile CODEOWNERS via repo-management"


class CodeownersManager:
    """Reconcile the ``.github/CODEOWNERS`` file to match the declared owners."""

    domain = "codeowners"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return at most one change to create, update, or delete CODEOWNERS."""
        if desired.codeowners is None:
            return []

        header = _DEFAULT_HEADER if desired.codeowners_header is None else desired.codeowners_header
        wanted = _render(desired.codeowners, header)
        current = await self._get(client, repo)

        if wanted is None:  # authoritative-absent (empty list)
            return [] if current is None else [self._delete(client, repo, current[1])]
        if current is None:
            return [self._create(client, repo, wanted)]
        text, sha = current
        if text == wanted:
            return []
        return [self._update(client, repo, wanted, sha)]

    async def _get(self, client: AsyncGitHubClient, repo: Repo) -> tuple[str, str] | None:
        try:
            data = await client.request_json("GET", f"{repo.url}/contents/{_PATH}")
        except NotFoundError:
            return None
        if isinstance(data, list):
            msg = f"expected {_PATH} to be a file, got a directory"
            raise TypeError(msg)
        if not isinstance(data, dict):
            msg = f"unexpected response for {_PATH}: {type(data).__name__}"
            raise TypeError(msg)
        raw = base64.b64decode(data["content"]).decode("utf-8")
        return raw, str(data["sha"])

    def _create(self, client: AsyncGitHubClient, repo: Repo, wanted: str) -> Change:
        encoded = base64.b64encode(wanted.encode("utf-8")).decode("ascii")

        async def apply() -> None:
            await client.request(
                "PUT",
                f"{repo.url}/contents/{_PATH}",
                json={"message": _MESSAGE, "content": encoded},
            )

        return Change(
            domain=self.domain,
            action=Action.CREATE,
            target=_PATH,
            before=None,
            after=wanted,
            apply=apply,
        )

    def _update(self, client: AsyncGitHubClient, repo: Repo, wanted: str, sha: str) -> Change:
        encoded = base64.b64encode(wanted.encode("utf-8")).decode("ascii")

        async def apply() -> None:
            await client.request(
                "PUT",
                f"{repo.url}/contents/{_PATH}",
                json={"message": _MESSAGE, "content": encoded, "sha": sha},
            )

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target=_PATH,
            before="<current CODEOWNERS>",
            after=wanted,
            apply=apply,
        )

    def _delete(self, client: AsyncGitHubClient, repo: Repo, sha: str) -> Change:
        async def apply() -> None:
            await client.request(
                "DELETE",
                f"{repo.url}/contents/{_PATH}",
                json={"message": _MESSAGE, "sha": sha},
            )

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target=_PATH,
            before=_PATH,
            after=None,
            apply=apply,
        )


def _render(entries: Sequence[CodeownersEntry], header: str) -> str | None:
    """Render entries to a CODEOWNERS file body, or ``None`` for an authoritative-empty set."""
    if not entries:
        return None
    header_lines = [f"# {line}" for line in (header.splitlines() or [""])]
    lines = [*header_lines, *(f"{entry.pattern} {' '.join(entry.owners)}" for entry in entries)]
    return "\n".join(lines) + "\n"
