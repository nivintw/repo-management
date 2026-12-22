# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for repository rulesets.

Lists repo-level rulesets (``includes_parents=false``), resolves all bypass-actor slugs
concurrently via the fleet-wide coalesced cache on :class:`AsyncGitHubClient`, and fetches
every matching live ruleset's full body concurrently before diffing.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from repo_management.changes import WAVE_FOLLOW_UP, Action, Change
from repo_management.client import NotFoundError
from repo_management.config import ConfigError
from repo_management.ruleset import UpdateRule

if TYPE_CHECKING:
    from collections.abc import Sequence

    from repo_management.client import AsyncGitHubClient, Repo
    from repo_management.config import SharedConfig
    from repo_management.ruleset import Ruleset


class RulesetsManager:
    """Reconcile listed rulesets, matched by name; ``absent: true`` deletes one.

    Unlisted repo-level rulesets are deleted only under ``rulesets_mode: authoritative``.
    """

    domain = "rulesets"

    async def plan(
        self, client: AsyncGitHubClient, repo: Repo, desired: SharedConfig
    ) -> list[Change]:
        """Return changes to create, update, and delete rulesets to match the config."""
        if desired.rulesets is None:
            return []

        # Collect unique bypass-actor slugs upfront so slug resolution and the ruleset listing
        # run concurrently (and share the client's fleet-wide cache across repos).
        active_rulesets = [
            ruleset
            for ruleset in desired.rulesets
            if not ruleset.absent and not (_declares_fork_sync(ruleset) and not repo.fork)
        ]
        slug_keys = sorted(
            {
                (actor.actor_type, actor.actor_slug)
                for ruleset in active_rulesets
                for actor in ruleset.bypass_actors
                if actor.actor_slug is not None
            }
        )

        listed_rulesets, resolved_slugs = await asyncio.gather(
            client.paginate(f"{repo.url}/rulesets", params={"includes_parents": "false"}),
            _resolve_slugs(client, repo.owner, slug_keys),
        )
        existing = {str(item["name"]): int(item["id"]) for item in listed_rulesets}

        # Fetch all matching live ruleset details concurrently in a single parallel batch.
        detail_ids = sorted(
            {existing[ruleset.name] for ruleset in active_rulesets if ruleset.name in existing}
        )
        detail_bodies = await asyncio.gather(
            *(client.request("GET", f"{repo.url}/rulesets/{rid}") for rid in detail_ids)
        )
        live_by_id = dict(zip(detail_ids, detail_bodies, strict=True))

        def resolve_slug(actor_type: str, slug: str) -> int:
            return resolved_slugs[(actor_type, slug)]

        changes: list[Change] = []
        for ruleset in desired.rulesets:
            if ruleset.absent:
                absent_id = existing.get(ruleset.name)
                if absent_id is not None:
                    changes.append(self._delete(client, repo, absent_id, ruleset.name))
                continue
            if _declares_fork_sync(ruleset) and not repo.fork:
                changes.append(
                    Change.diagnostic(
                        self.domain,
                        f"ruleset:{ruleset.name}",
                        "update_allows_fetch_and_merge has no effect because this repository is "
                        "not a fork: GitHub discards the setting, and there is no upstream to "
                        "sync from. Remove it, or move this repo to a config that doesn't set it",
                    )
                )
                continue
            body = ruleset.to_api(resolve_slug)
            ruleset_id = existing.get(ruleset.name)
            if ruleset_id is None:
                changes.append(self._create(client, repo, ruleset.name, body))
            else:
                current = live_by_id[ruleset_id]
                if not _matches(body, current):
                    changes.append(self._update(client, repo, ruleset_id, body, current))

        if desired.rulesets_mode == "authoritative":
            listed = {ruleset.name for ruleset in desired.rulesets}
            changes.extend(
                self._delete(client, repo, ruleset_id, name)
                for name, ruleset_id in existing.items()
                if name not in listed
            )
        return changes

    def _create(
        self, client: AsyncGitHubClient, repo: Repo, name: str, body: dict[str, Any]
    ) -> Change:
        async def apply() -> None:
            await client.request("POST", f"{repo.url}/rulesets", json=body)

        return Change(
            domain=self.domain,
            action=Action.CREATE,
            target=f"ruleset:{name}",
            before=None,
            after=_summary(body),
            apply=apply,
            # Follow-up wave so direct contents writes (e.g. CODEOWNERS) land before branch
            # rulesets requiring pull requests activate.
            wave=WAVE_FOLLOW_UP,
        )

    def _update(
        self,
        client: AsyncGitHubClient,
        repo: Repo,
        ruleset_id: int,
        body: dict[str, Any],
        current: dict[str, Any],
    ) -> Change:
        url = f"{repo.url}/rulesets/{ruleset_id}"
        name = str(body["name"])

        async def apply() -> None:
            await client.request("PUT", url, json=body)

        before, after = _differences(body, current)
        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target=f"ruleset:{name}",
            before=before,
            after=after,
            apply=apply,
            wave=WAVE_FOLLOW_UP,
        )

    def _delete(self, client: AsyncGitHubClient, repo: Repo, ruleset_id: int, name: str) -> Change:
        url = f"{repo.url}/rulesets/{ruleset_id}"

        async def apply() -> None:
            await client.request("DELETE", url)

        return Change(
            domain=self.domain,
            action=Action.DELETE,
            target=f"ruleset:{name}",
            before=f"ruleset:{name}",
            after=None,
            apply=apply,
        )


