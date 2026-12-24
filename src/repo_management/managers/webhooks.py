# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository webhooks.

GitHub lets several hooks share a URL as long as their events don't overlap, so a webhook is
identified by its URL plus its events: an entry matches the live hook on its URL whose events
overlap its own. Management is per item: a listed hook is created or updated to match, a listed
hook marked ``absent: true`` deletes the live hooks it matches, and an unlisted hook is never
touched.
"""

from typing import TYPE_CHECKING, Any

from repo_management.changes import Action, Change
from repo_management.config import events_overlap

if TYPE_CHECKING:
    from collections.abc import Iterable

    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import SharedConfig, Webhook

_HOOK_NAME = "web"


class WebhooksManager:
    """Manage listed webhooks, keyed by URL plus events; unlisted hooks are left alone."""

    domain = "webhooks"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return changes to create, update, and delete the listed webhooks."""
        if not desired.webhooks:
            return []

        live = await client.paginate(f"{repo.url}/hooks")
        desired_webhooks = list(desired.webhooks)
        matches = [
            [
                hook
                for hook in live
                if (hook.get("config") or {}).get("url") == webhook.url
                and events_overlap(hook.get("events") or [], webhook.events)
            ]
            for webhook in desired_webhooks
        ]
        claims: dict[int, int] = {}
        for hooks in matches:
            for hook in hooks:
                hook_id = int(hook["id"])
                claims[hook_id] = claims.get(hook_id, 0) + 1
        changes: list[Change] = []
        for webhook, hooks in zip(desired_webhooks, matches, strict=True):
            shared = sorted(int(hook["id"]) for hook in hooks if claims[int(hook["id"])] > 1)
            if shared:
                changes.append(
                    self._ambiguous(webhook, f"live hook(s) {shared} also match another entry")
                )
            elif webhook.absent:
                changes.extend(self._delete(client, repo, hook) for hook in hooks)
            elif len(hooks) > 1:
                ids = sorted(int(hook["id"]) for hook in hooks)
                changes.append(self._ambiguous(webhook, f"matches {len(hooks)} live hooks {ids}"))
            elif not hooks:
                changes.append(self._create(client, repo, webhook))
            elif _differs(hooks[0], webhook):
                changes.append(self._update(client, repo, hooks[0], webhook))
        return changes

    def _ambiguous(self, webhook: Webhook, why: str) -> Change:
        return Change.diagnostic(
            self.domain,
            _target(webhook.url, webhook.events),
            f"{why}; split the hooks' events so each entry matches exactly one, or remove the "
            "extra hook",
        )

    def _delete(self, client: AsyncGitHubClient, repo: Repo, hook: dict[str, Any]) -> Change:
        hook_id = int(hook["id"])
        config = hook.get("config") or {}
        events = list(hook.get("events") or [])

        async def apply() -> None:
            await client.request("DELETE", f"{repo.url}/hooks/{hook_id}")

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target=f"{_target(config.get('url'), events)} (id {hook_id})",
            before=_display_hook(hook),
            after=None,
            apply=apply,
        )

    def _create(self, client: AsyncGitHubClient, repo: Repo, webhook: Webhook) -> Change:
        events = list(webhook.events)
        active = webhook.active

        async def apply() -> None:
            await client.request(
                "POST",
                f"{repo.url}/hooks",
                json={
                    "name": _HOOK_NAME,
                    "config": _config(webhook),
                    "events": events,
                    "active": active,
                },
            )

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

    def _update(
        self, client: AsyncGitHubClient, repo: Repo, current: dict[str, Any], webhook: Webhook
    ) -> Change:
        hook_id = int(current["id"])
        events = list(webhook.events)
        active = webhook.active

        async def apply() -> None:
            await client.request(
                "PATCH",
                f"{repo.url}/hooks/{hook_id}",
                json={"config": _config(webhook), "events": events, "active": active},
            )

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


def _target(url: object, events: Iterable[str]) -> str:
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


def _differs(current: dict[str, Any], webhook: Webhook) -> bool:
    if webhook.secret_from_env is not None:
        return True
    config = current.get("config") or {}
    return (
        set(current.get("events") or []) != set(webhook.events)
        or bool(current.get("active", True)) != webhook.active
        or config.get("content_type") != webhook.content_type
        or str(config.get("insecure_ssl", "0")) != ("1" if webhook.insecure_ssl else "0")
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


def _display_hook(hook: dict[str, Any]) -> dict[str, Any]:
    config = hook.get("config") or {}
    return {
        "events": sorted(hook.get("events") or []),
        "active": bool(hook.get("active", True)),
        "content_type": config.get("content_type"),
        "insecure_ssl": str(config.get("insecure_ssl", "0")) == "1",
    }
