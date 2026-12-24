# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Canonical resolved-state diffing and git-baseline config loading."""

import io
import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from repo_management.config import (
    AppliedConfig,
    Config,
    ConfigError,
    Environment,
    SharedConfig,
    Webhook,
    _read_yaml,
    bare_repo_names,
    load_fleet,
    normalize_deploy_key,
)
from repo_management.managers.codeowners import render_codeowners
from repo_management.ruleset import UpdateRule

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from repo_management.base import Strict
    from repo_management.ruleset import Rule, Ruleset

# GitHub Actions passes an all-zero SHA as ``github.event.before`` on initial branch creation;
# treat it as an empty baseline so every declared repo is planned as new.
NULL_GIT_SHA = "0" * 40

_DEFAULT_BASE_CANDIDATES = ("origin/main", "origin/master", "main", "master")
_YAML_SUFFIXES = (".yml", ".yaml")
_LS_TREE_HEADER_FIELDS = 3  # "<mode> <type> <sha>"


@dataclass(frozen=True)
class FleetDiff:
    """Resolved-state diff between a baseline fleet and the current fleet."""

    targets: list[tuple[str, Config]]
    sections_by_repo: dict[str, frozenset[str] | None] | None
    unchanged_count: int
    all_names: list[str]


def _json_key(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _sorted_unique(items: Iterable[Any]) -> list[Any]:
    return [value for _, value in sorted({_json_key(item): item for item in items}.items())]


def _dump_item(item: Strict, exclude_key: str | None = None) -> dict[str, Any]:
    if getattr(item, "absent", False):
        return {"absent": True}
    exclude = {"absent"} | ({exclude_key} if exclude_key else set())
    return item.model_dump(exclude_none=True, exclude=exclude)


def _canonical_webhook(item: Webhook) -> dict[str, Any]:
    events = sorted(set(item.events))
    if item.absent:
        return {"url": item.url, "events": events, "absent": True}
    data = item.model_dump(exclude_none=True, exclude={"absent"})
    data["events"] = events
    return data


def _canonical_rule(rule: Rule) -> dict[str, Any]:
    data = rule.model_dump(exclude_none=True)
    if (
        isinstance(rule, UpdateRule)
        and "update_allows_fetch_and_merge" not in rule.parameters.model_fields_set
    ):
        # RulesetsManager distinguishes bare `{type: update}` from explicit
        # `update_allows_fetch_and_merge: false` via model_fields_set.
        data.pop("parameters", None)
    params = data.get("parameters")
    if isinstance(params, dict):
        for key, value in params.items():
            if isinstance(value, list):
                params[key] = _sorted_unique(value)
    return data


def _canonical_ruleset(ruleset: Ruleset) -> dict[str, Any]:
    if ruleset.absent:
        return {"absent": True}
    data = ruleset.model_dump(exclude_none=True, exclude={"name", "absent"})
    data["bypass_actors"] = _sorted_unique(
        {
            k: v
            for k, v in actor.items()
            if not (actor["actor_type"] == "OrganizationAdmin" and k == "actor_id")
        }
        for actor in data.get("bypass_actors", [])
    )
    ref_name = data["conditions"]["ref_name"]
    ref_name["include"] = sorted(set(ref_name["include"]))
    ref_name["exclude"] = sorted(set(ref_name["exclude"]))
    data["rules"] = sorted((_canonical_rule(rule) for rule in ruleset.rules), key=_json_key)
    return data


def _canonical_environment(env: Environment) -> dict[str, Any]:
    data = env.model_dump(exclude_none=True, exclude={"name", "secrets", "variables"})
    if "reviewers" in data:
        data["reviewers"] = _sorted_unique(
            {k: v.casefold() if k in {"login", "slug"} else v for k, v in rev.items()}
            for rev in data["reviewers"]
        )
    policy = data.get("deployment_branch_policy")
    if isinstance(policy, dict) and "patterns" in policy:
        policy["patterns"] = _sorted_unique(policy["patterns"])
    data["secrets"] = {s.name.upper(): _dump_item(s, "name") for s in env.secrets or []}
    data["variables"] = {v.name.upper(): _dump_item(v, "name") for v in env.variables or []}
    return data


def _canonical_settings(config: SharedConfig) -> dict[str, Any] | None:
    if config.settings is None:
        return None
    dumped = config.settings.model_dump(exclude_none=True)
    if dumped.get("private") is False:
        # `private: false` == `visibility: public`; keep `private: true` distinct (org `internal`).
        dumped.pop("private")
        dumped["visibility"] = "public"
    if "topics" in dumped:
        dumped["topics"] = sorted(dumped["topics"])
    return dumped or None


def _canonical_actions(config: SharedConfig) -> dict[str, Any] | None:
    if config.actions is None:
        return None
    dumped = config.actions.model_dump(exclude_none=True)
    selected = dumped.get("selected_actions")
    if isinstance(selected, dict) and "patterns_allowed" in selected:
        selected["patterns_allowed"] = sorted(set(selected["patterns_allowed"]))
    if dumped.get("fork_pr_workflows_private_repos") == {}:
        dumped.pop("fork_pr_workflows_private_repos")
    return dumped or None


def _canonical_mode_section[T](
    items: list[T] | None,
    mode: str,
    build_map: Callable[[list[T]], dict[Any, Any]],
    *,
    empty_add_only_is_noop: bool = True,
) -> tuple[str, dict[Any, Any]] | None:
    if items is None or (empty_add_only_is_noop and mode == "add-only" and not items):
        return None
    return (mode, build_map(items))


def canonical_sections(config: SharedConfig) -> dict[str, Any]:
    """Return a canonical, order-normalized map from manager domain to desired section state."""
    rendered_co = (
        None
        if config.codeowners is None
        else render_codeowners(config.codeowners, config.codeowners_header)
    )
    return {
        "settings": _canonical_settings(config),
        "actions": _canonical_actions(config),
        "security": (config.security.model_dump(exclude_none=True) or None)
        if config.security is not None
        else None,
        "rulesets": _canonical_mode_section(
            config.rulesets,
            config.rulesets_mode,
            lambda items: {item.name: _canonical_ruleset(item) for item in items},
        ),
        "labels": _canonical_mode_section(
            config.labels,
            config.labels_mode,
            lambda items: {item.name.casefold(): _dump_item(item) for item in items},
        ),
        "collaborators": _canonical_mode_section(
            config.collaborators,
            config.collaborators_mode,
            lambda items: {
                item.username.casefold(): _dump_item(item, "username") for item in items
            },
        ),
        # TeamsManager rejects `teams: []` on personal repos, so keep empty add-only distinct.
        "teams": _canonical_mode_section(
            config.teams,
            config.teams_mode,
            lambda items: {item.slug.casefold(): _dump_item(item, "slug") for item in items},
            empty_add_only_is_noop=False,
        ),
        "codeowners": None
        if config.codeowners is None
        else (("delete",) if rendered_co is None else ("content", rendered_co)),
        "webhooks": None
        if not config.webhooks
        else sorted((_canonical_webhook(w) for w in config.webhooks), key=_json_key),
        "deploy_keys": _canonical_mode_section(
            config.deploy_keys,
            config.deploy_keys_mode,
            lambda items: {normalize_deploy_key(i.key): _dump_item(i, "key") for i in items},
        ),
        "autolinks": _canonical_mode_section(
            config.autolinks,
            config.autolinks_mode,
            lambda items: {item.key_prefix: _dump_item(item, "key_prefix") for item in items},
        ),
        "pages": None
        if config.pages is None
        else (
            {"enabled": False}
            if not config.pages.enabled
            else config.pages.model_dump(exclude_none=True)
        ),
        "secrets": None
        if not config.secrets
        else {item.name.upper(): _dump_item(item, "name") for item in config.secrets},
        "variables": None
        if not config.variables
        else {item.name.upper(): _dump_item(item, "name") for item in config.variables},
        "environments": None
        if config.environments is None
        else {item.name.casefold(): _canonical_environment(item) for item in config.environments},
    }


def diff_fleets(
    current: Sequence[AppliedConfig],
    baseline: Sequence[AppliedConfig],
    *,
    force_secrets: bool = False,
) -> FleetDiff:
    """Compare resolved per-repo configs in ``current`` against ``baseline``."""
    baseline_by_repo = {
        repo.casefold(): sections
        for item in baseline
        for sections in (canonical_sections(item.config),)
        for repo in item.config.repos
    }
    targets: list[tuple[str, Config]] = []
    sections_by_repo: dict[str, frozenset[str] | None] = {}
    all_names: list[str] = []
    unchanged = 0

    for item in current:
        new_sections = canonical_sections(item.config)
        for repo in item.config.repos:
            all_names.append(repo)
            key = repo.casefold()
            old_sections = baseline_by_repo.get(key)
            if old_sections is None:
                targets.append((repo, item.config))
                sections_by_repo[key] = None
                continue
            changed = {
                domain
                for domain, new_val in new_sections.items()
                if new_val is not None and new_val != old_sections[domain]
            }
            if force_secrets:
                if new_sections["secrets"] is not None:
                    changed.add("secrets")
                if any(env.secrets for env in item.config.environments or []):
                    changed.add("environments")
                if any(
                    not hook.absent and hook.secret_from_env is not None
                    for hook in item.config.webhooks or []
                ):
                    changed.add("webhooks")
            if changed:
                targets.append((repo, item.config))
                sections_by_repo[key] = frozenset(changed)
            else:
                unchanged += 1

    return FleetDiff(targets, sections_by_repo, unchanged, all_names)


def _run_git(
    args: Sequence[str], *, cwd: Path, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    git = shutil.which("git")
    if git is None:
        msg = "git executable not found on PATH"
        raise ConfigError(msg)
    return subprocess.run(  # noqa: S603 — executable resolved via shutil.which("git")
        [git, *args], cwd=cwd, input=input_bytes, capture_output=True, check=False
    )


def _find_repo_root(config_dir: Path) -> tuple[Path, PurePosixPath]:
    resolved = config_dir.resolve()
    result = _run_git(
        ["rev-parse", "--show-toplevel"], cwd=resolved if resolved.is_dir() else resolved.parent
    )
    if result.returncode != 0:
        msg = (
            f"{config_dir} is not inside a git repository — "
            "pass --drift to check every repo without git diffing"
        )
        raise ConfigError(msg)
    root = Path(result.stdout.decode("utf-8").strip()).resolve()
    try:
        rel = resolved.relative_to(root)
    except ValueError as exc:
        msg = (
            f"{config_dir} is outside git repository {root} — "
            "pass --drift to check every repo without git diffing"
        )
        raise ConfigError(msg) from exc
    return root, PurePosixPath(rel.as_posix())


def _verify_commit(repo_root: Path, ref: str) -> str | None:
    if not ref or ref.startswith("-") or "\0" in ref:
        return None
    res = _run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo_root)
    return res.stdout.decode("utf-8").strip() if res.returncode == 0 else None


def resolve_base_ref(repo_root: Path, base: str | None) -> str:
    """Resolve ``base`` (or the repository's default branch) to a git commit SHA."""
    if base is not None:
        if base == NULL_GIT_SHA:
            return NULL_GIT_SHA
        if base.startswith("-") or "\0" in base:
            msg = f"invalid baseline git ref {base!r}"
            raise ConfigError(msg)
        commit = _verify_commit(repo_root, base)
        if commit is None:
            msg = (
                f"baseline git ref {base!r} not found — fetch it first "
                "(e.g. 'git fetch origin <branch>') or pass --drift to check every repo"
            )
            raise ConfigError(msg)
        return commit

    sym = _run_git(
        ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], cwd=repo_root
    )
    origin_head = sym.stdout.decode("utf-8").strip() if sym.returncode == 0 else ""
    candidates = [
        *([origin_head] if origin_head else []),
        *(c for c in _DEFAULT_BASE_CANDIDATES if c != origin_head),
    ]
    for candidate in candidates:
        if (commit := _verify_commit(repo_root, candidate)) is not None:
            return commit
    msg = (
        f"cannot resolve a baseline git ref (tried {', '.join(candidates)}) — fetch the base "
        "branch, pass --base <ref>, or pass --drift to check every repo"
    )
    raise ConfigError(msg)


