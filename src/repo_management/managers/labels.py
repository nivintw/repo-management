# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository issue/PR labels."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from repo_management.changes import Action, Change
from repo_management.client import encode_path_segment

if TYPE_CHECKING:
    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import Label, SharedConfig


class LabelsManager:
    """Reconcile listed labels; unlisted ones are deleted only under ``labels_mode: authoritative``.

    Labels match by name ignoring case, as GitHub does. ``absent: true`` deletes a listed label.
    """

    domain = "labels"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return changes to create, update, and delete labels to match the config."""
        if desired.labels is None:
            return []

        live = await client.paginate(f"{repo.url}/labels")
        existing = {str(label["name"]).casefold(): label for label in live}
        wanted = desired.labels
        changes: list[Change] = []

        for item in wanted:
            current = existing.get(item.name.casefold())
            if item.absent:
                if current is not None:
                    changes.append(self._delete(client, repo, current))
            elif current is None:
                changes.append(self._create(client, repo, item))
            elif _label_differs(current, item):
                changes.append(self._update(client, repo, current, item))

        if desired.labels_mode == "authoritative":
            listed = {item.name.casefold() for item in wanted}
            changes.extend(
                self._delete(client, repo, label)
                for key, label in existing.items()
                if key not in listed
            )

        return changes

    def _create(self, client: AsyncGitHubClient, repo: Repo, item: Label) -> Change:
        body: dict[str, Any] = {"name": item.name, "color": item.color}
        if item.description is not None:
            body["description"] = item.description

        async def apply() -> None:
            await client.request("POST", f"{repo.url}/labels", json=body)

        return Change(
            domain=self.domain,
            action=Action.CREATE,
            target=f"label:{item.name}",
            before=None,
            after=_summary(item.color, item.description),
            apply=apply,
        )

    def _update(
        self, client: AsyncGitHubClient, repo: Repo, current: dict[str, Any], item: Label
    ) -> Change:
        current_name = str(current["name"])
        current_color = str(current["color"])
        current_description = current.get("description")
        body: dict[str, Any] = {"new_name": item.name, "color": item.color}
        if item.description is not None:
            body["description"] = item.description
        url = f"{repo.url}/labels/{encode_path_segment(current_name)}"

        async def apply() -> None:
            await client.request("PATCH", url, json=body)

        # An unset description is unmanaged, so the after-state keeps the current value.
        after_description = (
            item.description if item.description is not None else current_description
        )
        before = _summary(current_color, current_description)
        after = _summary(item.color, after_description)
        if current_name != item.name:
            # A case-only rename would otherwise show identical before and after.
            before, after = {"name": current_name, **before}, {"name": item.name, **after}
        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target=f"label:{item.name}",
            before=before,
            after=after,
            apply=apply,
        )

    def _delete(self, client: AsyncGitHubClient, repo: Repo, label: dict[str, Any]) -> Change:
        name = str(label["name"])
        url = f"{repo.url}/labels/{encode_path_segment(name)}"

        async def apply() -> None:
            await client.request("DELETE", url)

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target=f"label:{name}",
            before=_summary(str(label["color"]), label.get("description")),
            after=None,
            apply=apply,
        )


def _label_differs(current: dict[str, Any], item: Label) -> bool:
    """Whether a label needs updating. An unset description is left unmanaged."""
    if str(current["name"]) != item.name or str(current["color"]).lower() != item.color:
        return True
    return item.description is not None and current.get("description") != item.description


def _summary(color: str, description: str | None) -> dict[str, Any]:
    return {"color": color, "description": description}
