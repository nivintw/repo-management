# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the variables manager."""

from __future__ import annotations

import pytest
from conftest import FakeGitHub, make_repo

from repo_management.changes import Action
from repo_management.config import SharedConfig, Variable
from repo_management.managers.variables import VariablesManager

_BASE = "/repos/org/repo/actions/variables"


def _var(name: str, value: str) -> dict[str, object]:
    return {"name": name, "value": value}


async def test_no_variables_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without a variables section yields no changes."""
    assert await VariablesManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []


async def test_empty_variables_section_skips_the_api(fake_gh: FakeGitHub) -> None:
    """An empty list manages nothing, so live variables aren't listed."""
    assert (
        await VariablesManager().plan(fake_gh.client, make_repo(), SharedConfig(variables=[])) == []
    )
    assert fake_gh.calls == []


async def test_new_variable_produces_create(fake_gh: FakeGitHub) -> None:
    """A missing variable yields CREATE showing its value."""
    fake_gh.on("GET", _BASE, {"variables": []})
    fake_gh.on("POST", _BASE, None, status=201)
    desired = SharedConfig(variables=[Variable(name="REGION", value="us-east-1")])

    changes = await VariablesManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    change = changes[0]
    assert (change.action, change.target, change.before, change.after, change.secret) == (
        Action.CREATE,
        "variable:REGION",
        None,
        "us-east-1",
        False,
    )
    assert "us-east-1" in change.describe()
    await change.apply()
    assert fake_gh.calls_to("POST", _BASE)[0].json_body == {"name": "REGION", "value": "us-east-1"}


async def test_unchanged_variable_is_noop(fake_gh: FakeGitHub) -> None:
    """A variable whose value already matches yields no change."""
    fake_gh.on("GET", _BASE, {"variables": [_var("REGION", "us-east-1")]})
    desired = SharedConfig(variables=[Variable(name="REGION", value="us-east-1")])
    assert await VariablesManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_changed_variable_produces_update(fake_gh: FakeGitHub) -> None:
    """A variable whose value differs yields UPDATE calling PATCH."""
    fake_gh.on("GET", _BASE, {"variables": [_var("REGION", "us-east-1")]})
    fake_gh.on("PATCH", f"{_BASE}/REGION", None, status=204)
    desired = SharedConfig(variables=[Variable(name="REGION", value="eu-west-2")])

    changes = await VariablesManager().plan(fake_gh.client, make_repo(), desired)

    assert (changes[0].action, changes[0].before, changes[0].after) == (
        Action.UPDATE,
        "us-east-1",
        "eu-west-2",
    )
    await changes[0].apply()
    assert fake_gh.calls_to("PATCH", f"{_BASE}/REGION")[0].json_body == {
        "name": "REGION",
        "value": "eu-west-2",
    }


async def test_variable_value_from_env_is_resolved(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A variable sourced from env resolves at plan time."""
    monkeypatch.setenv("DEPLOY_REGION", "ap-south-1")
    fake_gh.on("GET", _BASE, {"variables": []})
    fake_gh.on("POST", _BASE, None, status=201)
    desired = SharedConfig(variables=[Variable(name="REGION", value_from_env="DEPLOY_REGION")])

    changes = await VariablesManager().plan(fake_gh.client, make_repo(), desired)
    assert changes[0].after == "ap-south-1"
    await changes[0].apply()
    assert fake_gh.calls_to("POST", _BASE)[0].json_body == {"name": "REGION", "value": "ap-south-1"}


async def test_unresolvable_variable_is_a_diagnostic_not_a_crash(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unresolvable variable becomes a diagnostic without hiding other changes."""
    monkeypatch.delenv("VAR_SRC", raising=False)
    fake_gh.on("GET", _BASE, {"variables": [_var("STALE", "old")]})
    desired = SharedConfig(
        variables=[
            Variable(name="REGION", value_from_env="VAR_SRC"),
            Variable(name="STALE", absent=True),
        ]
    )

    changes = await VariablesManager().plan(fake_gh.client, make_repo(), desired)

    by_target = {c.target: c for c in changes}
    assert by_target["variable:STALE"].action is Action.DELETE
    problem = by_target["variable:REGION"]
    assert problem.unresolved
    assert problem.describe().startswith("! [variables] variable:REGION:")
    with pytest.raises(RuntimeError):
        await problem.apply()


async def test_unlisted_variable_is_untouched(fake_gh: FakeGitHub) -> None:
    """Unlisted variables are never deleted."""
    fake_gh.on("GET", _BASE, {"variables": [_var("OTHER", "old")]})
    desired = SharedConfig(variables=[Variable(name="WANTED", value="v")])
    changes = await VariablesManager().plan(fake_gh.client, make_repo(), desired)
    assert {c.target: c.action for c in changes} == {"variable:WANTED": Action.CREATE}


async def test_absent_variable_deleted_and_case_insensitive(fake_gh: FakeGitHub) -> None:
    """absent: true deletes existing variables matched case-insensitively."""
    fake_gh.on("GET", _BASE, {"variables": [_var("REGION", "us")]})
    fake_gh.on("DELETE", f"{_BASE}/REGION", None, status=204)
    with pytest.warns(UserWarning, match="absent: true"):
        desired = SharedConfig(
            variables=[Variable(name="region", value_from_env="UNSET_VAR", absent=True)]
        )

    [change] = await VariablesManager().plan(fake_gh.client, make_repo(), desired)
    assert (change.action, change.target, change.before, change.after) == (
        Action.DELETE,
        "variable:REGION",
        "us",
        None,
    )
    await change.apply()
    assert len(fake_gh.calls_to("DELETE", f"{_BASE}/REGION")) == 1


async def test_absent_variable_missing_is_noop(fake_gh: FakeGitHub) -> None:
    """absent: true on a nonexistent variable is a no-op."""
    fake_gh.on("GET", _BASE, {"variables": []})
    desired = SharedConfig(variables=[Variable(name="RETIRED", absent=True)])
    assert await VariablesManager().plan(fake_gh.client, make_repo(), desired) == []
