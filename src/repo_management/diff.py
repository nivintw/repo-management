# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Resolved-state fleet diffing and pure-git baseline config loading."""

import io
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from repo_management.config import (
    AppliedConfig,
    Config,
    ConfigError,
    SharedConfig,
    bare_repo_names,
    load_fleet,
)
from repo_management.managers import build_managers

if TYPE_CHECKING:
    from collections.abc import Sequence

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


def _section_state(config: SharedConfig, domain: str) -> object:
    """Return a domain's comparable state using Pydantic's own frozen/frozenset equality."""
    val = getattr(config, domain)
    mode = getattr(config, f"{domain}_mode", None)
    if (
        val is None
        or (mode == "add-only" and not val and domain != "teams")
        or (domain in {"webhooks", "secrets", "variables"} and not val)
    ):
        return None
    if domain == "codeowners":
        return ("delete",) if not val else (config.codeowners_header, val)
    return (mode, val) if mode is not None else val


def _forced_secret_domains(config: SharedConfig) -> set[str]:
    forced: set[str] = set()
    if config.secrets:
        forced.add("secrets")
    if any(env.secrets for env in config.environments or ()):
        forced.add("environments")
    if any(not h.absent and h.secret_from_env is not None for h in config.webhooks or ()):
        forced.add("webhooks")
    return forced


def diff_fleets(
    current: Sequence[AppliedConfig],
    baseline: Sequence[AppliedConfig],
    *,
    force_secrets: bool = False,
) -> FleetDiff:
    """Compare resolved per-repo configs in ``current`` against ``baseline``."""
    domains = [m.domain for m in build_managers()]
    baseline_by_repo = {
        repo.casefold(): {d: _section_state(item.config, d) for d in domains}
        for item in baseline
        for repo in item.config.repos
    }
    targets: list[tuple[str, Config]] = []
    sections_by_repo: dict[str, frozenset[str] | None] = {}
    all_names: list[str] = []
    unchanged = 0

    for item in current:
        new_sections = {d: _section_state(item.config, d) for d in domains}
        forced = _forced_secret_domains(item.config) if force_secrets else set()
        for repo in item.config.repos:
            all_names.append(repo)
            key = repo.casefold()
            old = baseline_by_repo.get(key)
            if old is None:
                targets.append((repo, item.config))
                sections_by_repo[key] = None
                continue
            changed = {d for d, v in new_sections.items() if v is not None and v != old[d]} | forced
            if changed:
                targets.append((repo, item.config))
                sections_by_repo[key] = frozenset(changed)
            else:
                unchanged += 1

    return FleetDiff(targets, sections_by_repo, unchanged, all_names)


def _git(
    args: Sequence[str], *, cwd: Path, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    git = shutil.which("git")
    if git is None:
        msg = "git executable not found on PATH"
        raise ConfigError(msg)
    return subprocess.run(  # noqa: S603 — executable resolved via shutil.which("git")
        [git, *args], cwd=cwd, input=input_bytes, capture_output=True, check=False
    )


def _verify_commit(repo_root: Path, ref: str) -> str | None:
    if not ref or ref.startswith("-") or "\0" in ref:
        return None
    res = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo_root)
    return res.stdout.decode("utf-8").strip() if res.returncode == 0 else None


def _fetch_commit(repo_root: Path, ref: str) -> str | None:
    remote = ref.removeprefix("origin/")
    if not remote or remote.startswith("-") or ":" in remote or "\0" in remote:
        return None
    res = _git(["fetch", "--no-tags", "--depth=1", "origin", remote], cwd=repo_root)
    return _verify_commit(repo_root, "FETCH_HEAD") if res.returncode == 0 else None


def resolve_base_ref(repo_root: Path, base: str | None) -> str:
    """Resolve ``base`` (or the repository's default branch) to a git commit SHA."""
    if base is not None:
        if base == NULL_GIT_SHA:
            return NULL_GIT_SHA
        if base.startswith("-") or "\0" in base:
            msg = f"invalid baseline git ref {base!r}"
            raise ConfigError(msg)
        if commit := (_verify_commit(repo_root, base) or _fetch_commit(repo_root, base)):
            return commit
        msg = f"baseline git ref {base!r} not found — fetch it first or pass --drift"
        raise ConfigError(msg)

    sym = _git(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], cwd=repo_root)
    origin_head = sym.stdout.decode("utf-8").strip() if sym.returncode == 0 else ""
    candidates = list(
        dict.fromkeys([*([origin_head] if origin_head else []), *_DEFAULT_BASE_CANDIDATES])
    )
    for fn in (_verify_commit, _fetch_commit):
        for candidate in candidates:
            if (commit := fn(repo_root, candidate)) is not None:
                return commit
    msg = f"cannot resolve baseline ref (tried {', '.join(candidates)}) — pass --base or --drift"
    raise ConfigError(msg)


