# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the LabelsManager."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from conftest import make_label
from github import GithubObject

from repo_management.changes import Action
from repo_management.config import Label, SharedConfig
from repo_management.managers.labels import LabelsManager


def test_no_labels_is_noop(repo: MagicMock) -> None:
    """A repo config without a labels section yields no changes."""
    desired = SharedConfig()
    assert LabelsManager().plan(repo, desired) == []


def test_new_label_creates_change(repo: MagicMock) -> None:
    """A label in config not present on repo yields one CREATE change."""
    desired = SharedConfig(
        labels=[Label(name="bug", color="d73a49", description="Something is broken")],
    )
    repo.get_labels.return_value = []

    changes = LabelsManager().plan(repo, desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "label:bug"
    assert change.before is None
    assert change.after == {"color": "d73a49", "description": "Something is broken"}
    change.apply()
    repo.create_label.assert_called_once_with("bug", "d73a49", description="Something is broken")


def test_new_label_without_description(repo: MagicMock) -> None:
    """Create with description None passes NotSet so the field is left unset."""
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49")])
    repo.get_labels.return_value = []

    changes = LabelsManager().plan(repo, desired)

    changes[0].apply()
    repo.create_label.assert_called_once_with("bug", "d73a49", description=GithubObject.NotSet)


def test_existing_label_updates_change(repo: MagicMock) -> None:
    """An existing label whose color or description differs yields one UPDATE change."""
    existing = make_label(name="bug", color="ffffff", description="old")
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49", description="new")])
    repo.get_labels.return_value = [existing]

    changes = LabelsManager().plan(repo, desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.UPDATE
    assert change.before == {"color": "ffffff", "description": "old"}
    assert change.after == {"color": "d73a49", "description": "new"}
    change.apply()
    existing.edit.assert_called_once_with("bug", "d73a49", description="new")


def test_existing_label_matches_exactly(repo: MagicMock) -> None:
    """An existing label that matches exactly yields no change."""
    existing = make_label(name="bug", color="d73a49", description="same")
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49", description="same")])
    repo.get_labels.return_value = [existing]

    assert LabelsManager().plan(repo, desired) == []


def test_authoritative_mode_deletes_unlisted_label(repo: MagicMock) -> None:
    """Under ``labels_mode: authoritative`` a label the section doesn't list is deleted."""
    existing = make_label(name="stale", color="d73a49", description=None)
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49")], labels_mode="authoritative")
    repo.get_labels.return_value = [existing]

    changes = LabelsManager().plan(repo, desired)

    # One CREATE for "bug" and one DELETE for the unlisted "stale".
    actions = {change.target: change.action for change in changes}
    assert actions == {"label:bug": Action.CREATE, "label:stale": Action.DELETE}
    delete = next(change for change in changes if change.action is Action.DELETE)
    delete.apply()
    existing.delete.assert_called_once_with()


def test_unset_description_is_unmanaged(repo: MagicMock) -> None:
    """Regression: omitting description must not perpetually diff a label that has one."""
    existing = make_label(name="bug", color="d73a49", description="GitHub's default text")
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49")])
    repo.get_labels.return_value = [existing]

    assert LabelsManager().plan(repo, desired) == []


def test_unset_description_preserved_when_color_changes(repo: MagicMock) -> None:
    """When only color changes, the unmanaged description is preserved (NotSet) and shown as-is."""
    existing = make_label(name="bug", color="ffffff", description="keep me")
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49")])
    repo.get_labels.return_value = [existing]

    changes = LabelsManager().plan(repo, desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.after == {"color": "d73a49", "description": "keep me"}
    change.apply()
    existing.edit.assert_called_once_with("bug", "d73a49", description=GithubObject.NotSet)


def test_color_normalized_no_phantom_diff(repo: MagicMock) -> None:
    """Regression: an uppercase/#-prefixed config color matches GitHub's lowercased color."""
    existing = make_label(name="bug", color="ff0000", description=None)
    desired = SharedConfig(labels=[Label(name="bug", color="#FF0000")])
    repo.get_labels.return_value = [existing]

    assert LabelsManager().plan(repo, desired) == []


def test_color_differing_only_by_case_is_in_sync(repo: MagicMock) -> None:
    """Hex colors are case-insensitive, and GitHub returns the case a label was created with."""
    repo.get_labels.return_value = [make_label(name="bug", color="8B4513", description="d")]
    desired = SharedConfig(labels=[Label(name="bug", color="8B4513", description="d")])

    assert LabelsManager().plan(repo, desired) == []


def test_unlisted_label_is_left_alone(repo: MagicMock) -> None:
    """By default a label the section doesn't list, such as one a tool added, is never touched."""
    repo.get_labels.return_value = [make_label(name="tool-added", color="ffffff", description=None)]

    changes = LabelsManager().plan(repo, SharedConfig(labels=[Label(name="bug", color="d73a49")]))

    assert [(change.action, change.target) for change in changes] == [(Action.CREATE, "label:bug")]


def test_absent_label_is_deleted_matching_case_insensitively(repo: MagicMock) -> None:
    """``absent: true`` deletes the label, whose live name may differ in case."""
    existing = make_label(name="WontFix", color="ffffff", description=None)
    repo.get_labels.return_value = [existing]

    changes = LabelsManager().plan(repo, SharedConfig(labels=[Label(name="wontfix", absent=True)]))

    assert [(change.action, change.target) for change in changes] == [
        (Action.DELETE, "label:WontFix")
    ]
    changes[0].apply()
    existing.delete.assert_called_once_with()


def test_absent_label_that_does_not_exist_is_a_noop(repo: MagicMock) -> None:
    """Nothing to delete means no change."""
    repo.get_labels.return_value = []

    assert LabelsManager().plan(repo, SharedConfig(labels=[Label(name="gone", absent=True)])) == []


def test_label_differing_only_by_case_is_renamed(repo: MagicMock) -> None:
    """GitHub matches label names ignoring case, so a case change is an update, not a create."""
    existing = make_label(name="Bug", color="d73a49", description=None)
    repo.get_labels.return_value = [existing]

    changes = LabelsManager().plan(repo, SharedConfig(labels=[Label(name="bug", color="d73a49")]))

    assert [(change.action, change.target) for change in changes] == [(Action.UPDATE, "label:bug")]
    assert changes[0].before == {"name": "Bug", "color": "d73a49", "description": None}
    assert changes[0].after == {"name": "bug", "color": "d73a49", "description": None}
    changes[0].apply()
    existing.edit.assert_called_once_with("bug", "d73a49", description=GithubObject.NotSet)


def test_authoritative_mode_keeps_a_label_differing_only_by_case(repo: MagicMock) -> None:
    """A case-only difference is the same label: renamed, never also deleted as unlisted."""
    repo.get_labels.return_value = [make_label(name="Bug", color="d73a49", description=None)]

    changes = LabelsManager().plan(
        repo, SharedConfig(labels=[Label(name="bug", color="d73a49")], labels_mode="authoritative")
    )

    assert [(change.action, change.target) for change in changes] == [(Action.UPDATE, "label:bug")]


def test_authoritative_mode_deletes_an_absent_label_once(repo: MagicMock) -> None:
    """An absent label counts as listed, so authoritative mode doesn't delete it twice."""
    repo.get_labels.return_value = [make_label(name="old", color="ffffff", description=None)]

    changes = LabelsManager().plan(
        repo, SharedConfig(labels=[Label(name="old", absent=True)], labels_mode="authoritative")
    )

    assert [(change.action, change.target) for change in changes] == [(Action.DELETE, "label:old")]


def test_absent_label_ignores_an_invalid_color() -> None:
    """An absent label's other fields are dropped before validation, with a warning."""
    with pytest.warns(UserWarning, match=r"\['color'\] is ignored"):
        label = Label.model_validate({"name": "x", "absent": True, "color": 123})

    assert label.absent
