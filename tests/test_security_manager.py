# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the security posture manager."""

from __future__ import annotations

import httpx
import pytest
from conftest import FakeGitHub, make_repo

from repo_management.changes import Action
from repo_management.client import AsyncGitHubClient, ClientOptions, GitHubError
from repo_management.config import Security, SharedConfig
from repo_management.managers.security import SecurityManager

_BASE = "/repos/org/repo"


def _analysis(*, secret_scanning: str | None, push_protection: str | None) -> dict[str, object]:
    return {
        "secret_scanning": {"status": secret_scanning} if secret_scanning else None,
        "secret_scanning_push_protection": {"status": push_protection} if push_protection else None,
    }


async def test_no_security_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without a security section yields no changes."""
    assert await SecurityManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []


async def test_secret_scanning_and_push_protection(fake_gh: FakeGitHub) -> None:
    """Differing security_and_analysis fields batch into one PATCH without resending synced ones."""
    fake_gh.on("PATCH", _BASE, {})
    repo = make_repo(
        security_and_analysis=_analysis(secret_scanning="disabled", push_protection="enabled")
    )
    desired = SharedConfig(
        security=Security(secret_scanning=True, secret_scanning_push_protection=True)
    )

    changes = await SecurityManager().plan(fake_gh.client, repo, desired)

    assert len(changes) == 1
    assert changes[0].target == "security_and_analysis"
    assert changes[0].before == {"secret_scanning": "disabled"}
    assert changes[0].after == {"secret_scanning": "enabled"}
    await changes[0].apply()
    assert fake_gh.calls_to("PATCH", _BASE)[0].json_body == {
        "security_and_analysis": {"secret_scanning": {"status": "enabled"}}
    }


async def test_secret_scanning_in_sync_and_missing_feature(fake_gh: FakeGitHub) -> None:
    """In-sync fields produce no change; absent sub-objects treat current status as None."""
    synced = make_repo(
        security_and_analysis=_analysis(secret_scanning="enabled", push_protection="enabled")
    )
    assert (
        await SecurityManager().plan(
            fake_gh.client, synced, SharedConfig(security=Security(secret_scanning=True))
        )
        == []
    )

    absent = make_repo(security_and_analysis={"secret_scanning": None})
    changes = await SecurityManager().plan(
        fake_gh.client, absent, SharedConfig(security=Security(secret_scanning=True))
    )
    assert changes[0].before == {"secret_scanning": None}


async def test_vulnerability_alerts_enable_disable_and_sync(fake_gh: FakeGitHub) -> None:
    """204 means enabled, 404 means disabled; PUT enables and DELETE disables."""
    fake_gh.on("PUT", f"{_BASE}/vulnerability-alerts", None, status=204)
    fake_gh.on("DELETE", f"{_BASE}/vulnerability-alerts", None, status=204)

    # Default fake returns 404 -> disabled
    changes = await SecurityManager().plan(
        fake_gh.client, make_repo(), SharedConfig(security=Security(vulnerability_alerts=True))
    )
    assert (changes[0].target, changes[0].before, changes[0].after) == (
        "vulnerability_alerts",
        False,
        True,
    )
    await changes[0].apply()
    assert len(fake_gh.calls_to("PUT", f"{_BASE}/vulnerability-alerts")) == 1

    # 204 -> enabled
    fake_gh.on("GET", f"{_BASE}/vulnerability-alerts", None, status=204)
    assert (
        await SecurityManager().plan(
            fake_gh.client, make_repo(), SharedConfig(security=Security(vulnerability_alerts=True))
        )
        == []
    )
    disable = await SecurityManager().plan(
        fake_gh.client, make_repo(), SharedConfig(security=Security(vulnerability_alerts=False))
    )
    await disable[0].apply()
    assert len(fake_gh.calls_to("DELETE", f"{_BASE}/vulnerability-alerts")) == 1


async def test_automated_security_fixes_enable_disable_and_sync(fake_gh: FakeGitHub) -> None:
    """automated_security_fixes GETs enabled flag and PUT/DELETEs to toggle."""
    fake_gh.on("GET", f"{_BASE}/automated-security-fixes", {"enabled": False, "paused": False})
    fake_gh.on("PUT", f"{_BASE}/automated-security-fixes", None, status=204)
    fake_gh.on("DELETE", f"{_BASE}/automated-security-fixes", None, status=204)

    changes = await SecurityManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(security=Security(automated_security_fixes=True)),
    )
    assert (changes[0].target, changes[0].before, changes[0].after) == (
        "automated_security_fixes",
        False,
        True,
    )
    await changes[0].apply()
    assert len(fake_gh.calls_to("PUT", f"{_BASE}/automated-security-fixes")) == 1

    fake_gh.on("GET", f"{_BASE}/automated-security-fixes", {"enabled": True, "paused": False})
    assert (
        await SecurityManager().plan(
            fake_gh.client,
            make_repo(),
            SharedConfig(security=Security(automated_security_fixes=True)),
        )
        == []
    )
    disable = await SecurityManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(security=Security(automated_security_fixes=False)),
    )
    await disable[0].apply()
    assert len(fake_gh.calls_to("DELETE", f"{_BASE}/automated-security-fixes")) == 1


async def test_private_vulnerability_reporting_404_toggle_and_error(fake_gh: FakeGitHub) -> None:
    """PVR treats 404 as disabled, PUT/DELETEs on drift, and propagates non-404 errors."""
    url = f"{_BASE}/private-vulnerability-reporting"
    fake_gh.on("PUT", url, None, status=204)
    fake_gh.on("DELETE", url, None, status=204)

    # 404 + want False -> noop
    assert (
        await SecurityManager().plan(
            fake_gh.client,
            make_repo(),
            SharedConfig(security=Security(private_vulnerability_reporting=False)),
        )
        == []
    )
    # 404 + want True -> PUT
    enable = await SecurityManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(security=Security(private_vulnerability_reporting=True)),
    )
    assert (enable[0].before, enable[0].after) == (False, True)
    await enable[0].apply()
    assert len(fake_gh.calls_to("PUT", url)) == 1

    # 200 enabled -> False triggers DELETE
    fake_gh.on("GET", url, {"enabled": True})
    disable = await SecurityManager().plan(
        fake_gh.client,
        make_repo(),
        SharedConfig(security=Security(private_vulnerability_reporting=False)),
    )
    await disable[0].apply()
    assert len(fake_gh.calls_to("DELETE", url)) == 1

    # 403 propagates
    fake_gh.on("GET", url, {"message": "Forbidden"}, status=403)
    with pytest.raises(GitHubError):
        await SecurityManager().plan(
            fake_gh.client,
            make_repo(),
            SharedConfig(security=Security(private_vulnerability_reporting=True)),
        )


async def test_every_security_field_produces_a_change(fake_gh: FakeGitHub) -> None:
    """Every Security field is diffed by one of the four concurrent sub-checks."""
    repo = make_repo(
        security_and_analysis=_analysis(secret_scanning="disabled", push_protection="disabled")
    )
    fake_gh.on("GET", f"{_BASE}/automated-security-fixes", {"enabled": False})
    fake_gh.on("GET", f"{_BASE}/private-vulnerability-reporting", {"enabled": False})
    desired = Security(
        secret_scanning=True,
        secret_scanning_push_protection=True,
        vulnerability_alerts=True,
        automated_security_fixes=True,
        private_vulnerability_reporting=True,
    )

    changes = await SecurityManager().plan(fake_gh.client, repo, SharedConfig(security=desired))

    managed: set[str] = set()
    for change in changes:
        assert change.action is Action.UPDATE
        if change.target == "security_and_analysis":
            assert isinstance(change.after, dict)
            managed.update(str(k) for k in change.after)
        else:
            managed.add(change.target)
    assert managed == set(Security.model_fields)
    by_target = {c.target: c for c in changes}
    assert by_target["vulnerability_alerts"].wave == 0
    assert by_target["automated_security_fixes"].wave > by_target["vulnerability_alerts"].wave
    assert by_target["security_and_analysis"].wave > 0


async def test_vulnerability_alerts_non_json_error_raises_github_error() -> None:
    """Non-JSON 4xx bodies on GET /vulnerability-alerts raise GitHubError, not JSONDecodeError."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="<html>Forbidden</html>")

    async with AsyncGitHubClient(
        "tok",
        options=ClientOptions(base_backoff=0.0),
        transport=httpx.MockTransport(handler),
    ) as gh:
        with pytest.raises(GitHubError) as caught:
            await SecurityManager().plan(
                gh, make_repo(), SharedConfig(security=Security(vulnerability_alerts=True))
            )
    assert caught.value.status == 403
    assert "Forbidden" in str(caught.value.data)