async def _resolve_slugs(
    client: AsyncGitHubClient, org: str, keys: Sequence[tuple[str, str]]
) -> dict[tuple[str, str], int]:
    """Resolve every unique ``(actor_type, slug)`` pair concurrently via the fleet cache."""
    if not keys:
        return {}
    ids = await asyncio.gather(
        *(_resolve_one_slug(client, org, actor_type, slug) for actor_type, slug in keys)
    )
    return dict(zip(keys, ids, strict=True))


async def _resolve_one_slug(client: AsyncGitHubClient, org: str, actor_type: str, slug: str) -> int:
    if actor_type == "Integration":
        try:
            data = await client.get_app(slug)
        except NotFoundError as exc:
            msg = f"no GitHub App found for slug {slug!r}"
            raise ConfigError(msg) from exc
        return _require_id(data, context=f"/apps/{slug}")

    if actor_type == "Team":
        try:
            data = await client.get_team(org, slug)
        except NotFoundError as exc:
            msg = f"no team {slug!r} in organization {org!r}"
            raise ConfigError(msg) from exc
        return _require_id(data, context=f"/orgs/{org}/teams/{slug}")

    if actor_type == "RepositoryRole":
        try:
            data = await client.get_custom_roles(org)
        except NotFoundError as exc:
            msg = f"cannot list custom repository roles for organization {org!r}"
            raise ConfigError(msg) from exc
        if "custom_roles" not in data:
            msg = (
                f"unexpected custom-repository-roles response for organization "
                f"{org!r}: missing 'custom_roles'"
            )
            raise ValueError(msg)
        custom_roles = {
            _require_name(role): _require_id(role, context="custom role")
            for role in data["custom_roles"]
        }
        wanted = slug.lower()
        matches = [role_id for name, role_id in custom_roles.items() if name.lower() == wanted]
        if len(matches) > 1:
            msg = (
                f"custom repository role slug {slug!r} is ambiguous in organization "
                f"{org!r} — more than one role matches case-insensitively"
            )
            raise ConfigError(msg)
        if matches:
            return matches[0]
        msg = (
            f"no custom repository role named {slug!r} in organization {org!r} "
            f"(found: {sorted(custom_roles)}). "
            "Built-in base roles have no slug — use a numeric actor_id."
        )
        raise ConfigError(msg)

    msg = f"bypass actor_type {actor_type!r} does not support slug resolution"
    raise ValueError(msg)


def _require_id(data: dict[str, Any], *, context: str) -> int:
    raw = data.get("id")
    if raw is None:
        msg = f"expected an 'id' in the {context} response, got none"
        raise ValueError(msg)
    return int(raw)


def _require_name(role: dict[str, Any]) -> str:
    name = role.get("name")
    if name is None:
        msg = "custom repository role is missing its 'name'"
        raise ValueError(msg)
    return str(name)


def _summary(api: dict[str, Any]) -> dict[str, Any]:
    rules = api.get("rules") or []
    return {
        "target": api.get("target"),
        "enforcement": api.get("enforcement"),
        "rules": sorted(rule["type"] for rule in rules),
    }


_UNMATCHED = object()


def _declares_fork_sync(ruleset: Ruleset) -> bool:
    return any(
        isinstance(rule, UpdateRule)
        and "update_allows_fetch_and_merge" in rule.parameters.model_fields_set
        for rule in ruleset.rules
    )


def _with_unreported_fork_sync_as_false(current: dict[str, Any]) -> dict[str, Any]:
    rules = [
        {**rule, "parameters": {"update_allows_fetch_and_merge": False}}
        if rule["type"] == "update" and "parameters" not in rule
        else rule
        for rule in current.get("rules") or []
    ]
    return {**current, "rules": rules}


def _matches(desired: dict[str, Any], current: dict[str, Any]) -> bool:
    return not any(_differences(desired, current))


def _differences(desired: dict[str, Any], current: dict[str, Any]) -> tuple[dict, dict]:
    live = _with_unreported_fork_sync_as_false(current)
    rest = {key: value for key, value in desired.items() if key != "rules"}
    before, after = _map_differences(rest, live)
    missing, extra = _unmatched(desired["rules"], live["rules"])
    if missing or extra:
        before["rules"], after["rules"] = _rule_differences(missing, extra)
    return before, after


def _map_differences(desired: dict[str, Any], current: dict[str, Any]) -> tuple[dict, dict]:
    before: dict[str, Any] = {}
    after: dict[str, Any] = {}
    for key, value in desired.items():
        live = current.get(key)
        if key in current and _satisfied(value, live):
            continue
        if isinstance(value, dict) and isinstance(live, dict):
            before[key], after[key] = _map_differences(value, live)
        else:
            before[key], after[key] = live, value
    return before, after


def _rule_differences(
    missing: list[dict[str, Any]], extra: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any]]:
    wanted = {rule["type"]: rule for rule in missing}
    live = {rule["type"]: rule for rule in extra}
    before, after = _map_differences(wanted, live)
    for kind, rule in live.items():
        if kind not in wanted:
            before[kind], after[kind] = rule, None
    return before, after


def _unmatched(desired: list[Any], current: list[Any]) -> tuple[list[Any], list[Any]]:
    missing: list[Any] = []
    remaining: list[Any] = list(current)
    for item in desired:
        match = next((c for c in remaining if _satisfied(item, c)), _UNMATCHED)
        if match is _UNMATCHED:
            missing.append(item)
        else:
            remaining.remove(match)
    return missing, remaining


def _satisfied(desired: object, current: object) -> bool:
    if isinstance(desired, dict):
        if not isinstance(current, dict):
            return False
        current_map: dict[Any, Any] = current
        return all(
            key in current_map and _satisfied(value, current_map[key])
            for key, value in desired.items()
        )
    if isinstance(desired, list):
        if not isinstance(current, list):
            return False
        return _unmatched(desired, current) == ([], [])
    return desired == current
