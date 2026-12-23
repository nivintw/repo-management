# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Consolidated tests for core repository managers and shared section-mode contracts."""

import base64
import typing
from typing import Any, cast

import httpx
import pytest
from conftest import FakeGitHub, make_hook_item, make_repo, make_repo_payload
from pydantic import ValidationError

from repo_management.changes import (
    WAVE_ARCHIVE,
    WAVE_DEFAULT,
    WAVE_FOLLOW_UP,
    WAVE_UNARCHIVE,
    Action,
    Change,
)
from repo_management.client import AsyncGitHubClient, ClientOptions, GitHubError, Repo
from repo_management.config import (
    ActionsConfig,
    Autolink,
    CodeownersEntry,
    Collaborator,
    ConfigError,
    DeployKey,
    ForkPrWorkflowsPrivateRepos,
    Label,
    Pages,
    PagesSource,
    Permission,
    SectionMode,
    Security,
    SelectedActions,
    Settings,
    SharedConfig,
    TeamAccess,
    Webhook,
)
from repo_management.managers import Manager
from repo_management.managers.actions import ActionsManager
from repo_management.managers.autolinks import AutolinksManager
from repo_management.managers.codeowners import _PATH as _CODEOWNERS_PATH
from repo_management.managers.codeowners import CodeownersManager
from repo_management.managers.collaborators import CollaboratorsManager
from repo_management.managers.deploy_keys import DeployKeysManager
from repo_management.managers.labels import LabelsManager
from repo_management.managers.pages import PagesManager
from repo_management.managers.rulesets import RulesetsManager
from repo_management.managers.security import SecurityManager
from repo_management.managers.settings import _SPECIAL_FIELDS, SettingsManager
from repo_management.managers.teams import TeamsManager, _role
from repo_management.managers.webhooks import WebhooksManager


async def _plan(
    manager: Manager, fake_gh: FakeGitHub, desired: SharedConfig, repo: Repo | None = None
) -> list[Change]:
    return await manager.plan(fake_gh.client, repo or make_repo(), desired)


# ---------------------------------------------------------------------------
# Shared manager & section-mode contracts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "manager_cls",
    [
        SettingsManager,
        LabelsManager,
        AutolinksManager,
        CodeownersManager,
        CollaboratorsManager,
        DeployKeysManager,
        TeamsManager,
        WebhooksManager,
        PagesManager,
        ActionsManager,
        SecurityManager,
    ],
    ids=lambda cls: cls.__name__,
)
async def test_omitted_section_is_noop_without_api_calls(
    fake_gh: FakeGitHub, manager_cls: type[Any]
) -> None:
    """Every core manager is a zero-HTTP no-op when its config section is omitted."""
    assert await _plan(manager_cls(), fake_gh, SharedConfig()) == []
    assert fake_gh.calls == []


_MODE_CASES = [
    (
        "collaborators",
        CollaboratorsManager,
        "/repos/org/repo/collaborators",
        [{"login": "Rogue", "role_name": "push"}],
        {"affiliation": "direct"},
        "collaborator:Rogue",
    ),
    (
        "teams",
        TeamsManager,
        "/repos/org/repo/teams",
        [{"slug": "Rogue", "permissions": {"push": True}}],
        None,
        "team:Rogue",
    ),
    (
        "deploy_keys",
        DeployKeysManager,
        "/repos/org/repo/keys",
        [{"id": 1, "title": "Rogue", "key": "ssh-ed25519 ROGUE", "read_only": True}],
        None,
        "deploy_key:Rogue",
    ),
    (
        "labels",
        LabelsManager,
        "/repos/org/repo/labels",
        [{"name": "Rogue", "color": "ffffff", "description": None}],
        None,
        "label:Rogue",
    ),
    (
        "autolinks",
        AutolinksManager,
        "/repos/org/repo/autolinks",
        [
            {
                "id": 1,
                "key_prefix": "ROGUE-",
                "url_template": "https://example.com/ROGUE-<num>",
                "is_alphanumeric": True,
            }
        ],
        None,
        "autolink:ROGUE-",
    ),
    (
        "rulesets",
        RulesetsManager,
        "/repos/org/repo/rulesets",
        [{"id": 1, "name": "Rogue"}],
        None,
        "ruleset:Rogue",
    ),
]


@pytest.mark.parametrize(
    ("section", "manager_cls", "path", "body", "params", "target"),
    _MODE_CASES,
    ids=[row[0] for row in _MODE_CASES],
)
@pytest.mark.parametrize(
    ("config_shape", "expect_delete"),
    [("omitted_authoritative", False), ("empty_add_only", False), ("empty_authoritative", True)],
)
async def test_section_mode_contract(
    fake_gh: FakeGitHub,
    *,
    section: str,
    manager_cls: type[Any],
    path: str,
    body: object,
    params: dict[str, str] | None,
    target: str,
    config_shape: str,
    expect_delete: bool,
) -> None:
    """Omitted sections and empty add-only are no-ops; empty authoritative deletes live items."""
    fake_gh.on("GET", path, body, params=params)
    raw: dict[str, Any] = {
        "omitted_authoritative": {f"{section}_mode": "authoritative"},
        "empty_add_only": {section: []},
        "empty_authoritative": {section: [], f"{section}_mode": "authoritative"},
    }[config_shape]

    changes = await _plan(manager_cls(), fake_gh, SharedConfig.model_validate(raw))
    expected = [(Action.DELETE, target)] if expect_delete else []
    assert [(c.action, c.target) for c in changes] == expected


# ---------------------------------------------------------------------------
# SettingsManager
# ---------------------------------------------------------------------------


def _sample_settings_value(annotation: object) -> object:
    for arg in typing.get_args(annotation):
        if typing.get_origin(arg) is typing.Literal:
            return typing.get_args(arg)[0]
    if annotation == (list[str] | None):
        return ["changed"]
    return True if annotation == (bool | None) else "changed"


@pytest.mark.parametrize(
    ("repo_kw", "settings_kw", "expected_patch"),
    [
        ({"has_issues": True}, {"has_issues": True}, None),
        ({"description": "anything", "private": True}, {"private": True}, None),
        ({"description": "old"}, {"description": "new"}, {"description": "new"}),
        (
            {"description": "old", "has_wiki": False},
            {"description": "new", "has_wiki": True},
            {"description": "new", "has_wiki": True},
        ),
    ],
    ids=["matching", "unset_unmanaged", "single_diff", "batched_diff"],
)
async def test_settings_scalar_diff_and_patch(
    fake_gh: FakeGitHub,
    repo_kw: dict[str, Any],
    settings_kw: dict[str, Any],
    expected_patch: dict[str, Any] | None,
) -> None:
    """Scalar settings skip matching/unset fields and batch differing fields into one PATCH."""
    fake_gh.on("PATCH", "/repos/org/repo", {})
    desired = SharedConfig(settings=Settings.model_validate(settings_kw))
    changes = await _plan(SettingsManager(), fake_gh, desired, make_repo(**repo_kw))

    if expected_patch is None:
        assert changes == []
        return
    assert [(c.action, c.target, c.after) for c in changes] == [
        (Action.UPDATE, "settings", expected_patch)
    ]
    await changes[0].apply()
    assert fake_gh.calls_to("PATCH", "/repos/org/repo")[0].json_body == expected_patch


