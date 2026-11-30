# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the webhooks manager."""

from __future__ import annotations

from typing import cast
from unittest.mock import MagicMock

import pytest
from conftest import make_hook

from repo_management.changes import Action
from repo_management.config import SharedConfig, Webhook
from repo_management.managers.webhooks import WebhooksManager


def test_no_webhooks_is_noop(repo: MagicMock) -> None:
    """A repo config without webhooks yields no changes."""
    desired = SharedConfig()
    assert WebhooksManager().plan(repo, desired) == []


def test_empty_webhooks_section_skips_the_api(repo: MagicMock) -> None:
    """An empty list manages nothing, so the live hooks aren't even listed."""
    assert WebhooksManager().plan(repo, SharedConfig(webhooks=[])) == []
    repo.get_hooks.assert_not_called()


def test_new_webhook_produces_create(repo: MagicMock) -> None:
    """A new webhook URL not present among existing hooks yields a CREATE change."""
    repo.get_hooks.return_value = []
    desired = SharedConfig(
        webhooks=[Webhook(url="https://example.com", events=["push"], active=True)],
    )

    changes = WebhooksManager().plan(repo, desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "webhook:https://example.com [push]"
    assert change.before is None
    assert change.after == {
        "events": ["push"],
        "active": True,
        "content_type": "json",
        "insecure_ssl": False,
    }
    change.apply()
    repo.create_hook.assert_called_once_with(
        "web",
        {"url": "https://example.com", "content_type": "json", "insecure_ssl": "0"},
        events=["push"],
        active=True,
    )


def test_matching_webhook_is_skipped(repo: MagicMock) -> None:
    """An existing webhook with the same configuration produces no change."""
    repo.get_hooks.return_value = [make_hook("https://example.com", ["push"], active=True)]
    desired = SharedConfig(
        webhooks=[Webhook(url="https://example.com", events=["push"], active=True)],
    )
    assert WebhooksManager().plan(repo, desired) == []


def test_overlapping_events_change_produces_update(repo: MagicMock) -> None:
    """Events that still overlap the live hook's are the same hook: an in-place UPDATE."""
    existing = make_hook("https://example.com", ["push"], active=True)
    repo.get_hooks.return_value = [existing]
    desired = SharedConfig(
        webhooks=[Webhook(url="https://example.com", events=["push", "pull_request"], active=True)],
    )

    changes = WebhooksManager().plan(repo, desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.UPDATE
    assert change.before == {
        "events": ["push"],
        "active": True,
        "content_type": "json",
        "insecure_ssl": False,
    }
    assert change.after == {
        "events": ["pull_request", "push"],
        "active": True,
        "content_type": "json",
        "insecure_ssl": False,
    }
    change.apply()
    existing.edit.assert_called_once_with(
        "web",
        {"url": "https://example.com", "content_type": "json", "insecure_ssl": "0"},
        events=["push", "pull_request"],
        active=True,
    )


def test_disjoint_events_on_the_same_url_are_another_hook(repo: MagicMock) -> None:
    """Disjoint events on one URL are another hook: create it, leave the old one alone."""
    existing = make_hook("https://example.com", ["push"], active=True)
    repo.get_hooks.return_value = [existing]
    desired = SharedConfig(webhooks=[Webhook(url="https://example.com", events=["issues"])])

    changes = WebhooksManager().plan(repo, desired)

    assert [(c.target, c.action) for c in changes] == [
        ("webhook:https://example.com [issues]", Action.CREATE)
    ]
    existing.edit.assert_not_called()


def test_each_hook_on_a_shared_url_is_managed_separately(repo: MagicMock) -> None:
    """Two entries on one URL each match only the live hook whose events overlap theirs."""
    pushes = make_hook("https://example.com", ["push"], active=True)
    issues = make_hook("https://example.com", ["issues"], active=False)
    repo.get_hooks.return_value = [pushes, issues]
    desired = SharedConfig(
        webhooks=[
            Webhook(url="https://example.com", events=["push"]),
            Webhook(url="https://example.com", events=["issues"]),
        ]
    )

    changes = WebhooksManager().plan(repo, desired)

    assert [(c.target, c.action) for c in changes] == [
        ("webhook:https://example.com [issues]", Action.UPDATE)
    ]
    changes[0].apply()
    issues.edit.assert_called_once()
    pushes.edit.assert_not_called()


def test_entry_matching_several_live_hooks_is_a_problem(repo: MagicMock) -> None:
    """An entry overlapping two live hooks can't pick one, so plan flags it, not guesses."""
    repo.get_hooks.return_value = [
        make_hook("https://example.com", ["push"], active=True, hook_id=11),
        make_hook("https://example.com", ["issues"], active=True, hook_id=12),
    ]
    desired = SharedConfig(webhooks=[Webhook(url="https://example.com", events=["*"])])

    [change] = WebhooksManager().plan(repo, desired)

    assert change.unresolved
    assert change.error is not None
    assert "matches 2 live hooks [11, 12]" in change.error


def test_live_hook_matched_by_two_entries_is_a_problem(repo: MagicMock) -> None:
    """A live hook on push and issues can't serve a push entry and an issues entry at once."""
    repo.get_hooks.return_value = [
        make_hook("https://example.com", ["push", "issues"], active=True, hook_id=21)
    ]
    desired = SharedConfig(
        webhooks=[
            Webhook(url="https://example.com", events=["push"]),
            Webhook(url="https://example.com", events=["issues"]),
        ]
    )

    changes = WebhooksManager().plan(repo, desired)

    assert [c.unresolved for c in changes] == [True, True]
    assert all("[21] also match another entry" in (c.error or "") for c in changes)


def test_webhook_with_secret_includes_secret_in_config(
    repo: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A webhook with secret_from_env includes the resolved secret in the hook config."""
    repo.get_hooks.return_value = []
    monkeypatch.setenv("WEBHOOK_SECRET", "supersecret")
    desired = SharedConfig(
        webhooks=[
            Webhook(
                url="https://example.com",
                events=["push"],
                active=True,
                secret_from_env="WEBHOOK_SECRET",
            ),
        ],
    )

    changes = WebhooksManager().plan(repo, desired)

    changes[0].apply()
    repo.create_hook.assert_called_once_with(
        "web",
        {
            "url": "https://example.com",
            "content_type": "json",
            "insecure_ssl": "0",
            "secret": "supersecret",
        },
        events=["push"],
        active=True,
    )


def test_webhook_secret_is_deferred_to_apply(
    repo: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A webhook secret is write-only payload, so plan must not resolve it (no crash if unset).

    Like an Actions secret, the value is never diffed — the plan redacts it to "(set)" — so a
    read-only plan succeeds with the env var unset; the write resolves it.
    """
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    repo.get_hooks.return_value = []
    desired = SharedConfig(
        webhooks=[
            Webhook(url="https://example.com", events=["push"], secret_from_env="WEBHOOK_SECRET"),
        ],
    )

    changes = WebhooksManager().plan(repo, desired)  # must not raise despite WEBHOOK_SECRET unset

    assert len(changes) == 1
    assert cast("dict", changes[0].after)["secret"] == "(set)"  # redacted in the plan, not resolved
    monkeypatch.setenv("WEBHOOK_SECRET", "resolved-at-write")
    changes[0].apply()
    assert repo.create_hook.call_args.args[1]["secret"] == "resolved-at-write"


def test_secret_rotation_always_updates(repo: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: a configured secret forces an update even when nothing else changed."""
    existing = make_hook("https://example.com", ["push"], active=True)
    repo.get_hooks.return_value = [existing]
    monkeypatch.setenv("WEBHOOK_SECRET", "rotated")
    desired = SharedConfig(
        webhooks=[
            Webhook(
                url="https://example.com",
                events=["push"],
                active=True,
                secret_from_env="WEBHOOK_SECRET",
            ),
        ],
    )

    changes = WebhooksManager().plan(repo, desired)

    assert len(changes) == 1
    change = changes[0]
    assert "(set)" in change.describe()  # secret marker visible in the plan, value redacted
    change.apply()
    sent_config = existing.edit.call_args.args[1]
    assert isinstance(sent_config, dict)
    assert sent_config["secret"] == "rotated"


@pytest.mark.parametrize(
    "existing",
    [
        make_hook("https://example.com", ["push"], active=False),
        make_hook("https://example.com", ["push"], active=True, content_type="form"),
        make_hook("https://example.com", ["push"], active=True, insecure_ssl="1"),
    ],
)
def test_each_field_difference_triggers_update(repo: MagicMock, existing: MagicMock) -> None:
    """Each of active/content_type/insecure_ssl independently triggers an update.

    The desired webhook uses all defaults (active=True, content_type=json, insecure_ssl=0),
    so each existing hook above differs in exactly one field.
    """
    repo.get_hooks.return_value = [existing]
    desired = SharedConfig(
        webhooks=[Webhook(url="https://example.com", events=["push"])],
    )

    changes = WebhooksManager().plan(repo, desired)

    assert len(changes) == 1
    assert changes[0].action is Action.UPDATE


def test_matches_correct_hook_among_many(repo: MagicMock) -> None:
    """With several existing hooks, only the URL-matching one is touched."""
    other = make_hook("https://other.example/hook", ["push"], active=True)
    target = make_hook("https://example.com/hook", ["push"], active=True)
    repo.get_hooks.return_value = [other, target]
    desired = SharedConfig(
        webhooks=[Webhook(url="https://example.com/hook", events=["push"], active=False)],
    )

    changes = WebhooksManager().plan(repo, desired)

    actions = {change.target: change.action for change in changes}
    assert actions == {"webhook:https://example.com/hook [push]": Action.UPDATE}
    for change in changes:
        change.apply()
    target.edit.assert_called_once()
    other.edit.assert_not_called()
    other.delete.assert_not_called()


def test_unlisted_webhook_is_untouched(repo: MagicMock) -> None:
    """Management is per item: a hook the config doesn't list is never deleted."""
    repo.get_hooks.return_value = [make_hook("https://other.example/hook", ["push"], active=True)]
    desired = SharedConfig(webhooks=[Webhook(url="https://example.com")])

    changes = WebhooksManager().plan(repo, desired)

    assert {change.target: change.action for change in changes} == {
        "webhook:https://example.com [push]": Action.CREATE
    }


def test_absent_webhook_is_deleted_when_present(repo: MagicMock) -> None:
    """``absent: true`` deletes the hook matching ``url`` + ``events``, ignoring other fields."""
    stale = make_hook("https://stale.example/hook", ["push"], active=True, hook_id=7)
    repo.get_hooks.return_value = [stale]
    with pytest.warns(UserWarning, match="absent: true"):
        desired = SharedConfig(
            webhooks=[
                Webhook(
                    url="https://stale.example/hook",
                    events=["push"],
                    secret_from_env="UNSET_VAR",
                    absent=True,
                )
            ],
        )

    changes = WebhooksManager().plan(repo, desired)

    assert [(change.target, change.action) for change in changes] == [
        ("webhook:https://stale.example/hook [push] (id 7)", Action.DELETE)
    ]
    assert changes[0].after is None
    assert changes[0].preflight is None  # no secret to resolve on the way out
    changes[0].apply()
    stale.delete.assert_called_once_with()
    stale.edit.assert_not_called()


def test_absent_webhook_missing_is_noop(repo: MagicMock) -> None:
    """``absent: true`` on a hook that doesn't exist plans nothing."""
    desired = SharedConfig(
        webhooks=[Webhook(url="https://gone.example", events=["push"], absent=True)]
    )

    assert WebhooksManager().plan(repo, desired) == []


def test_absent_webhook_deletes_only_hooks_its_events_overlap(repo: MagicMock) -> None:
    """On a shared URL, ``absent`` deletes the hook its events overlap and leaves the other."""
    pushes = make_hook("https://dup.example/hook", ["push"], active=True)
    issues = make_hook("https://dup.example/hook", ["issues"], active=True, hook_id=8)
    repo.get_hooks.return_value = [pushes, issues]
    desired = SharedConfig(
        webhooks=[Webhook(url="https://dup.example/hook", events=["issues"], absent=True)]
    )

    changes = WebhooksManager().plan(repo, desired)

    assert [(c.target, c.action) for c in changes] == [
        ("webhook:https://dup.example/hook [issues] (id 8)", Action.DELETE)
    ]
    changes[0].apply()
    issues.delete.assert_called_once_with()
    pushes.delete.assert_not_called()


def test_absent_webhook_with_star_deletes_every_hook_on_its_url(repo: MagicMock) -> None:
    """``events: ["*"]`` overlaps every event, so it removes every hook on the URL."""
    pushes = make_hook("https://dup.example/hook", ["push"], active=True)
    issues = make_hook("https://dup.example/hook", ["issues"], active=True)
    repo.get_hooks.return_value = [pushes, issues]
    desired = SharedConfig(
        webhooks=[Webhook(url="https://dup.example/hook", events=["*"], absent=True)]
    )

    changes = WebhooksManager().plan(repo, desired)

    assert [c.action for c in changes] == [Action.DELETE, Action.DELETE]
    assert len({c.target for c in changes}) == 2  # the hook id tells the two lines apart


def test_repeated_event_is_not_a_difference(repo: MagicMock) -> None:
    """GitHub stores an event once, so ``[push, push]`` matches a live push hook: no churn."""
    repo.get_hooks.return_value = [make_hook("https://example.com", ["push"], active=True)]
    desired = SharedConfig(webhooks=[Webhook(url="https://example.com", events=["push", "push"])])

    assert WebhooksManager().plan(repo, desired) == []
