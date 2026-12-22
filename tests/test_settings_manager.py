# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the settings manager."""

from __future__ import annotations

import typing

from conftest import FakeGitHub, make_repo, make_repo_payload

from repo_management.changes import WAVE_ARCHIVE, Action
from repo_management.client import Repo
from repo_management.config import Settings, SharedConfig
from repo_management.managers.settings import _SPECIAL_FIELDS, SettingsManager


def _sample_value(annotation: object) -> object:
    for arg in typing.get_args(annotation):
        if typing.get_origin(arg) is typing.Literal:
            return typing.get_args(arg)[0]
    if annotation == (list[str] | None):
        return ["changed"]
    if annotation == (bool | None):
        return True
    return "changed"


async def test_no_settings_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without a settings section yields no changes."""
    assert await SettingsManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []


async def test_changed_field_produces_update(fake_gh: FakeGitHub) -> None:
    """A differing scalar field yields one batched settings change PATCHing the repo."""
    fake_gh.on("PATCH", "/repos/org/repo", {})
    repo = make_repo(description="old")
    desired = SharedConfig(settings=Settings(description="new"))

    changes = await SettingsManager().plan(fake_gh.client, repo, desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.UPDATE
    assert change.target == "settings"
    assert change.before == {"description": "old"}
    assert change.after == {"description": "new"}
    await change.apply()
    assert fake_gh.calls_to("PATCH", "/repos/org/repo")[0].json_body == {"description": "new"}


async def test_matching_field_is_skipped(fake_gh: FakeGitHub) -> None:
    """A field already at the desired value produces no change."""
    repo = make_repo(has_issues=True)
    desired = SharedConfig(settings=Settings(has_issues=True))
    assert await SettingsManager().plan(fake_gh.client, repo, desired) == []


async def test_unset_field_is_unmanaged(fake_gh: FakeGitHub) -> None:
    """Fields left None in config are ignored even if the repo differs."""
    repo = make_repo(description="anything", private=True)
    desired = SharedConfig(settings=Settings(private=True))
    assert await SettingsManager().plan(fake_gh.client, repo, desired) == []


async def test_topics_change_uses_repo_payload_without_extra_get(fake_gh: FakeGitHub) -> None:
    """Topics are diffed straight from GET /repos/{owner}/{repo} without an extra GET /topics."""
    fake_gh.on("PUT", "/repos/org/repo/topics", {})
    repo = make_repo(topics=["b", "a"])
    desired = SharedConfig(settings=Settings(topics=["a", "b", "c"]))

    changes = await SettingsManager().plan(fake_gh.client, repo, desired)

    assert len(changes) == 1
    assert changes[0].target == "topics"
    assert fake_gh.calls == []  # zero extra GETs during plan!
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", "/repos/org/repo/topics")[0].json_body == {
        "names": ["a", "b", "c"]
    }


async def test_topics_unchanged_when_same_set(fake_gh: FakeGitHub) -> None:
    """Topics differing only by order produce no change."""
    repo = make_repo(topics=["b", "a"])
    desired = SharedConfig(settings=Settings(topics=["a", "b"]))
    assert await SettingsManager().plan(fake_gh.client, repo, desired) == []


async def test_every_settings_field_produces_a_change(fake_gh: FakeGitHub) -> None:
    """Every Settings field must be diffed somewhere."""
    values: dict[str, object] = {
        name: _sample_value(field.annotation)
        for name, field in Settings.model_fields.items()
        if name != "visibility"
    }
    raw_unset = dict.fromkeys(set(values) - _SPECIAL_FIELDS)
    payload = {**make_repo_payload(size=10, topics=[]), **raw_unset}
    repo = Repo.from_api(payload)
    changes = await SettingsManager().plan(
        fake_gh.client, repo, SharedConfig(settings=Settings.model_validate(values))
    )

    managed: set[str] = set()
    for change in changes:
        if change.target == "topics":
            managed.add("topics")
        elif change.target == "archived":
            managed.add("archived")
            assert change.wave == WAVE_ARCHIVE
        else:
            assert isinstance(change.after, dict)
            managed.update(str(key) for key in change.after)
    assert managed == set(Settings.model_fields) - {"visibility"}

    vis_repo = make_repo(visibility="public")
    visibility_changes = await SettingsManager().plan(
        fake_gh.client, vis_repo, SharedConfig(settings=Settings(visibility="internal"))
    )
    assert len(visibility_changes) == 1
    assert visibility_changes[0].after == {"visibility": "internal"}


async def test_paired_title_backfilled_when_only_message_differs(fake_gh: FakeGitHub) -> None:
    """GitHub requires *_title in the same PATCH whenever its *_message pair is present."""
    fake_gh.on("PATCH", "/repos/org/repo", {})
    repo = make_repo(
        squash_merge_commit_title="PR_TITLE", squash_merge_commit_message="COMMIT_MESSAGES"
    )
    desired = SharedConfig(
        settings=Settings(squash_merge_commit_title="PR_TITLE", squash_merge_commit_message="BLANK")
    )

    changes = await SettingsManager().plan(fake_gh.client, repo, desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.after == {"squash_merge_commit_message": "BLANK"}
    await change.apply()
    assert fake_gh.calls_to("PATCH", "/repos/org/repo")[0].json_body == {
        "squash_merge_commit_message": "BLANK",
        "squash_merge_commit_title": "PR_TITLE",
    }


async def test_multiple_fields(fake_gh: FakeGitHub) -> None:
    """Several differing scalar fields batch into one settings change; topics is separate."""
    fake_gh.on("PATCH", "/repos/org/repo", {})
    repo = make_repo(description="old", has_wiki=False, topics=[])
    desired = SharedConfig(settings=Settings(description="new", has_wiki=True, topics=["x"]))

    changes = await SettingsManager().plan(fake_gh.client, repo, desired)

    assert {c.target for c in changes} == {"settings", "topics"}
    settings_change = next(c for c in changes if c.target == "settings")
    assert settings_change.after == {"description": "new", "has_wiki": True}
    await settings_change.apply()
    assert fake_gh.calls_to("PATCH", "/repos/org/repo")[0].json_body == {
        "description": "new",
        "has_wiki": True,
    }


async def test_archiving_is_split_into_final_wave(fake_gh: FakeGitHub) -> None:
    """Setting archived: true alongside other edits splits archive into WAVE_ARCHIVE."""
    fake_gh.on("PATCH", "/repos/org/repo", {})
    repo = make_repo(description="old", archived=False)
    desired = SharedConfig(settings=Settings(description="new", archived=True))

    changes = await SettingsManager().plan(fake_gh.client, repo, desired)

    assert [(c.target, c.wave) for c in changes] == [("settings", 0), ("archived", WAVE_ARCHIVE)]
    for change in changes:
        await change.apply()
    bodies = [c.json_body for c in fake_gh.calls_to("PATCH", "/repos/org/repo")]
    assert bodies == [{"description": "new"}, {"archived": True}]


async def test_empty_repo_skips_default_branch_patch(fake_gh: FakeGitHub) -> None:
    """A genuinely empty repo (size == 0, no branches) skips default_branch PATCH."""
    fake_gh.on("GET", "/repos/org/repo/branches", [])
    repo = make_repo(size=0, default_branch="master")
    desired = SharedConfig(settings=Settings(default_branch="main"))
    assert await SettingsManager().plan(fake_gh.client, repo, desired) == []


async def test_tiny_non_empty_repo_still_patches_default_branch(fake_gh: FakeGitHub) -> None:
    """A small non-empty repo (size == 0 KB, >=1 branch) still converges default_branch."""
    fake_gh.on("GET", "/repos/org/repo/branches", [{"name": "master"}])
    fake_gh.on("PATCH", "/repos/org/repo", {})
    repo = make_repo(size=0, default_branch="master")
    desired = SharedConfig(settings=Settings(default_branch="main"))

    changes = await SettingsManager().plan(fake_gh.client, repo, desired)
    assert len(changes) == 1
    assert changes[0].after == {"default_branch": "main"}


async def test_topics_falls_back_to_get_topics_when_omitted_from_repo_payload(
    fake_gh: FakeGitHub,
) -> None:
    """If a partial repo payload omits 'topics', SettingsManager fetches GET /topics."""
    payload = make_repo_payload("org/repo")
    payload.pop("topics", None)
    repo = Repo.from_api(payload)
    fake_gh.on("GET", "/repos/org/repo/topics", {"names": ["python"]})

    assert (
        await SettingsManager().plan(
            fake_gh.client, repo, SharedConfig(settings=Settings(topics=["python"]))
        )
        == []
    )
    assert len(fake_gh.calls_to("GET", "/repos/org/repo/topics")) == 1


async def test_unarchiving_is_split_into_first_wave(fake_gh: FakeGitHub) -> None:
    """Setting archived: false on an archived repo puts unarchive in WAVE_UNARCHIVE."""
    fake_gh.on("PATCH", "/repos/org/repo", {})
    repo = make_repo(description="old", archived=True)
    desired = SharedConfig(settings=Settings(description="new", archived=False))

    changes = await SettingsManager().plan(fake_gh.client, repo, desired)

    assert [(c.target, c.wave) for c in changes] == [("archived", -1), ("settings", 0)]
