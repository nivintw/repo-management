# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the webhooks manager."""

from __future__ import annotations

from typing import cast

import pytest
from conftest import FakeGitHub, make_hook_item, make_repo

from repo_management.changes import Action
from repo_management.config import SharedConfig, Webhook
from repo_management.managers.webhooks import WebhooksManager

_URL = "/repos/org/repo/hooks"


async def test_no_webhooks_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without webhooks yields no changes."""
    assert await WebhooksManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []


async def test_empty_webhooks_section_skips_the_api(fake_gh: FakeGitHub) -> None:
    """An empty list manages nothing, so live hooks aren't listed."""
    assert (
        await WebhooksManager().plan(fake_gh.client, make_repo(), SharedConfig(webhooks=[])) == []
    )
    assert fake_gh.calls == []


async def test_new_webhook_produces_create(fake_gh: FakeGitHub) -> None:
    """A new webhook yields CREATE calling POST /hooks."""
    fake_gh.on("GET", _URL, [])
    fake_gh.on("POST", _URL, {}, status=201)
    desired = SharedConfig(
        webhooks=[Webhook(url="https://example.com", events=["push"], active=True)]
    )

    changes = await WebhooksManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "webhook:https://example.com [push]"
    await change.apply()
    assert fake_gh.calls_to("POST", _URL)[0].json_body == {
        "name": "web",
        "config": {"url": "https://example.com", "content_type": "json", "insecure_ssl": "0"},
        "events": ["push"],
        "active": True,
    }


async def test_matching_webhook_is_skipped(fake_gh: FakeGitHub) -> None:
    """An existing matching webhook produces no change."""
    fake_gh.on("GET", _URL, [make_hook_item("https://example.com", ["push"], active=True)])
    desired = SharedConfig(
        webhooks=[Webhook(url="https://example.com", events=["push"], active=True)]
    )
    assert await WebhooksManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_overlapping_events_change_produces_update(fake_gh: FakeGitHub) -> None:
    """Overlapping events produce an in-place PATCH UPDATE."""
    fake_gh.on("GET", _URL, [make_hook_item("https://example.com", ["push"], hook_id=5)])
    fake_gh.on("PATCH", f"{_URL}/5", {})
    desired = SharedConfig(
        webhooks=[Webhook(url="https://example.com", events=["push", "pull_request"], active=True)]
    )

    changes = await WebhooksManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    assert changes[0].action is Action.UPDATE
    await changes[0].apply()
    assert fake_gh.calls_to("PATCH", f"{_URL}/5")[0].json_body == {
        "config": {"url": "https://example.com", "content_type": "json", "insecure_ssl": "0"},
        "events": ["push", "pull_request"],
        "active": True,
    }


async def test_disjoint_events_on_same_url_are_separate_hook(fake_gh: FakeGitHub) -> None:
    """Disjoint events on one URL create a second hook and leave the first alone."""
    fake_gh.on("GET", _URL, [make_hook_item("https://example.com", ["push"], hook_id=5)])
    desired = SharedConfig(webhooks=[Webhook(url="https://example.com", events=["issues"])])
    changes = await WebhooksManager().plan(fake_gh.client, make_repo(), desired)
    assert [(c.target, c.action) for c in changes] == [
        ("webhook:https://example.com [issues]", Action.CREATE)
    ]


async def test_each_hook_on_shared_url_managed_separately(fake_gh: FakeGitHub) -> None:
    """Two entries on one URL each match only the overlapping live hook."""
    fake_gh.on(
        "GET",
        _URL,
        [
            make_hook_item("https://example.com", ["push"], active=True, hook_id=1),
            make_hook_item("https://example.com", ["issues"], active=False, hook_id=2),
        ],
    )
    fake_gh.on("PATCH", f"{_URL}/2", {})
    desired = SharedConfig(
        webhooks=[
            Webhook(url="https://example.com", events=["push"]),
            Webhook(url="https://example.com", events=["issues"]),
        ]
    )

    changes = await WebhooksManager().plan(fake_gh.client, make_repo(), desired)
    assert [(c.target, c.action) for c in changes] == [
        ("webhook:https://example.com [issues]", Action.UPDATE)
    ]
    await changes[0].apply()
    assert len(fake_gh.calls_to("PATCH", f"{_URL}/2")) == 1
    assert fake_gh.calls_to("PATCH", f"{_URL}/1") == []