async def test_settings_every_field_is_managed(fake_gh: FakeGitHub) -> None:
    """Every Settings field (including visibility and archived) produces a change when differing."""
    values: dict[str, object] = {
        name: _sample_settings_value(field.annotation)
        for name, field in Settings.model_fields.items()
        if name != "visibility"
    }
    raw_unset = dict.fromkeys(set(values) - _SPECIAL_FIELDS)
    repo = Repo.from_api({**make_repo_payload(size=10, topics=[]), **raw_unset})
    changes = await _plan(
        SettingsManager(), fake_gh, SharedConfig(settings=Settings.model_validate(values)), repo
    )

    managed: set[str] = set()
    for change in changes:
        if change.target in {"topics", "archived"}:
            managed.add(change.target)
            if change.target == "archived":
                assert change.wave == WAVE_ARCHIVE
        else:
            assert isinstance(change.after, dict)
            managed.update(str(k) for k in change.after)
    assert managed == set(Settings.model_fields) - {"visibility"}

    vis = await _plan(
        SettingsManager(),
        fake_gh,
        SharedConfig(settings=Settings(visibility="internal")),
        make_repo(visibility="public"),
    )
    assert [c.after for c in vis] == [{"visibility": "internal"}]


@pytest.mark.parametrize(
    ("title_field", "msg_field", "live_msg"),
    [
        ("squash_merge_commit_title", "squash_merge_commit_message", "COMMIT_MESSAGES"),
        ("merge_commit_title", "merge_commit_message", "PR_BODY"),
    ],
    ids=["squash", "merge"],
)
async def test_settings_paired_title_backfilled_in_patch(
    fake_gh: FakeGitHub, title_field: str, msg_field: str, live_msg: str
) -> None:
    """When only a *_message field differs, its paired *_title is backfilled into the PATCH."""
    fake_gh.on("PATCH", "/repos/org/repo", {})
    repo = Repo.from_api({**make_repo_payload(), title_field: "PR_TITLE", msg_field: live_msg})
    desired = SharedConfig(
        settings=Settings.model_validate({title_field: "PR_TITLE", msg_field: "BLANK"})
    )

    [change] = await _plan(SettingsManager(), fake_gh, desired, repo)
    assert change.after == {msg_field: "BLANK"}
    await change.apply()
    assert fake_gh.calls_to("PATCH", "/repos/org/repo")[0].json_body == {
        msg_field: "BLANK",
        title_field: "PR_TITLE",
    }


async def test_settings_topics_inline_order_and_fallback_get(fake_gh: FakeGitHub) -> None:
    """Topics diff from repo payload with zero extra GETs, ignore order, and fall back to GET."""
    mgr = SettingsManager()
    fake_gh.on("PUT", "/repos/org/repo/topics", {})
    assert (
        await _plan(
            mgr,
            fake_gh,
            SharedConfig(settings=Settings(topics=["a", "b"])),
            make_repo(topics=["b", "a"]),
        )
        == []
    )

    [change] = await _plan(
        mgr,
        fake_gh,
        SharedConfig(settings=Settings(topics=["a", "b", "c"])),
        make_repo(topics=["b", "a"]),
    )
    assert change.target == "topics"
    assert fake_gh.calls == []
    await change.apply()
    assert fake_gh.calls_to("PUT", "/repos/org/repo/topics")[0].json_body == {
        "names": ["a", "b", "c"]
    }

    payload = make_repo_payload("org/repo")
    payload.pop("topics", None)
    fake_gh.on("GET", "/repos/org/repo/topics", {"names": ["python"]})
    assert (
        await _plan(
            mgr, fake_gh, SharedConfig(settings=Settings(topics=["python"])), Repo.from_api(payload)
        )
        == []
    )
    assert len(fake_gh.calls_to("GET", "/repos/org/repo/topics")) == 1


@pytest.mark.parametrize(
    ("live_archived", "want_archived", "expected_waves", "expected_bodies"),
    [
        (
            False,
            True,
            [("settings", WAVE_DEFAULT), ("archived", WAVE_ARCHIVE)],
            [{"description": "new"}, {"archived": True}],
        ),
        (
            True,
            False,
            [("archived", WAVE_UNARCHIVE), ("settings", WAVE_DEFAULT)],
            [{"archived": False}, {"description": "new"}],
        ),
    ],
    ids=["archive_last", "unarchive_first"],
)
async def test_settings_archive_transitions_split_into_dedicated_waves(
    fake_gh: FakeGitHub,
    *,
    live_archived: bool,
    want_archived: bool,
    expected_waves: list[tuple[str, int]],
    expected_bodies: list[dict[str, Any]],
) -> None:
    """Unarchiving runs in WAVE_UNARCHIVE before edits; archiving runs in WAVE_ARCHIVE after."""
    fake_gh.on("PATCH", "/repos/org/repo", {})
    repo = make_repo(description="old", archived=live_archived)
    desired = SharedConfig(settings=Settings(description="new", archived=want_archived))

    changes = await _plan(SettingsManager(), fake_gh, desired, repo)
    assert [(c.target, c.wave) for c in changes] == expected_waves
    for change in changes:
        await change.apply()
    assert [c.json_body for c in fake_gh.calls_to("PATCH", "/repos/org/repo")] == expected_bodies


@pytest.mark.parametrize(
    ("branches", "expect_patch"),
    [([], False), ([{"name": "master"}], True)],
    ids=["truly_empty", "tiny_non_empty"],
)
async def test_settings_default_branch_on_zero_size_repo(
    fake_gh: FakeGitHub, branches: list[dict[str, str]], *, expect_patch: bool
) -> None:
    """Zero-size repos probe GET /branches: truly empty skips default_branch, tiny repos patch."""
    fake_gh.on("GET", "/repos/org/repo/branches", branches)
    fake_gh.on("PATCH", "/repos/org/repo", {})
    changes = await _plan(
        SettingsManager(),
        fake_gh,
        SharedConfig(settings=Settings(default_branch="main")),
        make_repo(size=0, default_branch="master"),
    )
    assert [c.after for c in changes] == ([{"default_branch": "main"}] if expect_patch else [])


# ---------------------------------------------------------------------------
# LabelsManager
# ---------------------------------------------------------------------------


def _label(name: str, color: str, description: str | None = None) -> dict[str, object]:
    return {"name": name, "color": color, "description": description}


@pytest.mark.parametrize(
    ("live", "label", "action", "method", "path", "body"),
    [
        (
            [],
            Label(name="bug", color="d73a49", description="Broken"),
            Action.CREATE,
            "POST",
            "/repos/org/repo/labels",
            {"name": "bug", "color": "d73a49", "description": "Broken"},
        ),
        (
            [],
            Label(name="bug", color="d73a49"),
            Action.CREATE,
            "POST",
            "/repos/org/repo/labels",
            {"name": "bug", "color": "d73a49"},
        ),
        (
            [_label("bug", "ffffff", "old")],
            Label(name="bug", color="d73a49", description="new"),
            Action.UPDATE,
            "PATCH",
            "/repos/org/repo/labels/bug",
            {"new_name": "bug", "color": "d73a49", "description": "new"},
        ),
        (
            [_label("bug", "ffffff", "keep me")],
            Label(name="bug", color="d73a49"),
            Action.UPDATE,
            "PATCH",
            "/repos/org/repo/labels/bug",
            {"new_name": "bug", "color": "d73a49"},
        ),
        (
            [_label("Bug", "d73a49")],
            Label(name="bug", color="d73a49"),
            Action.UPDATE,
            "PATCH",
            "/repos/org/repo/labels/Bug",
            {"new_name": "bug", "color": "d73a49"},
        ),
    ],
    ids=["create_desc", "create_no_desc", "update_full", "update_preserve_desc", "rename_case"],
)
async def test_labels_create_and_update(
    fake_gh: FakeGitHub,
    *,
    live: list[dict[str, object]],
    label: Label,
    action: Action,
    method: str,
    path: str,
    body: dict[str, object],
) -> None:
    """Labels handle creates, partial updates preserving unmanaged descriptions, and renames."""
    fake_gh.on("GET", "/repos/org/repo/labels", live)
    fake_gh.on(method, path, {}, status=201 if method == "POST" else 200)

    [change] = await _plan(LabelsManager(), fake_gh, SharedConfig(labels=[label]))
    assert (change.action, change.target) == (action, f"label:{label.name}")
    await change.apply()
    assert fake_gh.calls_to(method, path)[0].json_body == body


