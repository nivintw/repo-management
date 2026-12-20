# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for fleet config discovery/loading and the vault secret invariant."""

from __future__ import annotations

from pathlib import Path

import pytest

from repo_management.config import (
    ConfigError,
    Secret,
    fleet_repo_names,
    fleet_repos,
    load_config,
    load_fleet,
)

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


def _names(items: list[Secret] | None) -> set[str]:
    """The names a config keeps present (``absent`` entries are being deleted)."""
    return {item.name for item in items or [] if not item.absent}


def test_repo_management_vault_holds_every_injected_secret() -> None:
    """The source repo's own config must retain every value_from_env secret any config injects."""
    vault = load_config(CONFIG_DIR / "repo-management.yml")

    assert vault.repos == ["nivintw/repo-management"]
    assert vault.settings is not None
    assert vault.settings.private is False

    configs = [item.config for item in load_fleet(CONFIG_DIR)]
    injected = {
        secret.value_from_env
        for config in configs
        for secret in config.all_secrets()
        if secret.value_from_env is not None
    }
    missing = injected - _names(vault.secrets)
    assert missing == set(), f"vault is missing injected secrets: {missing}"


def test_fleet_repos_errors_on_empty_dir(tmp_path: Path) -> None:
    """An empty config dir is an error, not a silently-empty (fleet-wiping) filter."""
    with pytest.raises(ConfigError, match="declares repos"):
        fleet_repos(tmp_path)


def test_fleet_repo_names_strips_owner_for_a_single_owner_fleet() -> None:
    """fleet_repo_names returns the fleet as bare, owner-stripped names (token scope)."""
    full = fleet_repos(CONFIG_DIR)
    names = fleet_repo_names(CONFIG_DIR)

    assert "repo-management" in names
    assert all("/" not in name for name in names), names
    # Same membership as fleet_repos, just owner-stripped.
    assert names == [repo.split("/", 1)[1] for repo in full]


