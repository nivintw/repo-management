# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the Projects v2 board schema manager and roadmap automations."""

import datetime as dt
from collections.abc import Sequence
from typing import Any, Literal, cast

import pytest

from repo_management.changes import WAVE_FOLLOW_UP, Action
from repo_management.client import GitHubError
from repo_management.config import ConfigError, ProjectField, ProjectFieldOption, ProjectsConfig
from repo_management.managers.projects import (
    AmbiguousProjectError,
    ProjectNotFoundError,
    ProjectSchemaError,
    ProjectsManager,
)
from repo_management.roadmap import (
    Board,
    BoardItem,
    Health,
    StatusFieldInfo,
    build_status_update,
    days_since_last_update,
    desired_status,
    fetch_board,
    plan_reconcile,
    post_status_update,
    render_insights_svg,
)

PROJECT_ID = "PVT_board"
OWNER_ID = "U_owner"
# Distinct from the fixture board number (2) so create paths can't accidentally reuse it.
NEW_NUMBER = 7
TODAY = dt.date(2026, 7, 8)
TITLE = "Fleet Roadmap"
DATE_TARGET = ProjectField(name="Target", data_type="date")
TEXT_LABELS = ProjectField(name="Labels", data_type="text")
STATUS_OPTIONS = {"Todo": "o_todo", "Ready": "o_ready", "In Progress": "o_prog", "Done": "o_done"}


# --- shared builders & GraphQL fake -----------------------------------------------------


def _opt(name: str, color: str = "GRAY", description: str | None = "") -> dict[str, Any]:
    return {"id": f"opt_{name}", "name": name, "color": color, "description": description}


def _opt_in(name: str, color: str = "GRAY", *, keep_id: bool = True) -> dict[str, Any]:
    base: dict[str, Any] = {"name": name, "color": color, "description": ""}
    return base | ({"id": f"opt_{name}"} if keep_id else {})


def _select(name: str, *options: str | dict[str, Any]) -> dict[str, Any]:
    nodes = [_opt(o) if isinstance(o, str) else o for o in options]
    return {
        "__typename": "ProjectV2SingleSelectField",
        "id": f"fld_{name}",
        "name": name,
        "dataType": "SINGLE_SELECT",
        "options": nodes,
    }


def _plain(name: str, data_type: str) -> dict[str, Any]:
    return {
        "__typename": "ProjectV2FieldCommon",
        "id": f"fld_{name}",
        "name": name,
        "dataType": data_type,
    }


def _seeded_fields() -> list[dict[str, Any]]:
    """Built-in fields GitHub seeds onto every newly created board."""
    return [
        _select("Status", "Todo", "In Progress", "Done"),
        _plain("Title", "TITLE"),
        _plain("Assignees", "ASSIGNEES"),
        _plain("Labels", "LABELS"),
    ]


def _entry(number: int, title: str, *, closed: bool = False) -> dict[str, Any]:
    return {"number": number, "title": title, "closed": closed}


def _status(*names: str) -> ProjectField:
    opts = [ProjectFieldOption(name=n) for n in names]
    return ProjectField(name="Status", data_type="single_select", options=opts)


def _cfg(
    *fields: ProjectField,
    title: str | None = None,
    owner_type: Literal["user", "organization"] = "user",
) -> ProjectsConfig:
    if title is not None:
        return ProjectsConfig(
            owner="nivintw", owner_type=owner_type, title=title, fields=list(fields)
        )
    return ProjectsConfig(owner="nivintw", owner_type=owner_type, number=2, fields=list(fields))


def _item(
    number: int | None = 1,
    *,
    repo: str = "repo-management",
    title: str | None = None,
    state: str = "OPEN",
    status: str | None = None,
    phase: str | None = None,
    labels: tuple[str, ...] = (),
    closed_at: str | None = None,
    target: str | None = None,
    start: str | None = None,
    item_id: str = "I1",
) -> BoardItem:
    return BoardItem(
        id=item_id,
        repo=repo,
        number=number,
        title=f"item {number}" if title is None else title,
        state=state,
        closed_at=closed_at,
        labels=list(labels),
        phase=phase,
        status=status,
        start=start,
        target=target,
    )