@pytest.mark.parametrize(
    ("live", "label"),
    [
        ([_label("bug", "d73a49", "same")], Label(name="bug", color="d73a49", description="same")),
        ([_label("bug", "d73a49", "GitHub default")], Label(name="bug", color="d73a49")),
        ([_label("bug", "ff0000")], Label(name="bug", color="#FF0000")),
        ([_label("bug", "8B4513", "d")], Label(name="bug", color="8B4513", description="d")),
        ([], Label(name="gone", absent=True)),
    ],
    ids=["exact", "unmanaged_desc", "hash_upper_color", "mixed_case_color", "absent_missing"],
)
async def test_labels_in_sync_noops(
    fake_gh: FakeGitHub, live: list[dict[str, object]], label: Label
) -> None:
    """Normalized colors, unmanaged descriptions, and already-absent labels yield no changes."""
    fake_gh.on("GET", "/repos/org/repo/labels", live)
    assert await _plan(LabelsManager(), fake_gh, SharedConfig(labels=[label])) == []


async def test_labels_modes_absent_and_dotdot_traversal_defense(fake_gh: FakeGitHub) -> None:
    """Modes, case-insensitive absent deletes, warning on ignored fields, and '..' encoding."""
    mgr = LabelsManager()
    fake_gh.on(
        "GET",
        "/repos/org/repo/labels",
        [_label("Bug", "d73a49"), _label("WontFix", "ffffff"), _label("stale", "aaaaaa")],
    )
    fake_gh.on("DELETE", "/repos/org/repo/labels/WontFix", None, status=204)
    fake_gh.on("DELETE", "/repos/org/repo/labels/stale", None, status=204)

    items = [Label(name="bug", color="d73a49"), Label(name="wontfix", absent=True)]
    add_only = await _plan(mgr, fake_gh, SharedConfig(labels=items))
    assert [(c.action, c.target) for c in add_only] == [
        (Action.UPDATE, "label:bug"),
        (Action.DELETE, "label:WontFix"),
    ]

    auth = await _plan(mgr, fake_gh, SharedConfig(labels=items, labels_mode="authoritative"))
    assert [(c.action, c.target) for c in auth] == [
        (Action.UPDATE, "label:bug"),
        (Action.DELETE, "label:WontFix"),
        (Action.DELETE, "label:stale"),
    ]
    for change in auth:
        if change.action is Action.DELETE:
            await change.apply()
    assert len(fake_gh.calls_to("DELETE", "/repos/org/repo/labels/WontFix")) == 1
    assert len(fake_gh.calls_to("DELETE", "/repos/org/repo/labels/stale")) == 1

    with pytest.warns(UserWarning, match=r"\['color'\] is ignored"):
        assert Label.model_validate({"name": "x", "absent": True, "color": 123}).absent

    # Dot-segment '..' is encoded as %2E%2E and never traverses to DELETE /repos/org/repo
    dot_gh = FakeGitHub()
    dot_gh.on("GET", "/repos/org/repo/labels", [_label("..", "ffffff")])
    dot_gh.on("DELETE", "/repos/org/repo/labels/..", None, status=204)
    [dot_del] = await _plan(mgr, dot_gh, SharedConfig(labels=[], labels_mode="authoritative"))
    await dot_del.apply()
    assert dot_gh.calls_to("DELETE", "/repos/org/repo") == []
    assert len(dot_gh.calls_to("DELETE", "/repos/org/repo/labels/..")) == 1


# ---------------------------------------------------------------------------
# AutolinksManager
# ---------------------------------------------------------------------------


def _autolink(
    key_prefix: str, url_template: str, *, is_alphanumeric: bool = True, autolink_id: int = 1
) -> dict[str, object]:
    return {
        "id": autolink_id,
        "key_prefix": key_prefix,
        "url_template": url_template,
        "is_alphanumeric": is_alphanumeric,
    }


async def test_autolinks_lifecycle_waves_and_modes(fake_gh: FakeGitHub) -> None:
    """Autolinks create, skip matching, delete+recreate across waves, and honor modes/absent."""
    url, mgr = "/repos/org/repo/autolinks", AutolinksManager()
    fake_gh.on(
        "GET",
        url,
        [
            _autolink("SAME-", "https://example.com/SAME-<num>", autolink_id=1),
            _autolink(
                "CHG-", "https://old.example.com/CHG-<num>", is_alphanumeric=False, autolink_id=2
            ),
            _autolink("OLD-", "https://example.com/OLD-<num>", autolink_id=3),
            _autolink("STALE-", "https://example.com/STALE-<num>", autolink_id=4),
        ],
    )
    for aid in (2, 3, 4):
        fake_gh.on("DELETE", f"{url}/{aid}", None, status=204)
    fake_gh.on("POST", url, {}, status=201)

    items = [
        Autolink(key_prefix="SAME-", url_template="https://example.com/SAME-<num>"),
        Autolink(key_prefix="NEW-", url_template="https://example.com/NEW-<num>"),
        Autolink(
            key_prefix="CHG-",
            url_template="https://new.example.com/CHG-<num>",
            is_alphanumeric=True,
        ),
        Autolink(key_prefix="OLD-", absent=True),
    ]
    base_expected = [
        (Action.CREATE, "autolink:NEW-", WAVE_DEFAULT),
        (Action.DELETE, "autolink:CHG-", WAVE_DEFAULT),
        (Action.CREATE, "autolink:CHG-", WAVE_FOLLOW_UP),
        (Action.DELETE, "autolink:OLD-", WAVE_DEFAULT),
    ]

    add_only = await _plan(mgr, fake_gh, SharedConfig(autolinks=items))
    assert [(c.action, c.target, c.wave) for c in add_only] == base_expected

    auth = await _plan(mgr, fake_gh, SharedConfig(autolinks=items, autolinks_mode="authoritative"))
    assert [(c.action, c.target, c.wave) for c in auth] == [
        *base_expected,
        (Action.DELETE, "autolink:STALE-", WAVE_DEFAULT),
    ]
    for change in auth:
        await change.apply()
    assert len(fake_gh.calls_to("POST", url)) == 2
    assert all(len(fake_gh.calls_to("DELETE", f"{url}/{aid}")) == 1 for aid in (2, 3, 4))

    with pytest.raises(ValidationError, match="set 'url_template', or 'absent: true'"):
        Autolink(key_prefix="X-")


# ---------------------------------------------------------------------------
# CodeownersManager
# ---------------------------------------------------------------------------

_CO_HEADER = "# managed by nivintw/repo-management; use caution before editing manually"
_CO_URL = f"/repos/org/repo/contents/{_CODEOWNERS_PATH}"


def _content_payload(text: str, sha: str = "abc123") -> dict[str, object]:
    return {"content": base64.b64encode(text.encode("utf-8")).decode("ascii"), "sha": sha}