def test_fleet_repo_names_rejects_multi_owner_fleet(tmp_path: Path) -> None:
    """A multi-owner fleet can't scope a per-owner App token — fail loud, never scope it wrong."""
    (tmp_path / "a.yml").write_text("repos:\n  - alice/svc\n", encoding="utf-8")
    (tmp_path / "b.yml").write_text("repos:\n  - bob/svc\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="single-owner fleet"):
        fleet_repo_names(tmp_path)


def _write(directory: Path, name: str, text: str) -> None:
    (directory / name).write_text(text, encoding="utf-8")


def test_load_fleet_applies_files_with_repos_whatever_the_extension(tmp_path: Path) -> None:
    """A file is applied when it declares ``repos:``; ``.yml`` and ``.yaml`` count the same."""
    _write(tmp_path, "base.yml", "settings: {has_wiki: false}\n")
    _write(tmp_path, "a.yaml", "extends: base.yml\nrepos: [o/a]\n")
    _write(tmp_path, "b.yml", "repos: [o/b]\n")
    _write(tmp_path, "notes.txt", "repos: [o/ignored]\n")

    fleet = load_fleet(tmp_path)

    assert [(item.path.name, item.config.repos) for item in fleet] == [
        ("a.yaml", ["o/a"]),
        ("b.yml", ["o/b"]),
    ]
    assert fleet[0].config.settings is not None
    assert fleet[0].config.settings.has_wiki is False


def test_load_fleet_does_not_inherit_repos_from_an_extended_file(tmp_path: Path) -> None:
    """Extending an applied file takes its settings, not its repos."""
    _write(tmp_path, "public.yml", "settings: {private: false}\nrepos: [o/a]\n")
    _write(tmp_path, "pkg.yml", "extends: public.yml\nrepos: [o/pkg]\n")

    fleet = {item.path.name: item.config for item in load_fleet(tmp_path)}

    assert fleet["pkg.yml"].repos == ["o/pkg"]
    assert fleet["pkg.yml"].settings is not None
    assert fleet["pkg.yml"].settings.private is False
    assert fleet["public.yml"].repos == ["o/a"]


def test_load_fleet_rejects_a_repo_listed_in_two_files(tmp_path: Path) -> None:
    """Two files listing one repo would give it two sets of settings; both files are named."""
    _write(tmp_path, "a.yml", "repos: [o/x]\n")
    _write(tmp_path, "b.yml", "repos: [o/x]\n")

    with pytest.raises(ConfigError, match=r"o/x is listed in both .*a\.yml and .*b\.yml"):
        load_fleet(tmp_path)


def test_load_fleet_fails_on_any_broken_file(tmp_path: Path) -> None:
    """Every file is loaded up front; one that doesn't parse stops the run with its own error."""
    _write(tmp_path, "a.yml", "repos: [o/a]\n")
    _write(tmp_path, "broken.yml", "repos: [o/b\n")

    with pytest.raises(ConfigError, match=r"broken\.yml"):
        load_fleet(tmp_path)


def test_load_fleet_reports_a_missing_directory(tmp_path: Path) -> None:
    """A config directory that doesn't exist is a config error."""
    with pytest.raises(ConfigError, match="cannot read config directory"):
        load_fleet(tmp_path / "nope")


def test_load_fleet_rejects_a_case_variant_duplicate(tmp_path: Path) -> None:
    """GitHub repo names ignore case, so Owner/Repo and owner/repo are the same repo."""
    _write(tmp_path, "a.yml", "repos: [Owner/Repo]\n")
    _write(tmp_path, "b.yml", "repos: [owner/repo]\n")

    with pytest.raises(ConfigError, match=r"owner/repo is listed in both .*a\.yml and .*b\.yml"):
        load_fleet(tmp_path)


def test_load_fleet_names_a_repo_listed_twice_in_one_file(tmp_path: Path) -> None:
    """A repo listed twice in one file is named with that one file."""
    _write(tmp_path, "a.yml", "repos: [o/x, o/x]\n")

    with pytest.raises(ConfigError, match=r"o/x is listed twice in .*a\.yml"):
        load_fleet(tmp_path)


def test_load_fleet_rejects_a_file_that_is_neither_applied_nor_extended(tmp_path: Path) -> None:
    """A file with no repos: that nothing extends is a mistake, e.g. a misspelled key."""
    _write(tmp_path, "a.yml", "repos: [o/a]\n")
    _write(tmp_path, "new.yml", "repo: [o/b]\n")

    with pytest.raises(ConfigError, match=r"new\.yml declares no repos:, no applied config"):
        load_fleet(tmp_path)


def test_load_fleet_rejects_a_file_that_inherits_repos_without_declaring_them(
    tmp_path: Path,
) -> None:
    """Settings in a file that only inherits repos: would never apply, so it's an error."""
    _write(tmp_path, "fleet.yml", "repos: [o/a]\n")
    _write(tmp_path, "hardening.yml", "extends: fleet.yml\nsettings: {has_wiki: false}\n")

    with pytest.raises(ConfigError, match=r"hardening\.yml declares no repos:"):
        load_fleet(tmp_path)


def test_load_fleet_accepts_a_projects_board_config(tmp_path: Path) -> None:
    """A Projects board config can live alongside the repo configs."""
    _write(tmp_path, "a.yml", "repos: [o/a]\n")
    board = (CONFIG_DIR / "projects.yml").read_text(encoding="utf-8")
    _write(tmp_path, "projects.yml", board)

    assert [item.path.name for item in load_fleet(tmp_path)] == ["a.yml"]


def test_load_fleet_shows_why_a_board_config_is_invalid(tmp_path: Path) -> None:
    """A typo in the board config surfaces the schema error, not just 'not a board config'."""
    _write(tmp_path, "a.yml", "repos: [o/a]\n")
    board = (CONFIG_DIR / "projects.yml").read_text(encoding="utf-8")
    _write(tmp_path, "projects.yml", board.replace("fields:", "fieldz:"))

    with pytest.raises(ConfigError, match=r"fieldz"):
        load_fleet(tmp_path)


def test_load_fleet_rejects_repos_with_every_entry_commented_out(tmp_path: Path) -> None:
    """A repos: key whose entries are all commented out is an error naming the file."""
    _write(tmp_path, "a.yml", "repos: [o/a]\n")
    _write(tmp_path, "b.yml", "repos:\n#  - o/b\n")

    with pytest.raises(ConfigError, match=r"b\.yml"):
        load_fleet(tmp_path)


def test_load_fleet_needs_at_least_one_applied_file(tmp_path: Path) -> None:
    """A directory holding only bases applies to nothing, which is an error."""
    _write(tmp_path, "base.yml", "settings: {has_wiki: false}\n")

    with pytest.raises(ConfigError, match="declares repos"):
        load_fleet(tmp_path)
