# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the AutolinksManager."""

from __future__ import annotations

import pytest
from conftest import FakeGitHub, make_repo
from pydantic import ValidationError

from repo_management.changes import WAVE_FOLLOW_UP, Action
from repo_management.config import Autolink, SharedConfig
from repo_management.managers.autolinks import AutolinksManager


def _autolink(
    key_prefix: str, url_template: str, *, is_alphanumeric: bool = True, autolink_id: int = 1
) -> dict[str, object]:
    return {
        "id": autolink_id,
        "key_prefix": key_prefix,
        "url_template": url_template,
        "is_alphanumeric": is_alphanumeric,
    }


async def test_no_autolinks_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without an autolinks section yields no changes."""
    assert await AutolinksManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []


async def test_new_autolink_creates_change(fake_gh: FakeGitHub) -> None:
    """An autolink in config not present on repo yields one CREATE change."""
    fake_gh.on("GET", "/repos/org/repo/autolinks", [])
    fake_gh.on("POST", "/repos/org/repo/autolinks", {}, status=201)
    desired = SharedConfig(
        autolinks=[Autolink(key_prefix="TICKET-", url_template="https://example.com/TICKET-<num>")]
    )

    changes = await AutolinksManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "autolink:TICKET-"
    assert change.before is None
    assert change.after == {
        "url_template": "https://example.com/TICKET-<num>",
        "is_alphanumeric": True,
    }
    await change.apply()
    assert fake_gh.calls_to("POST", "/repos/org/repo/autolinks")[0].json_body == {
        "key_prefix": "TICKET-",
        "url_template": "https://example.com/TICKET-<num>",
        "is_alphanumeric": True,
    }


async def test_existing_autolink_matches_exactly(fake_gh: FakeGitHub) -> None:
    """An existing autolink that matches exactly yields no change."""
    fake_gh.on(
        "GET",
        "/repos/org/repo/autolinks",
        [_autolink("TICKET-", "https://example.com/TICKET-<num>")],
    )
    desired = SharedConfig(
        autolinks=[Autolink(key_prefix="TICKET-", url_template="https://example.com/TICKET-<num>")]
    )
    assert await AutolinksManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_authoritative_mode_deletes_unlisted_autolink(fake_gh: FakeGitHub) -> None:
    """Under autolinks_mode: authoritative an unlisted autolink is deleted."""
    fake_gh.on(
        "GET",
        "/repos/org/repo/autolinks",
        [_autolink("STALE-", "https://example.com/STALE-<num>", autolink_id=42)],
    )
    fake_gh.on("DELETE", "/repos/org/repo/autolinks/42", None, status=204)
    desired = SharedConfig(
        autolinks=[Autolink(key_prefix="TICKET-", url_template="https://example.com/TICKET-<num>")],
        autolinks_mode="authoritative",
    )

    changes = await AutolinksManager().plan(fake_gh.client, make_repo(), desired)

    assert {c.target: c.action for c in changes} == {
        "autolink:TICKET-": Action.CREATE,
        "autolink:STALE-": Action.DELETE,
    }
    delete = next(c for c in changes if c.action is Action.DELETE)
    await delete.apply()
    assert len(fake_gh.calls_to("DELETE", "/repos/org/repo/autolinks/42")) == 1


async def test_changed_autolink_is_delete_and_create_in_follow_up_wave(fake_gh: FakeGitHub) -> None:
    """A changed autolink emits DELETE (wave 0) + CREATE (WAVE_FOLLOW_UP)."""
    fake_gh.on(
        "GET",
        "/repos/org/repo/autolinks",
        [
            _autolink(
                "TICKET-",
                "https://old.example.com/TICKET-<num>",
                is_alphanumeric=False,
                autolink_id=7,
            )
        ],
    )
    fake_gh.on("DELETE", "/repos/org/repo/autolinks/7", None, status=204)
    fake_gh.on("POST", "/repos/org/repo/autolinks", {}, status=201)
    desired = SharedConfig(
        autolinks=[
            Autolink(
                key_prefix="TICKET-",
                url_template="https://new.example.com/TICKET-<num>",
                is_alphanumeric=True,
            )
        ]
    )

    changes = await AutolinksManager().plan(fake_gh.client, make_repo(), desired)

    assert [c.action for c in changes] == [Action.DELETE, Action.CREATE]
    delete, create = changes
    assert delete.wave == 0
    assert create.wave == WAVE_FOLLOW_UP
    await delete.apply()
    await create.apply()
    assert len(fake_gh.calls_to("DELETE", "/repos/org/repo/autolinks/7")) == 1
    assert fake_gh.calls_to("POST", "/repos/org/repo/autolinks")[0].json_body == {
        "key_prefix": "TICKET-",
        "url_template": "https://new.example.com/TICKET-<num>",
        "is_alphanumeric": True,
    }


async def test_unlisted_autolink_is_left_alone(fake_gh: FakeGitHub) -> None:
    """By default an unlisted autolink is never touched."""
    fake_gh.on(
        "GET",
        "/repos/org/repo/autolinks",
        [_autolink("OTHER-", "https://example.com/OTHER-<num>", autolink_id=7)],
    )
    desired = SharedConfig(
        autolinks=[Autolink(key_prefix="TICKET-", url_template="https://example.com/TICKET-<num>")]
    )
    changes = await AutolinksManager().plan(fake_gh.client, make_repo(), desired)
    assert [(c.action, c.target) for c in changes] == [(Action.CREATE, "autolink:TICKET-")]


async def test_absent_autolink_is_deleted(fake_gh: FakeGitHub) -> None:
    """absent: true deletes the autolink with that prefix."""
    fake_gh.on(
        "GET",
        "/repos/org/repo/autolinks",
        [_autolink("OLD-", "https://example.com/OLD-<num>", autolink_id=9)],
    )
    fake_gh.on("DELETE", "/repos/org/repo/autolinks/9", None, status=204)

    changes = await AutolinksManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(autolinks=[Autolink(key_prefix="OLD-", absent=True)]),
    )

    assert [(c.action, c.target) for c in changes] == [(Action.DELETE, "autolink:OLD-")]
    await changes[0].apply()
    assert len(fake_gh.calls_to("DELETE", "/repos/org/repo/autolinks/9")) == 1


def test_autolink_needs_url_template_unless_absent() -> None:
    """A present autolink without a url_template is a config error."""
    with pytest.raises(ValidationError, match="set 'url_template', or 'absent: true'"):
        Autolink(key_prefix="X-")


async def test_authoritative_mode_deletes_an_absent_autolink_once(fake_gh: FakeGitHub) -> None:
    """An absent autolink counts as listed, so authoritative mode doesn't delete it twice."""
    fake_gh.on(
        "GET",
        "/repos/org/repo/autolinks",
        [_autolink("OLD-", "https://example.com/OLD-<num>", autolink_id=9)],
    )
    changes = await AutolinksManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(
            autolinks=[Autolink(key_prefix="OLD-", absent=True)], autolinks_mode="authoritative"
        ),
    )
    assert [(c.action, c.target) for c in changes] == [(Action.DELETE, "autolink:OLD-")]