@pytest.mark.parametrize(
    ("header", "expected_text"),
    [
        (None, f"{_CO_HEADER}\n* @a @b\n"),
        ("owned by platform", "# owned by platform\n* @a @b\n"),
        ("", "# \n* @a @b\n"),
        ("line one\nline two", "# line one\n# line two\n* @a @b\n"),
    ],
    ids=["default", "custom", "empty", "multiline"],
)
async def test_codeowners_create_and_header_rendering(
    fake_gh: FakeGitHub, header: str | None, expected_text: str
) -> None:
    """CODEOWNERS renders default, custom, empty, and multiline headers and creates without sha."""
    fake_gh.on("PUT", _CO_URL, {}, status=201)
    desired = SharedConfig(
        codeowners=[CodeownersEntry(pattern="*", owners=["@a", "@b"])], codeowners_header=header
    )
    [change] = await _plan(CodeownersManager(), fake_gh, desired)
    assert (change.action, change.target, change.after) == (
        Action.CREATE,
        _CODEOWNERS_PATH,
        expected_text,
    )
    await change.apply()
    sent = fake_gh.calls_to("PUT", _CO_URL)[0].json_body
    assert base64.b64decode(sent["content"]).decode("utf-8") == expected_text
    assert "sha" not in sent


async def test_codeowners_sync_update_delete_and_errors(fake_gh: FakeGitHub) -> None:
    """CODEOWNERS handles in-sync noops, header/body updates with sha, deletes, and errors."""
    mgr = CodeownersManager()
    entry = [CodeownersEntry(pattern="*.py", owners=["@team"])]
    assert await _plan(mgr, fake_gh, SharedConfig(codeowners=[])) == []

    fake_gh.on("GET", _CO_URL, _content_payload(f"{_CO_HEADER}\n*.py @team\n", sha="sha-1"))
    assert await _plan(mgr, fake_gh, SharedConfig(codeowners=entry)) == []

    fake_gh.on("PUT", _CO_URL, {})
    [upd] = await _plan(mgr, fake_gh, SharedConfig(codeowners=entry, codeowners_header="new hdr"))
    assert upd.action is Action.UPDATE
    await upd.apply()
    sent = fake_gh.calls_to("PUT", _CO_URL)[0].json_body
    assert (base64.b64decode(sent["content"]).decode("utf-8"), sent["sha"]) == (
        "# new hdr\n*.py @team\n",
        "sha-1",
    )

    fake_gh.on("DELETE", _CO_URL, {})
    [delete] = await _plan(mgr, fake_gh, SharedConfig(codeowners=[]))
    assert delete.action is Action.DELETE
    await delete.apply()
    assert fake_gh.calls_to("DELETE", _CO_URL)[0].json_body["sha"] == "sha-1"

    fake_gh.on("GET", _CO_URL, {"message": "Forbidden"}, status=403)
    with pytest.raises(GitHubError):
        await _plan(mgr, fake_gh, SharedConfig(codeowners=entry))

    fake_gh.on("GET", _CO_URL, [{"name": "a"}])
    with pytest.raises(TypeError, match="file"):
        await _plan(mgr, fake_gh, SharedConfig(codeowners=entry))


# ---------------------------------------------------------------------------
# CollaboratorsManager
# ---------------------------------------------------------------------------

_COLLAB_URL = "/repos/org/repo/collaborators"


def _stub_collab(
    fake_gh: FakeGitHub, login: str, role_name: str | None, *, legacy: str | None = None
) -> None:
    if role_name is None and legacy is None:
        fake_gh.on("GET", f"{_COLLAB_URL}/{login}", {"message": "Not Found"}, status=404)
        return
    fake_gh.on("GET", f"{_COLLAB_URL}/{login}", None, status=204)
    body = ({} if role_name is None else {"role_name": role_name}) | (
        {} if legacy is None else {"permission": legacy}
    )
    fake_gh.on("GET", f"{_COLLAB_URL}/{login}/permission", body)


@pytest.mark.parametrize(
    ("live_role", "want_perm", "action", "before"),
    [
        (None, "pull", Action.CREATE, None),
        (None, "push", Action.CREATE, None),
        ("write", "push", None, None),
        ("admin", "admin", None, None),
        ("maintain", "maintain", None, None),
        ("read", "push", Action.UPDATE, "pull"),
        ("triage", "maintain", Action.UPDATE, "triage"),
    ],
    ids=[
        "new_pull",
        "new_push",
        "write_sync",
        "admin_sync",
        "maintain_sync",
        "read_push",
        "triage_maint",
    ],
)
async def test_collaborators_add_only_point_lookups(
    fake_gh: FakeGitHub,
    live_role: str | None,
    want_perm: Permission,
    action: Action | None,
    before: str | None,
) -> None:
    """add-only resolves roles via point lookups without paginating GET /collaborators."""
    _stub_collab(fake_gh, "alice", live_role)
    fake_gh.on("PUT", f"{_COLLAB_URL}/alice", {}, status=201)
    desired = SharedConfig(collaborators=[Collaborator(username="alice", permission=want_perm)])

    changes = await _plan(CollaboratorsManager(), fake_gh, desired)
    assert fake_gh.calls_to("GET", _COLLAB_URL) == []
    if action is None:
        assert changes == []
        return
    assert [(c.action, c.target, c.before, c.after) for c in changes] == [
        (action, "collaborator:alice", before, want_perm)
    ]
    await changes[0].apply()
    assert fake_gh.calls_to("PUT", f"{_COLLAB_URL}/alice")[0].json_body == {"permission": want_perm}


async def test_collaborators_lookup_fallbacks_and_errors(fake_gh: FakeGitHub) -> None:
    """Point lookup falls back to legacy 'permission' field and raises on non-404 probe error."""
    mgr = CollaboratorsManager()
    _stub_collab(fake_gh, "bob", None, legacy="write")
    assert (
        await _plan(
            mgr,
            fake_gh,
            SharedConfig(collaborators=[Collaborator(username="bob", permission="push")]),
        )
        == []
    )

    fake_gh.on("GET", f"{_COLLAB_URL}/err", {"message": "Forbidden"}, status=403)
    with pytest.raises(GitHubError):
        await _plan(
            mgr,
            fake_gh,
            SharedConfig(collaborators=[Collaborator(username="err", permission="pull")]),
        )


async def test_collaborators_authoritative_direct_pagination_and_downgrade(
    fake_gh: FakeGitHub,
) -> None:
    """Authoritative lists direct users once, skips redundant lookups, prunes & handles casing."""
    mgr = CollaboratorsManager()
    fake_gh.on(
        "GET",
        _COLLAB_URL,
        [
            {"login": "Bob", "permissions": {"push": True, "pull": True}},
            {"login": "charlie", "role_name": "read"},
            {"login": "mallory", "role_name": "write"},
        ],
        params={"affiliation": "direct"},
    )
    _stub_collab(fake_gh, "alice", None)
    _stub_collab(fake_gh, "dave", "admin")
    fake_gh.on("DELETE", f"{_COLLAB_URL}/mallory", None, status=204)

    desired = SharedConfig(
        collaborators=[
            Collaborator(username="alice", permission="push"),
            Collaborator(username="bob", permission="push"),
            Collaborator(username="charlie", permission="push"),
            Collaborator(username="dave", permission="admin"),
        ],
        collaborators_mode="authoritative",
    )
    changes = await _plan(mgr, fake_gh, desired)

    assert len(fake_gh.calls_to("GET", _COLLAB_URL)) == 1
    assert fake_gh.calls_to("GET", f"{_COLLAB_URL}/bob") == []
    assert fake_gh.calls_to("GET", f"{_COLLAB_URL}/charlie") == []
    assert sorted((c.target, c.action, c.before, c.after) for c in changes) == [
        ("collaborator:alice", Action.CREATE, None, "push"),
        ("collaborator:charlie", Action.UPDATE, "pull", "push"),
        ("collaborator:mallory", Action.DELETE, "mallory", None),
    ]
    await next(c for c in changes if c.action is Action.DELETE).apply()
    assert len(fake_gh.calls_to("DELETE", f"{_COLLAB_URL}/mallory")) == 1

    # Listed collaborators escalated to admin are downgraded under both modes
    for mode in ("add-only", "authoritative"):
        gh = FakeGitHub()
        _stub_collab(gh, "alice", "admin")
        gh.on(
            "GET",
            _COLLAB_URL,
            [{"login": "alice", "role_name": "admin"}],
            params={"affiliation": "direct"},
        )
        gh.on("PUT", f"{_COLLAB_URL}/alice", {})
        [down] = await _plan(
            mgr,
            gh,
            SharedConfig(
                collaborators=[Collaborator(username="alice", permission="pull")],
                collaborators_mode=mode,
            ),
        )
        assert (down.action, down.before, down.after) == (Action.UPDATE, "admin", "pull")
        await down.apply()
        assert gh.calls_to("PUT", f"{_COLLAB_URL}/alice")[0].json_body == {"permission": "pull"}