async def test_ambiguous_matches_emit_diagnostics(fake_gh: FakeGitHub) -> None:
    """Both 1-entry-to-many-hooks and 2-entries-to-1-hook emit unresolved diagnostics."""
    fake_gh.on(
        "GET",
        _URL,
        [
            make_hook_item("https://example.com", ["push"], hook_id=11),
            make_hook_item("https://example.com", ["issues"], hook_id=12),
        ],
    )
    [diag] = await WebhooksManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(webhooks=[Webhook(url="https://example.com", events=["*"])]),
    )
    assert diag.unresolved
    assert "matches 2 live hooks [11, 12]" in (diag.error or "")

    fake2 = FakeGitHub()
    fake2.on("GET", _URL, [make_hook_item("https://example.com", ["push", "issues"], hook_id=21)])
    changes = await WebhooksManager().plan(
        fake2.client,
        make_repo(),
        SharedConfig(
            webhooks=[
                Webhook(url="https://example.com", events=["push"]),
                Webhook(url="https://example.com", events=["issues"]),
            ]
        ),
    )
    assert [c.unresolved for c in changes] == [True, True]
    assert all("[21] also match another entry" in (c.error or "") for c in changes)


async def test_webhook_secret_deferred_and_rotated(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Secrets are deferred to apply, redacted in plan, and force update on existing hooks."""
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    fake_gh.on("GET", _URL, [make_hook_item("https://example.com", ["push"], hook_id=3)])
    fake_gh.on("PATCH", f"{_URL}/3", {})
    desired = SharedConfig(
        webhooks=[
            Webhook(url="https://example.com", events=["push"], secret_from_env="WEBHOOK_SECRET")
        ]
    )

    changes = await WebhooksManager().plan(fake_gh.client, make_repo(), desired)
    assert cast("dict", changes[0].after)["secret"] == "(set)"
    assert "(set)" in changes[0].describe()

    monkeypatch.setenv("WEBHOOK_SECRET", "rotated")
    assert changes[0].preflight is not None
    changes[0].preflight()
    await changes[0].apply()
    assert fake_gh.calls_to("PATCH", f"{_URL}/3")[0].json_body["config"]["secret"] == "rotated"


@pytest.mark.parametrize(
    "existing",
    [
        make_hook_item("https://example.com", ["push"], active=False),
        make_hook_item("https://example.com", ["push"], active=True, content_type="form"),
        make_hook_item("https://example.com", ["push"], active=True, insecure_ssl="1"),
    ],
)
async def test_each_field_difference_triggers_update(
    fake_gh: FakeGitHub, existing: dict[str, object]
) -> None:
    """Each field independently triggers UPDATE."""
    fake_gh.on("GET", _URL, [existing])
    desired = SharedConfig(webhooks=[Webhook(url="https://example.com", events=["push"])])
    changes = await WebhooksManager().plan(fake_gh.client, make_repo(), desired)
    assert [c.action for c in changes] == [Action.UPDATE]


async def test_absent_webhook_deletes_matching_events_and_star(fake_gh: FakeGitHub) -> None:
    """absent: true deletes only overlapping hooks (or all hooks on URL for '*')."""
    fake_gh.on(
        "GET",
        _URL,
        [
            make_hook_item("https://dup.example/hook", ["push"], hook_id=7),
            make_hook_item("https://dup.example/hook", ["issues"], hook_id=8),
        ],
    )
    fake_gh.on("DELETE", f"{_URL}/8", None, status=204)
    with pytest.warns(UserWarning, match="absent: true"):
        desired = SharedConfig(
            webhooks=[
                Webhook(
                    url="https://dup.example/hook",
                    events=["issues"],
                    secret_from_env="UNSET",
                    absent=True,
                )
            ]
        )

    changes = await WebhooksManager().plan(fake_gh.client, make_repo(), desired)
    assert [(c.target, c.action) for c in changes] == [
        ("webhook:https://dup.example/hook [issues] (id 8)", Action.DELETE)
    ]
    assert changes[0].preflight is None
    await changes[0].apply()
    assert len(fake_gh.calls_to("DELETE", f"{_URL}/8")) == 1

    star_changes = await WebhooksManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(webhooks=[Webhook(url="https://dup.example/hook", events=["*"], absent=True)]),
    )
    assert [c.action for c in star_changes] == [Action.DELETE, Action.DELETE]
    assert len({c.target for c in star_changes}) == 2


async def test_repeated_event_is_not_a_difference(fake_gh: FakeGitHub) -> None:
    """Duplicate events in config do not cause phantom diffs."""
    fake_gh.on("GET", _URL, [make_hook_item("https://example.com", ["push"])])
    desired = SharedConfig(webhooks=[Webhook(url="https://example.com", events=["push", "push"])])
    assert await WebhooksManager().plan(fake_gh.client, make_repo(), desired) == []