def _board(
    *items: BoardItem,
    last_update: str | None = None,
    phases: tuple[str, ...] = (),
    with_status_field: bool = True,
) -> Board:
    sf = StatusFieldInfo(id="F_status", options=STATUS_OPTIONS) if with_status_field else None
    return Board(
        id="PROJ",
        title=TITLE,
        url="https://github.com/users/nivintw/projects/2",
        last_update=last_update,
        phase_order=list(phases),
        status_field=sf,
        items=list(items),
    )


def _page(
    nodes: list[dict[str, Any]],
    *,
    cursor: str | None = None,
    last_update: str | None = "2026-07-06T00:00:00Z",
) -> dict[str, Any]:
    status_f = {"id": "F_status", "name": "Status", "options": [{"id": "o1", "name": "Todo"}]}
    phase_f = {"id": "F_phase", "name": "Phase", "options": [{"id": "p1", "name": "P1"}]}
    return {
        "user": {
            "projectV2": {
                "id": "PROJ",
                "title": TITLE,
                "url": "https://example/2",
                "statusUpdates": {"nodes": [{"createdAt": last_update}] if last_update else []},
                "fields": {"nodes": [{}, status_f, phase_f]},
                "items": {
                    "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
                    "nodes": nodes,
                },
            }
        }
    }


def _node(number: int, *, item_id: str, archived: bool = False) -> dict[str, Any]:
    return {
        "id": item_id,
        "isArchived": archived,
        "fieldValues": {
            "nodes": [
                {"name": "Todo", "field": {"name": "Status"}},
                {"name": "P1", "field": {"name": "Phase"}},
                {"date": "2026-07-01", "field": {"name": "Target"}},
                {},
            ]
        },
        "content": {
            "number": number,
            "title": f"t{number}",
            "state": "OPEN",
            "closedAt": None,
            "repository": {"name": "repo-management"},
            "labels": {"nodes": [{"name": "status:ready"}]},
        },
    }


