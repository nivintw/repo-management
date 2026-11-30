# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository webhooks.

GitHub lets several hooks share a URL as long as their events don't overlap, so a webhook is
identified by its URL plus its events: an entry matches the live hook on its URL whose events
overlap its own. Management is per item: a listed hook is created or updated to match, a listed
hook marked ``absent: true`` deletes the live hooks it matches, and an unlisted hook is never
touched. An entry that matches several live hooks, or a live hook matched by several entries,
is reported as a problem instead of guessed at. A webhook secret is write-only in the API and
cannot be read back to diff, so a hook that has one is re-sent on every apply.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from repo_management.changes import Action, Change
from repo_management.config import events_overlap

if TYPE_CHECKING:
    from github.Hook import Hook
    from github.Repository import Repository

    from repo_management.config import SharedConfig, Webhook

_HOOK_NAME = "web"


class WebhooksManager:
    """Manage listed webhooks, keyed by URL plus events; unlisted hooks are left alone."""

    domain = "webhooks"

    def plan(self, repo: Repository, desired: SharedConfig) -> list[Change]:
        """Return changes to create, update, and delete the listed webhooks."""
        if not desired.webhooks:
            return []

        live = list(repo.get_hooks())
        matches = [
            [
                hook
                for hook in live
                if hook.config.get("url") == webhook.url
                and events_overlap(hook.events, webhook.events)
            ]
            for webhook in desired.webhooks
        ]
        # A live hook matched by two entries (one on `push`, one on `issues`, the hook on both)
        # would be rewritten by each in turn, so neither entry may touch it.
        claims: dict[int, int] = {}
        for hooks in matches:
            for hook in hooks:
                claims[hook.id] = claims.get(hook.id, 0) + 1
        changes: list[Change] = []
        for webhook, hooks in zip(desired.webhooks, matches, strict=True):
            shared = sorted(hook.id for hook in hooks if claims[hook.id] > 1)
            if shared:
                changes.append(
                    self._ambiguous(webhook, f"live hook(s) {shared} also match another entry")
                )
            elif webhook.absent:
                changes.extend(self._delete(hook) for hook in hooks)
            elif len(hooks) > 1:
                ids = sorted(hook.id for hook in hooks)
                changes.append(self._ambiguous(webhook, f"matches {len(hooks)} live hooks {ids}"))
            elif not hooks:
                changes.append(self._create(repo, webhook))
            elif _differs(hooks[0], webhook):
                changes.append(self._update(hooks[0], webhook))
        return changes

    def _ambiguous(self, webhook: Webhook, why: str) -> Change:
        return Change.diagnostic(
            self.domain,
            _target(webhook.url, webhook.events),
            f"{why}; split the hooks' events so each entry matches exactly one, or remove the "
            "extra hook",
        )

    def _delete(self, hook: Hook) -> Change:
        def apply() -> None:
            hook.delete()

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            # The id tells apart hooks a `["*"]` entry deletes together on one URL.
            target=f"{_target(hook.config.get('url'), hook.events)} (id {hook.id})",
            before=_display_hook(hook),
            after=None,
            apply=apply,
        )

    def _create(self, repo: Repository, webhook: Webhook) -> Change:
        events = list(webhook.events)
        active = webhook.active

        # Build the write payload (which resolves the write-only secret) inside apply, not at
        # plan-build time: like an Actions secret, the webhook secret is never shown (the plan
        # redacts it to "(set)") and never diffed, so a read-only plan must not demand it.
        def apply() -> None:
            repo.create_hook(_HOOK_NAME, _config(webhook), events=events, active=active)

        def preflight() -> None:
            webhook.resolve_secret()

        return Change(
            domain=self.domain,
            action=Action.CREATE,
            target=_target(webhook.url, webhook.events),
            before=None,
            after=_display(webhook),
            apply=apply,
            preflight=preflight,
        )

    def _update(self, current: Hook, webhook: Webhook) -> Change:
        events = list(webhook.events)
        active = webhook.active

        # Resolve the write-only secret inside apply (see _create) — plan never needs it.
        def apply() -> None:
            current.edit(_HOOK_NAME, _config(webhook), events=events, active=active)

        def preflight() -> None:
            webhook.resolve_secret()

        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target=_target(webhook.url, webhook.events),
            before=_display_hook(current),
            after=_display(webhook),
            apply=apply,
            preflight=preflight,
        )


def _target(url: object, events: list[str]) -> str:
    """A hook's plan target: its URL plus its events, which together identify it."""
    return f"webhook:{url} [{','.join(sorted(events))}]"


def _config(webhook: Webhook) -> dict[str, str]:
    config = {
        "url": webhook.url,
        "content_type": webhook.content_type,
        "insecure_ssl": "1" if webhook.insecure_ssl else "0",
    }
    secret = webhook.resolve_secret()
    if secret is not None:
        config["secret"] = secret
    return config


def _differs(current: Hook, webhook: Webhook) -> bool:
    # A configured secret is write-only and can't be diffed, so (like Actions secrets) we
    # always re-send it — otherwise a secret rotation would be silently skipped.
    if webhook.secret_from_env is not None:
        return True
    return (
        # Sets: GitHub stores an event once, so a repeated event isn't a difference.
        set(current.events) != set(webhook.events)
        or current.active != webhook.active
        or current.config.get("content_type") != webhook.content_type
        or current.config.get("insecure_ssl") != ("1" if webhook.insecure_ssl else "0")
    )


def _display(webhook: Webhook) -> dict[str, Any]:
    display: dict[str, Any] = {
        "events": sorted(webhook.events),
        "active": webhook.active,
        "content_type": webhook.content_type,
        "insecure_ssl": webhook.insecure_ssl,
    }
    if webhook.secret_from_env is not None:
        display["secret"] = "(set)"  # noqa: S105 — redaction marker, not a secret value
    return display


def _display_hook(hook: Hook) -> dict[str, Any]:
    return {
        "events": sorted(hook.events),
        "active": hook.active,
        "content_type": hook.config.get("content_type"),
        "insecure_ssl": hook.config.get("insecure_ssl") == "1",
    }
