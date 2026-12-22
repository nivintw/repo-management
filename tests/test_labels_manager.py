# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the LabelsManager."""

from __future__ import annotations

import pytest
from conftest import FakeGitHub, make_repo

from repo_management.changes import Action
from repo_management.config import Label, SharedConfig
from repo_management.managers.labels import LabelsManager


def _label(name: str, color: str, description: str | None = None) -> dict[str, object]:
    return {"name": name, "color": color, "description": description}


async def test_no_labels_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without a labels section yields no changes."""
    assert await LabelsManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []


async def test_new_label_creates_change(fake_gh: FakeGitHub) -> None:
    """A label in config not present on repo yields one CREATE change."""
    fake_gh.on("GET", "/repos/org/repo/labels", [])
    fake_gh.on("POST", "/repos/org/repo/labels", {}, status=201)
    desired = SharedConfig(
        labels=[Label(name="bug", color="d73a49", description="Something is broken")],
    )

    changes = await LabelsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "label:bug"
    assert change.before is None
    assert change.after == {"color": "d73a49", "description": "Something is broken"}
    await change.apply()
    assert fake_gh.calls_to("POST", "/repos/org/repo/labels")[0].json_body == {
        "name": "bug",
        "color": "d73a49",
        "description": "Something is broken",
    }


async def test_new_label_without_description(fake_gh: FakeGitHub) -> None:
    """Create with description None omits description from the JSON payload."""
    fake_gh.on("GET", "/repos/org/repo/labels", [])
    fake_gh.on("POST", "/repos/org/repo/labels", {}, status=201)
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49")])

    changes = await LabelsManager().plan(fake_gh.client, make_repo(), desired)

    await changes[0].apply()
    assert fake_gh.calls_to("POST", "/repos/org/repo/labels")[0].json_body == {
        "name": "bug",
        "color": "d73a49",
    }


async def test_existing_label_updates_change(fake_gh: FakeGitHub) -> None:
    """An existing label whose color or description differs yields one UPDATE change."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("bug", "ffffff", "old")])
    fake_gh.on("PATCH", "/repos/org/repo/labels/bug", {})
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49", description="new")])

    changes = await LabelsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.UPDATE
    assert change.before == {"color": "ffffff", "description": "old"}
    assert change.after == {"color": "d73a49", "description": "new"}
    await change.apply()
    assert fake_gh.calls_to("PATCH", "/repos/org/repo/labels/bug")[0].json_body == {
        "new_name": "bug",
        "color": "d73a49",
        "description": "new",
    }


async def test_existing_label_matches_exactly(fake_gh: FakeGitHub) -> None:
    """An existing label that matches exactly yields no change."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("bug", "d73a49", "same")])
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49", description="same")])
    assert await LabelsManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_authoritative_mode_deletes_unlisted_label(fake_gh: FakeGitHub) -> None:
    """Under labels_mode: authoritative an unlisted label is deleted."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("stale", "d73a49")])
    fake_gh.on("DELETE", "/repos/org/repo/labels/stale", None, status=204)
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49")], labels_mode="authoritative")

    changes = await LabelsManager().plan(fake_gh.client, make_repo(), desired)

    assert {c.target: c.action for c in changes} == {
        "label:bug": Action.CREATE,
        "label:stale": Action.DELETE,
    }
    delete = next(c for c in changes if c.action is Action.DELETE)
    await delete.apply()
    assert len(fake_gh.calls_to("DELETE", "/repos/org/repo/labels/stale")) == 1


async def test_unset_description_is_unmanaged(fake_gh: FakeGitHub) -> None:
    """Omitting description must not perpetually diff a label that has one."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("bug", "d73a49", "GitHub's default text")])
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49")])
    assert await LabelsManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_unset_description_preserved_when_color_changes(fake_gh: FakeGitHub) -> None:
    """When only color changes, unmanaged description is omitted from PATCH and shown as-is."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("bug", "ffffff", "keep me")])
    fake_gh.on("PATCH", "/repos/org/repo/labels/bug", {})
    desired = SharedConfig(labels=[Label(name="bug", color="d73a49")])

    changes = await LabelsManager().plan(fake_gh.client, make_repo(), desired)

    assert changes[0].after == {"color": "d73a49", "description": "keep me"}
    await changes[0].apply()
    assert fake_gh.calls_to("PATCH", "/repos/org/repo/labels/bug")[0].json_body == {
        "new_name": "bug",
        "color": "d73a49",
    }


