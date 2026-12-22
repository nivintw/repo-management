# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the GitHub Pages manager."""

from __future__ import annotations

import pytest
from conftest import FakeGitHub, make_repo

from repo_management.changes import Action
from repo_management.client import GitHubError
from repo_management.config import Pages, PagesSource, SharedConfig
from repo_management.managers.pages import PagesManager

_URL = "/repos/org/repo/pages"


async def test_no_pages_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without a pages section yields no changes."""
    assert await PagesManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []
    assert fake_gh.calls == []


async def test_disabled_and_absent_is_noop(fake_gh: FakeGitHub) -> None:
    """enabled: false with Pages already off (404) produces no change."""
    desired = SharedConfig(pages=Pages(enabled=False))
    assert await PagesManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_absent_and_enabled_creates(fake_gh: FakeGitHub) -> None:
    """Pages absent (404) and enabled: true yields a CREATE with build_type + source."""
    fake_gh.on("POST", _URL, {}, status=201)
    desired = SharedConfig(
        pages=Pages(build_type="legacy", source=PagesSource(branch="main", path="/docs"))
    )

    changes = await PagesManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "pages"
    assert change.after == {"build_type": "legacy", "source": {"branch": "main", "path": "/docs"}}
    await change.apply()
    assert fake_gh.calls_to("POST", _URL)[0].json_body == {
        "build_type": "legacy",
        "source": {"branch": "main", "path": "/docs"},
    }


async def test_create_with_cname_follows_up_with_put(fake_gh: FakeGitHub) -> None:
    """Creating with cname/https_enforced POSTs then immediately PUTs those fields."""
    fake_gh.on("POST", _URL, {}, status=201)
    fake_gh.on("PUT", _URL, None, status=204)
    desired = SharedConfig(
        pages=Pages(build_type="workflow", cname="example.com", https_enforced=True)
    )

    changes = await PagesManager().plan(fake_gh.client, make_repo(), desired)
    await changes[0].apply()
    assert fake_gh.calls_to("POST", _URL)[0].json_body == {"build_type": "workflow"}
    assert fake_gh.calls_to("PUT", _URL)[0].json_body == {
        "cname": "example.com",
        "https_enforced": True,
    }


async def test_existing_matching_is_noop(fake_gh: FakeGitHub) -> None:
    """A live Pages config that already matches produces no change."""
    fake_gh.on(
        "GET",
        _URL,
        {"build_type": "workflow", "source": None, "cname": None, "https_enforced": True},
    )
    desired = SharedConfig(pages=Pages(build_type="workflow", https_enforced=True))
    assert await PagesManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_existing_differing_updates(fake_gh: FakeGitHub) -> None:
    """A live Pages config that differs yields an UPDATE with a single PUT."""
    fake_gh.on(
        "GET",
        _URL,
        {"build_type": "legacy", "source": {"branch": "main", "path": "/"}, "cname": None},
    )
    fake_gh.on("PUT", _URL, None, status=204)
    desired = SharedConfig(
        pages=Pages(build_type="legacy", source=PagesSource(branch="gh-pages", path="/"))
    )

    changes = await PagesManager().plan(fake_gh.client, make_repo(), desired)

    assert changes[0].action is Action.UPDATE
    assert changes[0].before == {"build_type": "legacy", "source": {"branch": "main", "path": "/"}}
    assert changes[0].after == {
        "build_type": "legacy",
        "source": {"branch": "gh-pages", "path": "/"},
    }
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", _URL)[0].json_body == {
        "build_type": "legacy",
        "source": {"branch": "gh-pages", "path": "/"},
    }


async def test_enabled_false_disables_existing(fake_gh: FakeGitHub) -> None:
    """enabled: false with Pages currently on yields a DELETE."""
    fake_gh.on(
        "GET",
        _URL,
        {"build_type": "workflow", "source": None, "cname": None, "https_enforced": None},
    )
    fake_gh.on("DELETE", _URL, None, status=204)
    desired = SharedConfig(pages=Pages(enabled=False))

    changes = await PagesManager().plan(fake_gh.client, make_repo(), desired)

    assert changes[0].action is Action.DELETE
    await changes[0].apply()
    assert len(fake_gh.calls_to("DELETE", _URL)) == 1


async def test_non_404_error_propagates(fake_gh: FakeGitHub) -> None:
    """A non-404 error from GET propagates."""
    fake_gh.on("GET", _URL, {"message": "Forbidden"}, status=403)
    desired = SharedConfig(pages=Pages(build_type="workflow"))
    with pytest.raises(GitHubError):
        await PagesManager().plan(fake_gh.client, make_repo(), desired)