def _baseline_yaml_entries(
    repo_root: Path, commit: str, rel_dir: PurePosixPath
) -> list[tuple[str, str]]:
    listed = _git(["ls-tree", "-r", "-z", commit], cwd=repo_root)
    if listed.returncode != 0:
        msg = f"failed to list baseline tree at {commit[:12]} — pass --drift"
        raise ConfigError(msg)
    entries: list[tuple[str, str]] = []
    has_direct = False
    for raw in listed.stdout.split(b"\0"):
        if not raw:
            continue
        meta, _, raw_path = raw.partition(b"\t")
        parts = meta.decode("utf-8", errors="replace").split()
        path = raw_path.decode("utf-8")
        if (
            len(parts) < _LS_TREE_HEADER_FIELDS
            or parts[1] != "blob"
            or not path.endswith(_YAML_SUFFIXES)
        ):
            continue
        in_dir = PurePosixPath(path).parent == rel_dir
        if parts[0] not in {"100644", "100755"}:
            if in_dir:
                msg = f"baseline {path!r} is not a regular file (mode {parts[0]}) — pass --drift"
                raise ConfigError(msg)
            continue
        entries.append((path, parts[2]))
        has_direct = has_direct or in_dir
    return entries if has_direct else []


def load_fleet_at_ref(config_dir: Path, base: str | None = None) -> list[AppliedConfig]:
    """Load and validate the resolved fleet configuration at git ref ``base``."""
    resolved = config_dir.resolve()
    top = _git(
        ["rev-parse", "--show-toplevel"], cwd=resolved if resolved.is_dir() else resolved.parent
    )
    if top.returncode != 0:
        msg = f"{config_dir} is not inside a git repository — pass --drift to check every repo"
        raise ConfigError(msg)
    repo_root = Path(top.stdout.decode("utf-8").strip()).resolve()
    try:
        rel_dir = PurePosixPath(resolved.relative_to(repo_root).as_posix())
    except ValueError as exc:
        msg = f"{config_dir} is outside git repository {repo_root} — pass --drift"
        raise ConfigError(msg) from exc

    commit = resolve_base_ref(repo_root, base)
    if commit == NULL_GIT_SHA or not (
        entries := _baseline_yaml_entries(repo_root, commit, rel_dir)
    ):
        return []

    batch = _git(
        ["cat-file", "--batch"],
        cwd=repo_root,
        input_bytes="\n".join(sha for _, sha in entries).encode("utf-8") + b"\n",
    )
    if batch.returncode != 0:
        msg = f"failed to read baseline blobs at {base or commit[:12]} — pass --drift"
        raise ConfigError(msg)

    with tempfile.TemporaryDirectory(prefix="repo-management-base-") as tmp:
        tmp_root = Path(tmp).resolve()
        stream = io.BytesIO(batch.stdout)
        for posix_path, _ in entries:
            header = stream.readline().decode("utf-8", errors="replace").split()
            if len(header) < _LS_TREE_HEADER_FIELDS or header[1] != "blob":
                msg = (
                    f"failed to read baseline blob {posix_path!r} at {base or commit[:12]} — "
                    "pass --drift"
                )
                raise ConfigError(msg)
            size = int(header[2])
            content = stream.read(size)
            stream.read(1)
            dest = (tmp_root / posix_path).resolve()
            if dest.is_relative_to(tmp_root):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
        target_dir = tmp_root if rel_dir == PurePosixPath(".") else tmp_root / rel_dir
        try:
            return load_fleet(target_dir, root=tmp_root, allow_empty=True)
        except ConfigError as exc:
            msg = f"failed to load baseline config at {base or commit[:12]}: {exc} — pass --drift"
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
