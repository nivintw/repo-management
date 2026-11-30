# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository issue/PR labels."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from github import GithubObject

from repo_management.changes import Action, Change

if TYPE_CHECKING:
    from github.Label import Label as GhLabel
    from github.Repository import Repository

    from repo_management.config import Label, SharedConfig


class LabelsManager:
    """Reconcile listed labels; unlisted ones are deleted only under ``labels_mode: authoritative``.

    Labels match by name ignoring case, as GitHub does. ``absent: true`` deletes a listed label.
    """

    domain = "labels"

    def plan(self, repo: Repository, desired: SharedConfig) -> list[Change]:
        """Return changes to create, update, and delete labels to match the config."""
        if desired.labels is None:
            return []

        existing = {label.name.casefold(): label for label in repo.get_labels()}
        wanted = desired.labels
        changes: list[Change] = []

        for item in wanted:
            current = existing.get(item.name.casefold())
            if item.absent:
                if current is not None:
                    changes.append(self._delete(current))
            elif current is None:
                changes.append(self._create(repo, item))
            elif _label_differs(current, item):
                changes.append(self._update(current, item))

        if desired.labels_mode == "authoritative":
            listed = {item.name.casefold() for item in wanted}
            changes.extend(
                self._delete(label) for key, label in existing.items() if key not in listed
            )

        return changes

    def _create(self, repo: Repository, item: Label) -> Change:
        description = item.description if item.description is not None else GithubObject.NotSet

        def apply() -> None:
            repo.create_label(item.name, item.color, description=description)

        return Change(
            domain=self.domain,
            action=Action.CREATE,
            target=f"label:{item.name}",
            before=None,
            after=_summary(item.color, item.description),
            apply=apply,
        )

    def _update(self, current: GhLabel, item: Label) -> Change:
        description = item.description if item.description is not None else GithubObject.NotSet

        def apply() -> None:
            current.edit(item.name, item.color, description=description)

        # An unset description is unmanaged, so the after-state keeps the current value.
        after_description = (
            item.description if item.description is not None else current.description
        )
        before = _summary(current.color, current.description)
        after = _summary(item.color, after_description)
        if current.name != item.name:
            # A case-only rename would otherwise show identical before and after.
            before, after = {"name": current.name, **before}, {"name": item.name, **after}
        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target=f"label:{item.name}",
            before=before,
            after=after,
            apply=apply,
        )

    def _delete(self, label: GhLabel) -> Change:
        def apply() -> None:
            label.delete()

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target=f"label:{label.name}",
            before=_summary(label.color, label.description),
            after=None,
            apply=apply,
        )


def _label_differs(current: GhLabel, item: Label) -> bool:
    """Whether a label needs updating. An unset description is left unmanaged."""
    # Hex colors are case-insensitive, and GitHub returns the case a label was created with. A
    # name differing only by case is the same label, renamed to the configured case.
    if current.name != item.name or current.color.lower() != item.color:
        return True
    return item.description is not None and current.description != item.description


def _summary(color: str, description: str | None) -> dict[str, Any]:
    return {"color": color, "description": description}