# ---------------------------------------------------------------------------
# DeployKeysManager
# ---------------------------------------------------------------------------


def _key(title: str, key: str, *, read_only: bool = True, key_id: int = 1) -> dict[str, object]:
    return {"id": key_id, "title": title, "key": key, "read_only": read_only}


@pytest.mark.parametrize("mode", ["add-only", "authoritative"])
async def test_deploy_keys_create_comment_matching_and_modes(
    fake_gh: FakeGitHub, mode: SectionMode
) -> None:
    """Deploy keys strip whitespace on create, ignore trailing comments, and honor modes."""
    url = "/repos/org/repo/keys"
    fake_gh.on(
        "GET",
        url,
        [_key("synced", "ssh-ed25519 SYNCED"), _key("stale", "ssh-ed25519 STALE", key_id=5)],
    )
    fake_gh.on("POST", url, {}, status=201)
    fake_gh.on("DELETE", f"{url}/5", None, status=204)

    desired = SharedConfig(
        deploy_keys=[
            DeployKey(title="synced", key="ssh-ed25519 SYNCED deploy@ci", read_only=True),
            DeployKey(title="new-ci", key="ssh-ed25519 NEW deploy@ci\n", read_only=True),
        ],
        deploy_keys_mode=mode,
    )
    changes = await _plan(DeployKeysManager(), fake_gh, desired)

    expected = {"deploy_key:new-ci": Action.CREATE} | (
        {"deploy_key:stale": Action.DELETE} if mode == "authoritative" else {}
    )
    assert {c.target: c.action for c in changes} == expected
    for change in changes:
        await change.apply()
    assert fake_gh.calls_to("POST", url)[0].json_body == {
        "title": "new-ci",
        "key": "ssh-ed25519 NEW deploy@ci",
        "read_only": True,
    }
    assert len(fake_gh.calls_to("DELETE", f"{url}/5")) == (1 if mode == "authoritative" else 0)


@pytest.mark.parametrize("mode", ["add-only", "authoritative"])
@pytest.mark.parametrize(
    ("title", "read_only"), [("new-name", True), ("old-name", False), ("new-name", False)]
)
async def test_deploy_keys_drift_delete_recreates_across_waves(
    fake_gh: FakeGitHub, mode: SectionMode, title: str, *, read_only: bool
) -> None:
    """Title/read_only drift on a listed key emits DELETE (wave 0) + CREATE (WAVE_FOLLOW_UP)."""
    url = "/repos/org/repo/keys"
    fake_gh.on("GET", url, [_key("old-name", "ssh-ed25519 AAAA...", key_id=8)])
    fake_gh.on("DELETE", f"{url}/8", None, status=204)
    fake_gh.on("POST", url, {}, status=201)

    desired = SharedConfig(
        deploy_keys=[DeployKey(title=title, key="ssh-ed25519 AAAA...", read_only=read_only)],
        deploy_keys_mode=mode,
    )
    changes = await _plan(DeployKeysManager(), fake_gh, desired)
    assert [(c.action, c.target, c.wave) for c in changes] == [
        (Action.DELETE, "deploy_key:old-name", WAVE_DEFAULT),
        (Action.CREATE, f"deploy_key:{title}", WAVE_FOLLOW_UP),
    ]
    for change in changes:
        await change.apply()
    assert len(fake_gh.calls_to("DELETE", f"{url}/8")) == 1
    assert fake_gh.calls_to("POST", url)[0].json_body == {
        "title": title,
        "key": "ssh-ed25519 AAAA...",
        "read_only": read_only,
    }


# ---------------------------------------------------------------------------
# TeamsManager
# ---------------------------------------------------------------------------

_TEAMS_URL = "/repos/acme/widget/teams"


def _team(slug: str, permission: str) -> dict[str, Any]:
    order = ["pull", "triage", "push", "maintain", "admin"]
    perms = {role: order.index(role) <= order.index(permission) for role in order}
    return {"slug": slug, "permission": permission, "permissions": perms}


@pytest.mark.parametrize("mode", ["add-only", "authoritative"])
async def test_teams_crud_case_and_modes(fake_gh: FakeGitHub, mode: SectionMode) -> None:
    """Teams create, match case-insensitively, re-permission in both modes, and honor modes."""
    fake_gh.on(
        "GET",
        _TEAMS_URL,
        [_team("Platform", "push"), _team("sre", "admin"), _team("legacy", "admin")],
    )
    fake_gh.on("PUT", "/orgs/acme/teams/new-team/repos/acme/widget", None, status=204)
    fake_gh.on("PUT", "/orgs/acme/teams/sre/repos/acme/widget", None, status=204)
    fake_gh.on("DELETE", "/orgs/acme/teams/legacy/repos/acme/widget", None, status=204)

    desired = SharedConfig(
        teams=[
            TeamAccess(slug="platform", permission="push"),
            TeamAccess(slug="sre", permission="maintain"),
            TeamAccess(slug="new-team", permission="admin"),
        ],
        teams_mode=mode,
    )
    changes = await _plan(TeamsManager(), fake_gh, desired, make_repo("acme/widget"))

    expected = [
        ("team:new-team", Action.CREATE, None, "admin"),
        ("team:sre", Action.UPDATE, "admin", "maintain"),
    ]
    if mode == "authoritative":
        expected.append(("team:legacy", Action.DELETE, "legacy", None))
    assert sorted((c.target, c.action, c.before, c.after) for c in changes) == sorted(expected)
    for change in changes:
        await change.apply()
    assert fake_gh.calls_to("PUT", "/orgs/acme/teams/sre/repos/acme/widget")[0].json_body == {
        "permission": "maintain"
    }
    assert len(fake_gh.calls_to("DELETE", "/orgs/acme/teams/legacy/repos/acme/widget")) == (
        1 if mode == "authoritative" else 0
    )