class FakeGQL:
    """In-memory GraphQL double serving both ProjectsManager and roadmap operations."""

    def __init__(
        self,
        fields: list[dict[str, Any]] | None = None,
        *,
        root: str = "user",
        boards: Sequence[dict[str, Any]] | None = (),
        owner_id: str | None = OWNER_ID,
        created_title: str | None = None,
        page_size: int = 100,
        pages: Sequence[dict[str, Any]] | None = None,
        fail_field: str | None = None,
    ) -> None:
        """Seed board schema state, board listing, or queued roadmap fetch pages."""
        self._fields = fields
        self._root = root
        self._boards = None if boards is None else list(boards)
        self._owner_id = owner_id
        self._created_title = created_title
        self._page_size = page_size
        self._pages = None if pages is None else list(pages)
        self._fail_field = fail_field
        self.mutations: list[Any] = []
        self.created: list[Any] = []
        self.documents: list[str] = []

    async def query(self, document: str, /, **variables: object) -> dict[str, Any]:
        """Dispatch a GraphQL document, recording call order and mutation inputs."""
        payload = cast("dict[str, Any]", variables.get("input"))
        routes = (
            ("createProjectV2Field", "create-field", lambda: self._create_field(payload)),
            ("updateProjectV2Field", "update-field", lambda: self._update_field(payload)),
            ("createProjectV2(", "create-board", lambda: self._create_board(payload)),
            ("mutation", "roadmap-mutation", lambda: self._record_mutation(payload)),
            ("projectsV2(first:", "list-boards", lambda: self._list(variables.get("cursor"))),
            ("projectV2(number:", "fetch-board", self._fetch_board),
            ("{ id }", "owner-id", self._resolve_owner),
        )
        for marker, tag, handler in routes:
            if marker in document:
                self.documents.append(tag)
                return handler()
        msg = f"FakeGQL got an unrecognized document: {document!r}"
        raise AssertionError(msg)

    def seed_board(self, number: int, title: str, *, closed: bool = False) -> None:
        """Insert a board out of band (simulating a concurrent actor)."""
        if self._boards is not None:
            self._boards.append(_entry(number, title, closed=closed))

    def _resolve_owner(self) -> dict[str, Any]:
        return {self._root: None if self._owner_id is None else {"id": self._owner_id}}

    def _record_mutation(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.mutations.append(payload)
        return {}

    def _fetch_board(self) -> dict[str, Any]:
        if self._pages is not None:
            return self._pages.pop(0)
        proj = (
            None if self._fields is None else {"id": PROJECT_ID, "fields": {"nodes": self._fields}}
        )
        return {self._root: {"projectV2": proj}}

    def _create_board(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.created.append(payload)
        title = self._created_title if self._created_title is not None else payload["title"]
        self.seed_board(NEW_NUMBER, title)
        node = {"id": PROJECT_ID, "number": NEW_NUMBER, "title": title}
        return {"createProjectV2": {"projectV2": node}}

    def _create_field(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["name"] == self._fail_field:
            raise GitHubError(422, "field rejected")
        self.mutations.append(payload)
        opts = payload.get("singleSelectOptions")
        if opts is None:
            node = _plain(payload["name"], payload["dataType"])
        else:
            parsed = [_opt(o["name"], o["color"], o["description"]) for o in opts]
            node = _select(payload["name"], *parsed)
        if self._fields is not None:
            self._fields.append(node)
        return {}

    def _update_field(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.mutations.append(payload)
        for node in self._fields or []:
            if node.get("id") == payload["fieldId"]:
                node["options"] = [
                    _opt(o["name"], o["color"], o["description"])
                    for o in payload["singleSelectOptions"]
                ]
        return {}

    def _list(self, cursor: object) -> dict[str, Any]:
        if self._boards is None:
            return {self._root: {"projectsV2": None}}
        start = 0 if cursor is None else int(str(cursor))
        chunk = self._boards[start : start + self._page_size]
        end = start + len(chunk)
        page = {"hasNextPage": end < len(self._boards), "endCursor": str(end)}
        return {self._root: {"projectsV2": {"nodes": chunk, "pageInfo": page}}}


# --- ProjectsManager: schema reconciliation ---------------------------------------------


@pytest.mark.parametrize(
    ("fields", "config", "root", "boards"),
    [
        ([_select("Status", "Todo", "Done")], _cfg(_status("Todo", "Done")), "user", ()),
        ([_select("Status", _opt("Todo", description=None))], _cfg(_status("Todo")), "user", ()),
        ([{}, _select("Status", "Todo")], _cfg(_status("Todo")), "user", ()),
        (
            [_select("Status", "Todo")],
            _cfg(_status("Todo"), owner_type="organization"),
            "organization",
            (),
        ),
        (
            _seeded_fields(),
            _cfg(_status("Todo", "In Progress", "Done")),
            "user",
            [_entry(2, TITLE, closed=True)],
        ),
    ],
    ids=["exact", "null-desc", "empty-union-node", "org-root", "closed-by-number"],
)
async def test_in_sync_plans_no_changes(
    fields: list[dict[str, Any]],
    config: ProjectsConfig,
    root: str,
    boards: Sequence[dict[str, Any]],
) -> None:
    """In-sync boards (including null descriptions, empty nodes, orgs, numbered closed) noop."""
    assert await ProjectsManager(FakeGQL(fields, root=root, boards=boards)).plan(config) == []


@pytest.mark.parametrize(
    ("field", "expected_after", "expected_mutation"),
    [
        (
            _status("Todo", "Done"),
            {"data_type": "single_select", "options": ["Todo", "Done"]},
            {
                "projectId": PROJECT_ID,
                "dataType": "SINGLE_SELECT",
                "name": "Status",
                "singleSelectOptions": [
                    _opt_in("Todo", keep_id=False),
                    _opt_in("Done", keep_id=False),
                ],
            },
        ),
        (
            DATE_TARGET,
            {"data_type": "date"},
            {"projectId": PROJECT_ID, "dataType": "DATE", "name": "Target"},
        ),
    ],
    ids=["single-select", "date"],
)
async def test_create_missing_field(
    field: ProjectField, expected_after: dict[str, Any], expected_mutation: dict[str, Any]
) -> None:
    """Missing declared fields plan CREATE and send the matching createProjectV2Field input."""
    gql = FakeGQL([])
    changes = await ProjectsManager(gql).plan(_cfg(field))
    assert [(c.action, c.target, c.after) for c in changes] == [
        (Action.CREATE, f"field:{field.name}", expected_after)
    ]
    await changes[0].apply()
    assert gql.mutations == [expected_mutation]


@pytest.mark.parametrize(
    ("live_names", "desired", "expected_target", "expected_payload"),
    [
        (
            ["Todo", "Done"],
            _status("Todo", "Ready", "Done"),
            "field:Status:options",
            [_opt_in("Todo"), _opt_in("Ready", keep_id=False), _opt_in("Done")],
        ),
        (
            ["Todo", "Done", "Wontfix"],
            _status("Todo", "Done"),
            "field:Status:options (removes Wontfix)",
            [_opt_in("Todo"), _opt_in("Done")],
        ),
        (
            ["Todo", "Done"],
            _status("Done", "Todo"),
            "field:Status:options",
            [_opt_in("Done"), _opt_in("Todo")],
        ),
        (
            ["Todo"],
            ProjectField(
                name="Status",
                data_type="single_select",
                options=[ProjectFieldOption(name="Todo", color="RED")],
            ),
            "field:Status:options",
            [_opt_in("Todo", color="RED")],
        ),
    ],
    ids=["add", "remove", "reorder", "recolor"],
)
async def test_reconcile_single_select_options(
    live_names: list[str],
    desired: ProjectField,
    expected_target: str,
    expected_payload: list[dict[str, Any]],
) -> None:
    """Option additions, removals, reorders, and recolors plan UPDATE and preserve option ids."""
    gql = FakeGQL([_select("Status", *live_names)])
    changes = await ProjectsManager(gql).plan(_cfg(desired))
    assert [(c.action, c.target, c.before, c.after) for c in changes] == [
        (Action.UPDATE, expected_target, live_names, [o["name"] for o in expected_payload])
    ]
    await changes[0].apply()
    assert gql.mutations == [{"fieldId": "fld_Status", "singleSelectOptions": expected_payload}]


async def test_field_type_mismatch_emits_unresolved_diagnostic() -> None:
    """An existing field with a different data type blocks the plan with a diagnostic."""
    gql = FakeGQL([_plain("Status", "TEXT")])
    changes = await ProjectsManager(gql).plan(_cfg(_status("Todo", "Done")))
    assert len(changes) == 1
    assert changes[0].unresolved
    assert changes[0].target == "field:Status"
    assert "field-type mutation" in (changes[0].error or "")
    assert gql.mutations == []


# --- ProjectsManager: title resolution, creation, and errors ----------------------------


@pytest.mark.parametrize(
    ("boards", "page_size", "expected_number"),
    [
        ([_entry(2, TITLE)], 100, 2),
        ([_entry(1, "One"), _entry(2, "Two"), _entry(3, TITLE)], 1, 3),
        ([_entry(2, TITLE, closed=True), _entry(7, TITLE)], 100, 7),
    ],
    ids=["adopt-existing", "paginated", "ignores-closed-duplicate"],
)
async def test_title_resolution_adopts_open_board(
    boards: list[dict[str, Any]], page_size: int, expected_number: int
) -> None:
    """Title lookup finds open boards across pages, ignores closed ones, and never recreates."""
    gql = FakeGQL([_select("Status", "Todo")], boards=boards, page_size=page_size)
    manager = ProjectsManager(gql)
    changes = await manager.plan(_cfg(_status("Todo", "Done"), title=TITLE))
    assert manager.number == expected_number
    assert [c.action for c in changes] == [Action.UPDATE]
    assert gql.created == []


@pytest.mark.parametrize(
    "initial_boards",
    [[_entry(2, "Something Else")], [_entry(2, TITLE, closed=True)]],
    ids=["absent-title", "closed-only"],
)
async def test_create_board_reconciles_fields_and_is_idempotent(
    initial_boards: list[dict[str, Any]],
) -> None:
    """Missing or closed-only title creates the board, reconciles fields, and converges."""
    gql = FakeGQL(_seeded_fields(), boards=initial_boards)
    manager = ProjectsManager(gql)
    config = _cfg(_status("Todo", "Done"), DATE_TARGET, title=TITLE)

    changes = await manager.plan(config)
    assert [(c.action, c.target, c.after) for c in changes] == [
        (
            Action.CREATE,
            f"board:{TITLE}",
            {
                "owner": "nivintw",
                "title": TITLE,
                "fields": {
                    "Status": {"data_type": "single_select", "options": ["Todo", "Done"]},
                    "Target": {"data_type": "date"},
                },
            },
        )
    ]

    await changes[0].apply()
    assert gql.created == [{"ownerId": OWNER_ID, "title": TITLE}]
    # Seeded Status is updated in place; genuinely new Target is created against the new board id.
    assert [m for m in gql.mutations if "projectId" in m] == [
        {"projectId": PROJECT_ID, "dataType": "DATE", "name": "Target"}
    ]
    updated = [m for m in gql.mutations if "fieldId" in m]
    assert [m["fieldId"] for m in updated] == ["fld_Status"]
    assert [o["name"] for o in updated[0]["singleSelectOptions"]] == ["Todo", "Done"]
    # The create mutation returns the board number directly — never re-list after creating.
    after_create = gql.documents[gql.documents.index("create-board") :]
    assert after_create[:2] == ["create-board", "fetch-board"]
    assert "list-boards" not in after_create

    assert await manager.plan(config) == []
    assert len(gql.created) == 1


async def test_apply_adopts_board_created_since_plan() -> None:
    """A same-titled board created between plan and apply is adopted instead of duplicated."""
    gql = FakeGQL([_select("Status", "Todo")], boards=[])
    changes = await ProjectsManager(gql).plan(_cfg(_status("Todo"), title=TITLE))
    assert changes[0].action is Action.CREATE

    gql.seed_board(2, TITLE)
    await changes[0].apply()
    assert gql.created == []
    assert "create-board" not in gql.documents


@pytest.mark.parametrize(
    ("gql_kwargs", "config", "exc_type", "match"),
    [
        ({"fields": None}, _cfg(_status("Todo")), ProjectNotFoundError, "not found"),
        (
            {"fields": [], "boards": None},
            _cfg(_status("Todo"), title=TITLE),
            ProjectNotFoundError,
            "can't list Projects v2 boards",
        ),
        (
            {"fields": [], "boards": [_entry(2, TITLE), _entry(9, TITLE)]},
            _cfg(_status("Todo"), title=TITLE),
            AmbiguousProjectError,
            r"2 Projects v2 boards titled .*#2, #9",
        ),
    ],
    ids=["missing-numbered", "unlistable-owner", "ambiguous-title"],
)
async def test_plan_errors(
    gql_kwargs: dict[str, Any], config: ProjectsConfig, exc_type: type[Exception], match: str
) -> None:
    """Missing boards, unlistable owners, and ambiguous titles fail loudly without creating."""
    gql = FakeGQL(**gql_kwargs)
    with pytest.raises(exc_type, match=match):
        await ProjectsManager(gql).plan(config)
    assert gql.created == []


@pytest.mark.parametrize(
    ("gql_kwargs", "fields", "exc_type", "match", "expect_created"),
    [
        ({"owner_id": None}, (_status("Todo"),), ProjectNotFoundError, "can't resolve user", 0),
        ({"created_title": "Other"}, (_status("Todo"),), ProjectSchemaError, "stored its title", 1),
        ({}, (DATE_TARGET, TEXT_LABELS), ConfigError, "field-type mutation", 1),
        ({"fail_field": "Target"}, (DATE_TARGET,), ProjectSchemaError, "field rejected", 1),
    ],
    ids=["unresolvable-owner", "title-mismatch", "unresolvable-builtin", "field-github-error"],
)
async def test_create_board_apply_errors(
    gql_kwargs: dict[str, Any],
    fields: tuple[ProjectField, ...],
    exc_type: type[Exception],
    match: str,
    expect_created: int,
) -> None:
    """Board-creation apply failures raise specific errors and avoid partial field writes."""
    gql = FakeGQL(_seeded_fields(), boards=[], **gql_kwargs)
    changes = await ProjectsManager(gql).plan(_cfg(*fields, title=TITLE))
    with pytest.raises(exc_type, match=match):
        await changes[0].apply()
    assert len(gql.created) == expect_created
    assert gql.mutations == []


# --- roadmap: status update -------------------------------------------------------------


@pytest.mark.parametrize(
    ("items", "last_update", "expected_health", "expected_snippet"),
    [
        ((_item(1, state="CLOSED", closed_at="2026-07-07"),), None, "COMPLETE", "1 closed, 0 open"),
        (
            (_item(1, phase="P1 Safety", target="2026-07-01", status="In Progress"),),
            None,
            "OFF_TRACK",
            "**Overdue phases:** P1 Safety",
        ),
        (
            tuple(_item(n, status="Blocked", item_id=f"I{n}") for n in range(3)),
            None,
            "AT_RISK",
            "**Blocked:**",
        ),
        ((_item(1, status="Ready"),), "2026-07-06", "AT_RISK", "Nothing merged this week."),
        (
            (
                _item(1, phase="P2 MkDocs", target="2026-07-01", status="In Progress"),
                _item(2, state="CLOSED", closed_at="2026-07-07", item_id="I2"),
            ),
            "2026-07-06",
            "AT_RISK",
            "**Overdue phases:** P2 MkDocs",
        ),
        (
            (
                _item(1, status="In Progress"),
                _item(2, state="CLOSED", closed_at="2026-07-07", item_id="I2"),
            ),
            "2026-07-06",
            "ON_TRACK",
            "1 closed, 1 open",
        ),
        ((_item(1, status="In Progress", target="bad"),), None, "ON_TRACK", "0 closed, 1 open"),
    ],
    ids=["complete", "off-track", "blocked", "stalled", "overdue", "on-track", "bad-date"],
)
def test_status_health(
    items: tuple[BoardItem, ...],
    last_update: str | None,
    expected_health: Health,
    expected_snippet: str,
) -> None:
    """Health classification follows precedence and tolerates malformed dates."""
    health, body = build_status_update(_board(*items, last_update=last_update), TODAY)
    assert health == expected_health
    assert expected_snippet in body


def test_status_body_sections_and_escaping() -> None:
    """Status body dates to Monday, filters up-next to earliest open phase, and escapes text."""
    monday = TODAY - dt.timedelta(days=TODAY.weekday())
    board = _board(
        _item(1, state="CLOSED", closed_at="2026-07-07", title="@ghost a<b & c", phase="P1 <b>"),
        _item(2, status="Blocked", item_id="I2"),
        _item(3, status="Ready", phase="P2 MkDocs", item_id="I3"),
        _item(4, status="Ready", phase="P1 Safety", item_id="I4"),
        _item(5, status="In Progress", item_id="I5"),
        last_update="2026-07-06",
        phases=("P1 Safety", "P2 MkDocs"),
    )
    _, body = build_status_update(board, TODAY)
    assert f"**Week of {monday:%b %d}** — 1 closed, 4 open" in body
    assert "**Shipped this week**" in body
    assert "@ghost" not in body
    assert "@\u200bghost a&lt;b &amp; c" in body
    assert "P1 &lt;b&gt;" in body
    assert "<b>" not in body
    assert "**In flight:** 1 — repo-management#5" in body
    assert "**Blocked:** repo-management#2" in body
    up_next = body.split("**Up next**", 1)[1]
    assert "#4" in up_next
    assert "#3" not in up_next


def test_days_since_last_update() -> None:
    """Returns whole days since the last status update, or None when absent."""
    assert days_since_last_update(_board(last_update="2026-07-06T00:00:00Z"), TODAY) == 2
    assert days_since_last_update(_board(), TODAY) is None


@pytest.mark.parametrize(
    ("items", "health", "expected_dates"),
    [
        (
            (
                _item(1, start="2026-07-13", target="2026-08-01"),
                _item(2, start="2026-07-20", target="2026-09-21", item_id="I2"),
            ),
            "ON_TRACK",
            {"startDate": "2026-07-13", "targetDate": "2026-09-21"},
        ),
        ((_item(1),), "COMPLETE", {}),
    ],
    ids=["item-date-span", "omits-absent-dates"],
)
async def test_post_status_update(
    items: tuple[BoardItem, ...], health: Health, expected_dates: dict[str, str]
) -> None:
    """Status update mutation includes min/max item dates when present and omits them otherwise."""
    gql = FakeGQL()
    await post_status_update(gql, _board(*items), health, "body")
    assert gql.mutations == [
        {"projectId": "PROJ", "status": health, "body": "body"} | expected_dates
    ]


# --- roadmap: reconcile & insights ------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "labels", "expected"),
    [
        ("CLOSED", (), "Done"),
        ("MERGED", (), "Done"),
        ("OPEN", ("status:blocked",), "Blocked"),
        ("OPEN", ("status:in-review",), "In Review"),
        ("OPEN", ("status:in-progress",), "In Progress"),
        ("OPEN", ("status:ready",), "Ready"),
        ("OPEN", ("status:triage",), "Todo"),
        ("OPEN", (), None),
        ("OPEN", ("area:docs",), None),
        ("OPEN", ("status:ready", "status:blocked"), None),
    ],
)
def test_desired_status(state: str, labels: tuple[str, ...], expected: str | None) -> None:
    """State and single status:* labels map to Status; missing or conflicting labels yield None."""
    assert desired_status(_item(state=state, labels=labels)) == expected


async def test_plan_reconcile_updates_status_and_archives_stale_closed() -> None:
    """Drifted items get Status UPDATE; closed items older than cutoff get follow-up archive."""
    gql = FakeGQL()
    board = _board(
        _item(1, state="OPEN", status="Todo", labels=("status:ready",), item_id="ready-item"),
        _item(2, state="CLOSED", status="Done", closed_at="2026-06-01", item_id="old-item"),
        _item(3, state="CLOSED", status="Done", closed_at="2026-07-07", item_id="recent-item"),
    )
    changes = plan_reconcile(gql, board, TODAY, archive_after_days=14)
    assert [(c.action, c.target, c.before, c.after) for c in changes] == [
        (Action.UPDATE, "status:repo-management#1", "Todo", "Ready"),
        (Action.DELETE, "archive:repo-management#2", "Done", None),
    ]
    assert changes[1].wave == WAVE_FOLLOW_UP

    for change in changes:
        await change.apply()
    assert gql.mutations == [
        {
            "projectId": "PROJ",
            "itemId": "ready-item",
            "fieldId": "F_status",
            "value": {"singleSelectOptionId": "o_ready"},
        },
        {"projectId": "PROJ", "itemId": "old-item"},
    ]


@pytest.mark.parametrize(
    "board",
    [
        _board(_item(1, state="OPEN", status="Todo", labels=("status:in-review",))),
        _board(_item(1, state="OPEN", status="In Progress", labels=())),
        _board(_item(None, state="OPEN", status="Todo", labels=("status:ready",))),
        _board(_item(1), with_status_field=False),
    ],
    ids=["missing-option", "unlabeled-open", "draft-item", "no-status-field"],
)
def test_plan_reconcile_noops(board: Board) -> None:
    """Missing options, unlabeled items, drafts, and boards without Status yield no changes."""
    assert plan_reconcile(FakeGQL(), board, TODAY, archive_after_days=None) == []


def test_render_insights_svg() -> None:
    """Insights SVG renders three chart headings and escapes item-derived text."""
    board = _board(
        _item(1, repo="a<b", status="Todo", phase="P1 Safety"),
        _item(2, repo="a<b", status="Todo", phase="P1 Safety", item_id="I2"),
    )
    svg = render_insights_svg(board)
    assert svg.startswith("<svg")
    assert svg.count('class="h"') == 3
    assert "a&lt;b" in svg
    assert "<b" not in svg.replace("a&lt;b", "")


# --- roadmap: fetch_board ---------------------------------------------------------------


async def test_fetch_board_paginates_filters_and_parses() -> None:
    """fetch_board walks pages, skips content-less/archived items, and handles absent updates."""
    gql = FakeGQL(
        pages=[
            _page(
                [
                    _node(1, item_id="I1"),
                    {"id": "x", "fieldValues": {"nodes": []}, "content": None},
                    _node(9, item_id="arch", archived=True),
                ],
                cursor="c",
                last_update=None,
            ),
            _page([_node(2, item_id="I2")]),
        ]
    )
    board = await fetch_board(gql, _cfg(_status("Todo")))
    assert [item.number for item in board.items] == [1, 2]
    assert (board.last_update, board.phase_order) == (None, ["P1"])
    assert board.status_field is not None
    assert board.status_field.options == {"Todo": "o1"}
    assert (board.items[0].status, board.items[0].target, board.items[0].labels) == (
        "Todo",
        "2026-07-01",
        ["status:ready"],
    )
    assert gql.documents.count("list-boards") == 0


async def test_fetch_board_titled_resolves_once_across_pages() -> None:
    """Title-addressed fetch hoists number resolution outside the item pagination loop."""
    gql = FakeGQL(
        pages=[_page([_node(1, item_id="I1")], cursor="c"), _page([_node(2, item_id="I2")])],
        boards=[_entry(2, TITLE)],
    )
    board = await fetch_board(gql, _cfg(_status("Todo"), title=TITLE))
    assert [item.number for item in board.items] == [1, 2]
    assert gql.documents.count("list-boards") == 1


@pytest.mark.parametrize(
    ("gql_kwargs", "config", "match"),
    [
        ({"boards": []}, _cfg(_status("Todo"), title=TITLE), "create it with 'projects apply'"),
        ({"pages": [{"user": {"projectV2": None}}]}, _cfg(_status("Todo")), "not found"),
    ],
    ids=["missing-titled", "missing-numbered"],
)
async def test_fetch_board_errors(
    gql_kwargs: dict[str, Any], config: ProjectsConfig, match: str
) -> None:
    """Missing boards raise ProjectNotFoundError for both title and number addressing."""
    with pytest.raises(ProjectNotFoundError, match=match):
        await fetch_board(FakeGQL(**gql_kwargs), config)
