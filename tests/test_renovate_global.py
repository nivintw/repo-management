# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Contract between ``.github/renovate-global.json`` and ``scripts/refresh-binary-checksums.sh``."""

from __future__ import annotations

import json
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
GLOBAL_CONFIG = _REPO_ROOT / ".github" / "renovate-global.json"
REFRESH_SCRIPT = _REPO_ROOT / "scripts" / "refresh-binary-checksums.sh"


def _config() -> dict:
    return json.loads(GLOBAL_CONFIG.read_text(encoding="utf-8"))


def test_base_ref_arms_the_tamper_gate_and_is_not_overridable() -> None:
    """BASE_REF comes only from admin customEnvVariables, never allowedEnv."""
    config = _config()
    assert config["customEnvVariables"]["BASE_REF"] == "origin/HEAD"
    assert "BASE_REF" not in config.get("allowedEnv", [])


def test_refresh_script_is_allowlisted_present_and_reads_base_ref() -> None:
    """The allowlisted postUpgradeTask script exists and consumes BASE_REF."""
    patterns = _config()["allowedCommands"]
    assert any("refresh-binary-checksums" in pattern for pattern in patterns)
    assert REFRESH_SCRIPT.is_file(), f"allowlisted postUpgradeTask script missing: {REFRESH_SCRIPT}"
    assert "BASE_REF" in REFRESH_SCRIPT.read_text(encoding="utf-8")