async def test_teams_non_org_pagination_and_slug_validation(fake_gh: FakeGitHub) -> None:
    """Teams reject personal repos, paginate Link rel=next, parse legacy roles, validate slugs."""
    mgr = TeamsManager()
    with pytest.raises(ConfigError, match="org-owned"):
        await _plan(
            mgr,
            fake_gh,
            SharedConfig(teams=[TeamAccess(slug="sre", permission="push")]),
            make_repo("alice/widget", is_org=False),
        )

    fake_gh.on(
        "GET",
        _TEAMS_URL,
        [_team(f"t{i}", "pull") for i in range(100)],
        headers={"Link": f'<https://api.github.com{_TEAMS_URL}?page=2>; rel="next"'},
        once=True,
    )
    fake_gh.on("GET", _TEAMS_URL, [_team("t100", "pull")], once=True)
    [change] = await _plan(
        mgr,
        fake_gh,
        SharedConfig(teams=[TeamAccess(slug="t100", permission="admin")]),
        make_repo("acme/widget"),
    )
    assert (change.action, change.before, change.after) == (Action.UPDATE, "pull", "admin")

    assert _role({"slug": "x", "permission": "push"}) == "push"
    assert _role({"slug": "x"}) == "pull"
    assert _role({"slug": "x", "permissions": {"admin": True, "push": True}}) == "admin"

    for bad in ("../../repos/o/other/collaborators/evil?", "..", "a/b", "a b", ""):
        with pytest.raises(ValidationError, match="not a valid team slug"):
            TeamAccess(slug=bad)
    for good in ("platform", "Platform", "my_team", "team-1", "a.b"):
        assert TeamAccess(slug=good).slug == good


# ---------------------------------------------------------------------------
# WebhooksManager
# ---------------------------------------------------------------------------

_HOOKS_URL = "/repos/org/repo/hooks"


async def test_webhooks_empty_create_match_and_duplicate_events(fake_gh: FakeGitHub) -> None:
    """Empty webhooks skip API; creates POST config; matching & duplicate events are noops."""
    mgr = WebhooksManager()
    assert await _plan(mgr, fake_gh, SharedConfig(webhooks=[])) == []
    assert fake_gh.calls == []

    fake_gh.on("GET", _HOOKS_URL, [])
    fake_gh.on("POST", _HOOKS_URL, {}, status=201)
    [create] = await _plan(
        mgr, fake_gh, SharedConfig(webhooks=[Webhook(url="https://example.com", events=["push"])])
    )
    assert (create.action, create.target) == (Action.CREATE, "webhook:https://example.com [push]")
    await create.apply()
    assert fake_gh.calls_to("POST", _HOOKS_URL)[0].json_body == {
        "name": "web",
        "config": {"url": "https://example.com", "content_type": "json", "insecure_ssl": "0"},
        "events": ["push"],
        "active": True,
    }

    fake_gh.on("GET", _HOOKS_URL, [make_hook_item("https://example.com", ["push"])])
    assert (
        await _plan(
            mgr,
            fake_gh,
            SharedConfig(webhooks=[Webhook(url="https://example.com", events=["push", "push"])]),
        )
        == []
    )


@pytest.mark.parametrize(
    ("existing", "want_events"),
    [
        (make_hook_item("https://example.com", ["push"], active=False, hook_id=5), ["push"]),
        (make_hook_item("https://example.com", ["push"], content_type="form", hook_id=5), ["push"]),
        (make_hook_item("https://example.com", ["push"], insecure_ssl="1", hook_id=5), ["push"]),
        (make_hook_item("https://example.com", ["push"], hook_id=5), ["push", "pull_request"]),
    ],
    ids=["active", "content_type", "insecure_ssl", "overlapping_events"],
)
async def test_webhooks_field_differences_trigger_patch(
    fake_gh: FakeGitHub, existing: dict[str, object], want_events: list[str]
) -> None:
    """Each differing field or overlapping event set triggers an in-place PATCH UPDATE."""
    fake_gh.on("GET", _HOOKS_URL, [existing])
    fake_gh.on("PATCH", f"{_HOOKS_URL}/5", {})

    [change] = await _plan(
        WebhooksManager(),
        fake_gh,
        SharedConfig(webhooks=[Webhook(url="https://example.com", events=want_events)]),
    )
    assert change.action is Action.UPDATE
    await change.apply()
    assert fake_gh.calls_to("PATCH", f"{_HOOKS_URL}/5")[0].json_body["events"] == want_events


async def test_webhooks_shared_url_matching_and_ambiguous_diagnostics(
    fake_gh: FakeGitHub,
) -> None:
    """Disjoint events split hooks cleanly; ambiguous 1-to-many and many-to-1 emit diagnostics."""
    mgr = WebhooksManager()
    fake_gh.on(
        "GET",
        _HOOKS_URL,
        [
            make_hook_item("https://example.com", ["push"], active=True, hook_id=1),
            make_hook_item("https://example.com", ["issues"], active=False, hook_id=2),
        ],
    )
    fake_gh.on("PATCH", f"{_HOOKS_URL}/2", {})
    changes = await _plan(
        mgr,
        fake_gh,
        SharedConfig(
            webhooks=[
                Webhook(url="https://example.com", events=["push"]),
                Webhook(url="https://example.com", events=["issues"]),
                Webhook(url="https://example.com", events=["release"]),
            ]
        ),
    )
    assert [(c.target, c.action) for c in changes] == [
        ("webhook:https://example.com [issues]", Action.UPDATE),
        ("webhook:https://example.com [release]", Action.CREATE),
    ]
    await changes[0].apply()
    assert len(fake_gh.calls_to("PATCH", f"{_HOOKS_URL}/2")) == 1
    assert fake_gh.calls_to("PATCH", f"{_HOOKS_URL}/1") == []

    [diag] = await _plan(
        mgr, fake_gh, SharedConfig(webhooks=[Webhook(url="https://example.com", events=["*"])])
    )
    assert diag.unresolved
    assert "matches 2 live hooks [1, 2]" in (diag.error or "")

    fake_gh.on(
        "GET", _HOOKS_URL, [make_hook_item("https://example.com", ["push", "issues"], hook_id=21)]
    )
    diags = await _plan(
        mgr,
        fake_gh,
        SharedConfig(
            webhooks=[
                Webhook(url="https://example.com", events=["push"]),
                Webhook(url="https://example.com", events=["issues"]),
            ]
        ),
    )
    assert [c.unresolved for c in diags] == [True, True]
    assert all("[21] also match another entry" in (c.error or "") for c in diags)