def _baseline_yaml_entries(
    repo_root: Path, commit: str, rel_dir: PurePosixPath
) -> list[tuple[str, str]]:
    """Return ``(posix_path, blob_sha)`` for every regular YAML file in ``commit``."""
    listed = _run_git(["ls-tree", "-r", "-z", commit], cwd=repo_root)
    if listed.returncode != 0:
        return []
    entries: list[tuple[str, str]] = []
    has_direct = False
    for raw in listed.stdout.split(b"\0"):
        if not raw:
            continue
        meta, _, raw_path = raw.partition(b"\t")
        parts = meta.decode("utf-8", errors="replace").split()
        if len(parts) < _LS_TREE_HEADER_FIELDS or parts[1] != "blob":
            continue
        path = raw_path.decode("utf-8")
        if not path.endswith(_YAML_SUFFIXES):
            continue
        in_dir = PurePosixPath(path).parent == rel_dir
        if parts[0] not in {"100644", "100755"}:
            if in_dir:
                msg = (
                    f"baseline config {path!r} is not a regular file (git mode {parts[0]}) — "
                    "pass --drift to check every repo without comparing to baseline"
                )
                raise ConfigError(msg)
            continue
        entries.append((path, parts[2]))
        has_direct = has_direct or in_dir
    return entries if has_direct else []


