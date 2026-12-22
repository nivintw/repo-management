# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the CODEOWNERS manager."""

from __future__ import annotations

import base64

import pytest
from conftest import FakeGitHub, make_repo

from repo_management.changes import Action
from repo_management.client import GitHubError
from repo_management.config import CodeownersEntry, SharedConfig
from repo_management.managers.codeowners import _PATH, CodeownersManager

_HEADER = "# managed by nivintw/repo-management; use caution before editing manually"
_URL = f"/repos/org/repo/contents/{_PATH}"


def _content_payload(text: str, sha: str = "abc123") -> dict[str, object]:
    return {"content": base64.b64encode(text.encode("utf-8")).decode("ascii"), "sha": sha}


async def test_no_codeowners_is_noop(fake_gh: FakeGitHub) -> None:
    """A config without a codeowners section yields no changes."""
    assert await CodeownersManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []
    assert fake_gh.calls == []


async def test_absent_file_is_created(fake_gh: FakeGitHub) -> None:
    """Declared entries with no live file yield a CREATE via the Contents API."""
    fake_gh.on("PUT", _URL, {}, status=201)
    desired = SharedConfig(codeowners=[CodeownersEntry(pattern="*", owners=["@a", "@b"])])

    changes = await CodeownersManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == _PATH
    assert change.after == f"{_HEADER}\n* @a @b\n"
    await change.apply()
    sent = fake_gh.calls_to("PUT", _URL)[0].json_body
    assert base64.b64decode(sent["content"]).decode("utf-8") == f"{_HEADER}\n* @a @b\n"
    assert "sha" not in sent


async def test_custom_header_is_rendered(fake_gh: FakeGitHub) -> None:
    """A configured codeowners_header replaces the default."""
    desired = SharedConfig(
        codeowners=[CodeownersEntry(pattern="*", owners=["@a"])],
        codeowners_header="owned by platform-team; edit via config",
    )
    changes = await CodeownersManager().plan(fake_gh.client, make_repo(), desired)
    assert changes[0].after == "# owned by platform-team; edit via config\n* @a\n"


async def test_custom_header_change_updates_existing_file(fake_gh: FakeGitHub) -> None:
    """Changing only the header is drift that yields an UPDATE."""
    fake_gh.on("GET", _URL, _content_payload(f"{_HEADER}\n* @a\n", sha="sha-h"))
    fake_gh.on("PUT", _URL, {})
    desired = SharedConfig(
        codeowners=[CodeownersEntry(pattern="*", owners=["@a"])],
        codeowners_header="new header text",
    )

    changes = await CodeownersManager().plan(fake_gh.client, make_repo(), desired)

    assert changes[0].action is Action.UPDATE
    await changes[0].apply()
    sent = fake_gh.calls_to("PUT", _URL)[0].json_body
    assert base64.b64decode(sent["content"]).decode("utf-8") == "# new header text\n* @a\n"
    assert sent["sha"] == "sha-h"


async def test_empty_string_header_is_honored_not_defaulted(fake_gh: FakeGitHub) -> None:
    """An explicit empty header renders a bare '#' line."""
    desired = SharedConfig(
        codeowners=[CodeownersEntry(pattern="*", owners=["@a"])],
        codeowners_header="",
    )
    changes = await CodeownersManager().plan(fake_gh.client, make_repo(), desired)
    assert changes[0].after == "# \n* @a\n"


async def test_multiline_header_prefixes_every_line(fake_gh: FakeGitHub) -> None:
    """A multi-line header prefixes every line with '# '."""
    desired = SharedConfig(
        codeowners=[CodeownersEntry(pattern="*", owners=["@a"])],
        codeowners_header="line one\nline two",
    )
    changes = await CodeownersManager().plan(fake_gh.client, make_repo(), desired)
    assert changes[0].after == "# line one\n# line two\n* @a\n"


async def test_matching_file_is_noop(fake_gh: FakeGitHub) -> None:
    """A live file matching the rendered content yields no change."""
    fake_gh.on("GET", _URL, _content_payload(f"{_HEADER}\n*.py @team\n"))
    desired = SharedConfig(codeowners=[CodeownersEntry(pattern="*.py", owners=["@team"])])
    assert await CodeownersManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_differing_file_is_updated(fake_gh: FakeGitHub) -> None:
    """A live file that differs yields an UPDATE carrying the blob sha."""
    fake_gh.on("GET", _URL, _content_payload(f"{_HEADER}\n* @old\n", sha="sha-1"))
    fake_gh.on("PUT", _URL, {})
    desired = SharedConfig(codeowners=[CodeownersEntry(pattern="*", owners=["@new"])])

    changes = await CodeownersManager().plan(fake_gh.client, make_repo(), desired)

    assert changes[0].action is Action.UPDATE
    await changes[0].apply()
    sent = fake_gh.calls_to("PUT", _URL)[0].json_body
    assert base64.b64decode(sent["content"]).decode("utf-8") == f"{_HEADER}\n* @new\n"
    assert sent["sha"] == "sha-1"


async def test_empty_list_deletes_existing_file(fake_gh: FakeGitHub) -> None:
    """Authoritative-empty (codeowners: []) deletes an existing file."""
    fake_gh.on("GET", _URL, _content_payload(f"{_HEADER}\n* @a\n", sha="sha-9"))
    fake_gh.on("DELETE", _URL, {})
    desired = SharedConfig(codeowners=[])

    changes = await CodeownersManager().plan(fake_gh.client, make_repo(), desired)

    assert changes[0].action is Action.DELETE
    await changes[0].apply()
    assert fake_gh.calls_to("DELETE", _URL)[0].json_body["sha"] == "sha-9"


async def test_empty_list_absent_file_is_noop(fake_gh: FakeGitHub) -> None:
    """Authoritative-empty with no live file is already in sync."""
    assert (
        await CodeownersManager().plan(fake_gh.client, make_repo(), SharedConfig(codeowners=[]))
        == []
    )


async def test_non_404_error_propagates(fake_gh: FakeGitHub) -> None:
    """A non-404 read error propagates."""
    fake_gh.on("GET", _URL, {"message": "Forbidden"}, status=403)
    desired = SharedConfig(codeowners=[CodeownersEntry(pattern="*", owners=["@a"])])
    with pytest.raises(GitHubError):
        await CodeownersManager().plan(fake_gh.client, make_repo(), desired)


async def test_directory_path_is_rejected(fake_gh: FakeGitHub) -> None:
    """If the path resolves to a directory (list), raise TypeError."""
    fake_gh.on("GET", _URL, [{"name": "a"}, {"name": "b"}])
    desired = SharedConfig(codeowners=[CodeownersEntry(pattern="*", owners=["@a"])])
    with pytest.raises(TypeError, match="file"):
        await CodeownersManager().plan(fake_gh.client, make_repo(), desired)