async def test_webhooks_secret_rotation_and_absent_deletion(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Webhook secrets are deferred/redacted/rotated; absent deletes overlapping or '*' hooks."""
    mgr = WebhooksManager()
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    fake_gh.on(
        "GET",
        _HOOKS_URL,
        [
            make_hook_item("https://example.com", ["push"], hook_id=7),
            make_hook_item("https://example.com", ["issues"], hook_id=8),
        ],
    )
    fake_gh.on("PATCH", f"{_HOOKS_URL}/7", {})
    fake_gh.on("DELETE", f"{_HOOKS_URL}/8", None, status=204)

    [rot] = await _plan(
        mgr,
        fake_gh,
        SharedConfig(
            webhooks=[
                Webhook(
                    url="https://example.com", events=["push"], secret_from_env="WEBHOOK_SECRET"
                )
            ]
        ),
    )
    assert cast("dict", rot.after)["secret"] == "(set)"
    assert "(set)" in rot.describe()
    monkeypatch.setenv("WEBHOOK_SECRET", "rotated")
    assert rot.preflight is not None
    rot.preflight()
    await rot.apply()
    assert (
        fake_gh.calls_to("PATCH", f"{_HOOKS_URL}/7")[0].json_body["config"]["secret"] == "rotated"
    )

    with pytest.warns(UserWarning, match="absent: true"):
        absent_cfg = SharedConfig(
            webhooks=[
                Webhook(
                    url="https://example.com",
                    events=["issues"],
                    secret_from_env="UNSET",
                    absent=True,
                )
            ]
        )
    [delete] = await _plan(mgr, fake_gh, absent_cfg)
    assert (delete.target, delete.action, delete.preflight) == (
        "webhook:https://example.com [issues] (id 8)",
        Action.DELETE,
        None,
    )
    await delete.apply()
    assert len(fake_gh.calls_to("DELETE", f"{_HOOKS_URL}/8")) == 1

    star = await _plan(
        mgr,
        fake_gh,
        SharedConfig(webhooks=[Webhook(url="https://example.com", events=["*"], absent=True)]),
    )
    assert [c.action for c in star] == [Action.DELETE, Action.DELETE]
    assert len({c.target for c in star}) == 2


# ---------------------------------------------------------------------------
# PagesManager
# ---------------------------------------------------------------------------

_PAGES_URL = "/repos/org/repo/pages"


async def test_pages_lifecycle_waves_and_error(fake_gh: FakeGitHub) -> None:
    """Pages handles create (POST / POST+PUT), match, update, disable, wave ordering, and errors."""
    mgr = PagesManager()
    fake_gh.on("POST", _PAGES_URL, {}, status=201)
    fake_gh.on("PUT", _PAGES_URL, None, status=204)
    fake_gh.on("DELETE", _PAGES_URL, None, status=204)

    assert await _plan(mgr, fake_gh, SharedConfig(pages=Pages(enabled=False))) == []

    # Absent + enabled (legacy source) -> CREATE in WAVE_FOLLOW_UP with single POST
    [c_legacy] = await _plan(
        mgr,
        fake_gh,
        SharedConfig(
            pages=Pages(build_type="legacy", source=PagesSource(branch="main", path="/docs"))
        ),
    )
    assert (c_legacy.action, c_legacy.target, c_legacy.wave) == (
        Action.CREATE,
        "pages",
        WAVE_FOLLOW_UP,
    )
    await c_legacy.apply()
    assert fake_gh.calls_to("POST", _PAGES_URL)[0].json_body == {
        "build_type": "legacy",
        "source": {"branch": "main", "path": "/docs"},
    }
    assert fake_gh.calls_to("PUT", _PAGES_URL) == []

    # Absent + enabled with cname/https_enforced -> POST then follow-up PUT
    [c_cname] = await _plan(
        mgr,
        fake_gh,
        SharedConfig(pages=Pages(build_type="workflow", cname="example.com", https_enforced=True)),
    )
    await c_cname.apply()
    assert fake_gh.calls_to("POST", _PAGES_URL)[-1].json_body == {"build_type": "workflow"}
    assert fake_gh.calls_to("PUT", _PAGES_URL)[-1].json_body == {
        "cname": "example.com",
        "https_enforced": True,
    }

    # Existing matching -> noop; differing -> UPDATE in WAVE_FOLLOW_UP; disabled -> DELETE wave 0
    fake_gh.on(
        "GET",
        _PAGES_URL,
        {
            "build_type": "legacy",
            "source": {"branch": "main", "path": "/"},
            "cname": None,
            "https_enforced": True,
        },
    )
    assert (
        await _plan(
            mgr,
            fake_gh,
            SharedConfig(
                pages=Pages(
                    build_type="legacy",
                    source=PagesSource(branch="main", path="/"),
                    https_enforced=True,
                )
            ),
        )
        == []
    )
    [upd] = await _plan(
        mgr,
        fake_gh,
        SharedConfig(
            pages=Pages(build_type="legacy", source=PagesSource(branch="gh-pages", path="/"))
        ),
    )
    assert (upd.action, upd.wave) == (Action.UPDATE, WAVE_FOLLOW_UP)
    await upd.apply()
    assert fake_gh.calls_to("PUT", _PAGES_URL)[-1].json_body == {
        "build_type": "legacy",
        "source": {"branch": "gh-pages", "path": "/"},
    }

    [disable] = await _plan(mgr, fake_gh, SharedConfig(pages=Pages(enabled=False)))
    assert (disable.action, disable.wave) == (Action.DELETE, WAVE_DEFAULT)
    await disable.apply()
    assert len(fake_gh.calls_to("DELETE", _PAGES_URL)) == 1

    fake_gh.on("GET", _PAGES_URL, {"message": "Forbidden"}, status=403)
    with pytest.raises(GitHubError):
        await _plan(mgr, fake_gh, SharedConfig(pages=Pages(build_type="workflow")))


# ---------------------------------------------------------------------------
# ActionsManager
# ---------------------------------------------------------------------------

_ACTIONS_BASE = "/repos/org/repo/actions/permissions"


async def test_actions_selective_fetch_and_write_back(fake_gh: FakeGitHub) -> None:
    """Unset endpoints are never fetched; partial PUTs preserve live fields and omit absent keys."""
    mgr = ActionsManager()
    fake_gh.on("GET", f"{_ACTIONS_BASE}/workflow", {"can_approve_pull_request_reviews": False})
    fake_gh.on("PUT", f"{_ACTIONS_BASE}/workflow", None, status=204)

    [wf] = await _plan(
        mgr, fake_gh, SharedConfig(actions=ActionsConfig(can_approve_pull_request_reviews=True))
    )
    assert [c.path for c in fake_gh.calls] == [f"{_ACTIONS_BASE}/workflow"]
    assert (wf.target, wf.wave) == ("workflow permissions", WAVE_FOLLOW_UP)
    await wf.apply()
    assert fake_gh.calls_to("PUT", f"{_ACTIONS_BASE}/workflow")[0].json_body == {
        "can_approve_pull_request_reviews": True
    }

    fake_gh.on(
        "GET",
        _ACTIONS_BASE,
        {"enabled": True, "allowed_actions": "all", "sha_pinning_required": False},
    )
    fake_gh.on("PUT", _ACTIONS_BASE, None, status=204)
    [perm] = await _plan(
        mgr,
        fake_gh,
        SharedConfig(actions=ActionsConfig(allowed_actions="selected", sha_pinning_required=True)),
    )
    assert (perm.target, perm.wave) == ("permissions", WAVE_DEFAULT)
    await perm.apply()
    assert fake_gh.calls_to("PUT", _ACTIONS_BASE)[0].json_body == {
        "enabled": True,
        "allowed_actions": "selected",
        "sha_pinning_required": True,
    }

    fake_gh.on("GET", _ACTIONS_BASE, {"enabled": True, "allowed_actions": "selected"})
    fake_gh.on(
        "GET",
        f"{_ACTIONS_BASE}/selected-actions",
        {"github_owned_allowed": True, "verified_allowed": False, "patterns_allowed": []},
    )
    assert (
        await _plan(
            mgr,
            fake_gh,
            SharedConfig(
                actions=ActionsConfig(
                    allowed_actions="selected", selected_actions=SelectedActions()
                )
            ),
        )
        == []
    )


async def test_actions_all_seven_endpoints_and_wave_ordering(fake_gh: FakeGitHub) -> None:
    """All seven Actions endpoints reconcile concurrently with permissions before sub-endpoints."""
    endpoints = {
        _ACTIONS_BASE: {"enabled": False, "allowed_actions": "all", "sha_pinning_required": False},
        f"{_ACTIONS_BASE}/selected-actions": {
            "github_owned_allowed": False,
            "verified_allowed": False,
            "patterns_allowed": [],
        },
        f"{_ACTIONS_BASE}/workflow": {
            "default_workflow_permissions": "write",
            "can_approve_pull_request_reviews": False,
        },
        f"{_ACTIONS_BASE}/access": {"access_level": "none"},
        f"{_ACTIONS_BASE}/artifact-and-log-retention": {"days": 90},
        f"{_ACTIONS_BASE}/fork-pr-contributor-approval": {
            "approval_policy": "first_time_contributors"
        },
        f"{_ACTIONS_BASE}/fork-pr-workflows-private-repos": {
            "run_workflows_from_fork_pull_requests": False,
            "send_write_tokens_to_workflows": False,
            "send_secrets_and_variables": False,
        },
    }
    for url, body in endpoints.items():
        fake_gh.on("GET", url, body)
        fake_gh.on("PUT", url, None, status=204)

    desired = SharedConfig(
        actions=ActionsConfig(
            enabled=True,
            allowed_actions="selected",
            sha_pinning_required=True,
            selected_actions=SelectedActions(github_owned_allowed=True),
            default_workflow_permissions="read",
            can_approve_pull_request_reviews=True,
            access_level="organization",
            artifact_and_log_retention_days=30,
            fork_pr_contributor_approval="all_external_contributors",
            fork_pr_workflows_private_repos=ForkPrWorkflowsPrivateRepos(
                run_workflows_from_fork_pull_requests=True,
                send_write_tokens_to_workflows=True,
                send_secrets_and_variables=False,
            ),
        )
    )
    changes = await _plan(ActionsManager(), fake_gh, desired)

    assert len(changes) == 7
    assert all(c.action is Action.UPDATE for c in changes)
    by_target = {c.target: c for c in changes}
    assert by_target["permissions"].wave == WAVE_DEFAULT
    assert all(c.wave == WAVE_FOLLOW_UP for t, c in by_target.items() if t != "permissions")
    for change in changes:
        await change.apply()
    assert all(len(fake_gh.calls_to("PUT", url)) == 1 for url in endpoints)


# ---------------------------------------------------------------------------
# SecurityManager
# ---------------------------------------------------------------------------

_SEC_BASE = "/repos/org/repo"


def _analysis(*, secret_scanning: str | None, push_protection: str | None) -> dict[str, object]:
    return {
        "secret_scanning": {"status": secret_scanning} if secret_scanning else None,
        "secret_scanning_push_protection": {"status": push_protection} if push_protection else None,
    }


async def test_security_and_analysis_batching(fake_gh: FakeGitHub) -> None:
    """security_and_analysis batches only differing toggles into one WAVE_FOLLOW_UP PATCH."""
    mgr = SecurityManager()
    fake_gh.on("PATCH", _SEC_BASE, {})
    repo = make_repo(
        security_and_analysis=_analysis(secret_scanning="disabled", push_protection="enabled")
    )
    [change] = await _plan(
        mgr,
        fake_gh,
        SharedConfig(security=Security(secret_scanning=True, secret_scanning_push_protection=True)),
        repo,
    )
    assert (change.target, change.wave, change.before, change.after) == (
        "security_and_analysis",
        WAVE_FOLLOW_UP,
        {"secret_scanning": "disabled"},
        {"secret_scanning": "enabled"},
    )
    await change.apply()
    assert fake_gh.calls_to("PATCH", _SEC_BASE)[0].json_body == {
        "security_and_analysis": {"secret_scanning": {"status": "enabled"}}
    }

    synced = make_repo(
        security_and_analysis=_analysis(secret_scanning="enabled", push_protection="enabled")
    )
    assert (
        await _plan(mgr, fake_gh, SharedConfig(security=Security(secret_scanning=True)), synced)
        == []
    )

    [missing] = await _plan(
        mgr,
        fake_gh,
        SharedConfig(security=Security(secret_scanning=True)),
        make_repo(security_and_analysis={"secret_scanning": None}),
    )
    assert missing.before == {"secret_scanning": None}


@pytest.mark.parametrize(
    ("field", "path", "disabled_resp", "enabled_resp", "expected_wave"),
    [
        (
            "vulnerability_alerts",
            f"{_SEC_BASE}/vulnerability-alerts",
            (404, {"message": "Not Found"}),
            (204, None),
            WAVE_DEFAULT,
        ),
        (
            "automated_security_fixes",
            f"{_SEC_BASE}/automated-security-fixes",
            (200, {"enabled": False}),
            (200, {"enabled": True}),
            WAVE_FOLLOW_UP,
        ),
        (
            "private_vulnerability_reporting",
            f"{_SEC_BASE}/private-vulnerability-reporting",
            (404, {"message": "Not Found"}),
            (200, {"enabled": True}),
            WAVE_DEFAULT,
        ),
    ],
    ids=["vulnerability_alerts", "automated_security_fixes", "private_vulnerability_reporting"],
)
async def test_security_toggle_endpoints(
    fake_gh: FakeGitHub,
    *,
    field: str,
    path: str,
    disabled_resp: tuple[int, object],
    enabled_resp: tuple[int, object],
    expected_wave: int,
) -> None:
    """Each security toggle handles noop, PUT enable, DELETE disable, and 403 propagation."""
    mgr = SecurityManager()
    want_on = SharedConfig(security=Security.model_validate({field: True}))
    want_off = SharedConfig(security=Security.model_validate({field: False}))
    fake_gh.on("PUT", path, None, status=204)
    fake_gh.on("DELETE", path, None, status=204)

    fake_gh.on("GET", path, disabled_resp[1], status=disabled_resp[0])
    assert await _plan(mgr, fake_gh, want_off) == []
    [enable] = await _plan(mgr, fake_gh, want_on)
    assert (enable.target, enable.wave, enable.before, enable.after) == (
        field,
        expected_wave,
        False,
        True,
    )
    await enable.apply()
    assert len(fake_gh.calls_to("PUT", path)) == 1

    fake_gh.on("GET", path, enabled_resp[1], status=enabled_resp[0])
    assert await _plan(mgr, fake_gh, want_on) == []
    [disable] = await _plan(mgr, fake_gh, want_off)
    assert (disable.before, disable.after) == (True, False)
    await disable.apply()
    assert len(fake_gh.calls_to("DELETE", path)) == 1

    fake_gh.on("GET", path, {"message": "Forbidden"}, status=403)
    with pytest.raises(GitHubError):
        await _plan(mgr, fake_gh, want_on)


async def test_security_every_field_waves_and_non_json_error(fake_gh: FakeGitHub) -> None:
    """Every Security field is managed with proper wave order, and non-JSON 4xx raises cleanly."""
    repo = make_repo(
        security_and_analysis=_analysis(secret_scanning="disabled", push_protection="disabled")
    )
    fake_gh.on("GET", f"{_SEC_BASE}/automated-security-fixes", {"enabled": False})
    fake_gh.on("GET", f"{_SEC_BASE}/private-vulnerability-reporting", {"enabled": False})
    desired = SharedConfig(
        security=Security(
            secret_scanning=True,
            secret_scanning_push_protection=True,
            vulnerability_alerts=True,
            automated_security_fixes=True,
            private_vulnerability_reporting=True,
        )
    )
    changes = await _plan(SecurityManager(), fake_gh, desired, repo)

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
    assert by_target["vulnerability_alerts"].wave == WAVE_DEFAULT
    assert by_target["automated_security_fixes"].wave > by_target["vulnerability_alerts"].wave
    assert by_target["security_and_analysis"].wave > WAVE_DEFAULT

    async with AsyncGitHubClient(
        "tok",
        options=ClientOptions(base_backoff=0.0),
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(403, text="<html>Forbidden</html>")
        ),
    ) as gh:
        with pytest.raises(GitHubError) as caught:
            await SecurityManager().plan(
                gh, make_repo(), SharedConfig(security=Security(vulnerability_alerts=True))
            )
    assert caught.value.status == 403
    assert "Forbidden" in str(caught.value.data)