def load_fleet_at_ref(config_dir: Path, base: str | None = None) -> list[AppliedConfig]:
    """Load and validate the resolved fleet configuration at git ref ``base``."""
    repo_root, rel_dir = _find_repo_root(config_dir)
    commit = resolve_base_ref(repo_root, base)
    if commit == NULL_GIT_SHA:
        return []

    entries = _baseline_yaml_entries(repo_root, commit, rel_dir)
    if not entries:
        return []

    batch = _run_git(
        ["cat-file", "--batch"],
        cwd=repo_root,
        input_bytes="\n".join(sha for _, sha in entries).encode("utf-8") + b"\n",
    )
    if batch.returncode != 0:
        msg = f"failed to read baseline blobs at {base or commit[:12]} — pass --drift to skip diff"
        raise ConfigError(msg)

    with tempfile.TemporaryDirectory(prefix="repo-management-base-") as tmp:
        tmp_root = Path(tmp).resolve()
        stream = io.BytesIO(batch.stdout)
        for posix_path, _ in entries:
            header = stream.readline().decode("utf-8").split()
            content = stream.read(int(header[2]))
            stream.read(1)  # trailing LF after blob payload
            dest = (tmp_root / posix_path).resolve()
            if not dest.is_relative_to(tmp_root):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)

        target_dir = tmp_root if rel_dir == PurePosixPath(".") else tmp_root / rel_dir
        try:
            yaml_files = sorted(p for p in target_dir.iterdir() if p.suffix in _YAML_SUFFIXES)
            if not any("repos" in _read_yaml(path) for path in yaml_files):
                return []
            return load_fleet(target_dir, root=tmp_root)
        except ConfigError as exc:
            msg = (
                f"failed to load baseline config at {base or commit[:12]}: {exc} — "
                "pass --drift to check every repo without comparing to baseline"
            )
            raise ConfigError(msg) from exc


def changed_fleet(
    config_dir: Path, *, base: str | None = None, force_secrets: bool = False
) -> FleetDiff:
    """Load the current fleet and baseline fleet at ``base``, returning their resolved diff."""
    return diff_fleets(
        load_fleet(config_dir), load_fleet_at_ref(config_dir, base), force_secrets=force_secrets
    )


def changed_repo_names(config_dir: Path, *, base: str | None = None) -> list[str]:
    """Changed managed repos as bare names, for scoping a GitHub App token's ``repositories:``."""
    return bare_repo_names(name for name, _ in changed_fleet(config_dir, base=base).targets)