async def test_color_normalized_no_phantom_diff(fake_gh: FakeGitHub) -> None:
    """Uppercase/#-prefixed config color matches GitHub's lowercased color."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("bug", "ff0000")])
    desired = SharedConfig(labels=[Label(name="bug", color="#FF0000")])
    assert await LabelsManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_color_differing_only_by_case_is_in_sync(fake_gh: FakeGitHub) -> None:
    """Hex colors are compared case-insensitively."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("bug", "8B4513", "d")])
    desired = SharedConfig(labels=[Label(name="bug", color="8B4513", description="d")])
    assert await LabelsManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_unlisted_label_is_left_alone(fake_gh: FakeGitHub) -> None:
    """By default an unlisted label is never touched."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("tool-added", "ffffff")])
    changes = await LabelsManager().plan(
        fake_gh.client, make_repo(), SharedConfig(labels=[Label(name="bug", color="d73a49")])
    )
    assert [(c.action, c.target) for c in changes] == [(Action.CREATE, "label:bug")]


async def test_absent_label_is_deleted_matching_case_insensitively(fake_gh: FakeGitHub) -> None:
    """absent: true deletes the label matched case-insensitively."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("WontFix", "ffffff")])
    fake_gh.on("DELETE", "/repos/org/repo/labels/WontFix", None, status=204)

    changes = await LabelsManager().plan(
        fake_gh.client, make_repo(), SharedConfig(labels=[Label(name="wontfix", absent=True)])
    )

    assert [(c.action, c.target) for c in changes] == [(Action.DELETE, "label:WontFix")]
    await changes[0].apply()
    assert len(fake_gh.calls_to("DELETE", "/repos/org/repo/labels/WontFix")) == 1


async def test_absent_label_that_does_not_exist_is_a_noop(fake_gh: FakeGitHub) -> None:
    """Nothing to delete means no change."""
    fake_gh.on("GET", "/repos/org/repo/labels", [])
    assert (
        await LabelsManager().plan(
            fake_gh.client, make_repo(), SharedConfig(labels=[Label(name="gone", absent=True)])
        )
        == []
    )


async def test_label_differing_only_by_case_is_renamed(fake_gh: FakeGitHub) -> None:
    """A case change is an update against the live URL-encoded label name."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("Bug", "d73a49")])
    fake_gh.on("PATCH", "/repos/org/repo/labels/Bug", {})

    changes = await LabelsManager().plan(
        fake_gh.client, make_repo(), SharedConfig(labels=[Label(name="bug", color="d73a49")])
    )

    assert [(c.action, c.target) for c in changes] == [(Action.UPDATE, "label:bug")]
    assert changes[0].before == {"name": "Bug", "color": "d73a49", "description": None}
    assert changes[0].after == {"name": "bug", "color": "d73a49", "description": None}
    await changes[0].apply()
    assert fake_gh.calls_to("PATCH", "/repos/org/repo/labels/Bug")[0].json_body == {
        "new_name": "bug",
        "color": "d73a49",
    }


async def test_authoritative_mode_keeps_a_label_differing_only_by_case(
    fake_gh: FakeGitHub,
) -> None:
    """A case-only difference is renamed, never also deleted as unlisted."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("Bug", "d73a49")])

    changes = await LabelsManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(labels=[Label(name="bug", color="d73a49")], labels_mode="authoritative"),
    )

    assert [(c.action, c.target) for c in changes] == [(Action.UPDATE, "label:bug")]


async def test_authoritative_mode_deletes_an_absent_label_once(fake_gh: FakeGitHub) -> None:
    """An absent label counts as listed, so authoritative mode doesn't delete it twice."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("old", "ffffff")])

    changes = await LabelsManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(labels=[Label(name="old", absent=True)], labels_mode="authoritative"),
    )

    assert [(c.action, c.target) for c in changes] == [(Action.DELETE, "label:old")]


def test_absent_label_ignores_an_invalid_color() -> None:
    """An absent label's other fields are dropped before validation, with a warning."""
    with pytest.warns(UserWarning, match=r"\['color'\] is ignored"):
        label = Label.model_validate({"name": "x", "absent": True, "color": 123})
    assert label.absent


async def test_authoritative_delete_of_dotdot_label_cannot_traverse_to_repo_delete(
    fake_gh: FakeGitHub,
) -> None:
    """A live label named '..' is encoded as '%2E%2E' and never traverses to DELETE /repos/o/r."""
    fake_gh.on("GET", "/repos/org/repo/labels", [_label("..", "ffffff")])
    # httpx preserves %2E%2E on the wire without normalizing it up a segment; URL.path decodes it
    # back to /repos/org/repo/labels/.. rather than traversing to /repos/org/repo.
    fake_gh.on("DELETE", "/repos/org/repo/labels/..", None, status=204)

    changes = await LabelsManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(labels=[], labels_mode="authoritative"),
    )

    assert len(changes) == 1
    await changes[0].apply()
    assert fake_gh.calls_to("DELETE", "/repos/org/repo") == []
    assert len(fake_gh.calls_to("DELETE", "/repos/org/repo/labels/..")) == 1
