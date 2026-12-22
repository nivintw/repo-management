# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Manager for a GitHub Projects v2 board — the board itself, and its custom-field schema."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from repo_management.changes import Action, Change
from repo_management.client import GitHubError, api_message
from repo_management.config import ConfigError

if TYPE_CHECKING:
    from repo_management.config import ProjectField, ProjectsConfig
    from repo_management.graphql import GraphQL

_FIELD_TYPE = {
    "single_select": "SINGLE_SELECT",
    "date": "DATE",
    "text": "TEXT",
    "number": "NUMBER",
}

_PROJECT_QUERY = """
query($owner:String!, $number:Int!){
  %(root)s(login:$owner){
    projectV2(number:$number){
      id
      fields(first:50){
        nodes{
          __typename
          ... on ProjectV2FieldCommon { id name dataType }
          ... on ProjectV2SingleSelectField {
            id name
            options{ id name color description }
          }
        }
      }
    }
  }
}
"""

_CREATE_FIELD = """
mutation($input: CreateProjectV2FieldInput!){
  createProjectV2Field(input:$input){
    projectV2Field{ ... on ProjectV2FieldCommon { id name } }
  }
}
"""

_UPDATE_FIELD = """
mutation($input: UpdateProjectV2FieldInput!){
  updateProjectV2Field(input:$input){
    projectV2Field{ ... on ProjectV2FieldCommon { id name } }
  }
}
"""

_LIST_PROJECTS_QUERY = """
query($owner:String!, $cursor:String){
  %(root)s(login:$owner){
    projectsV2(first:100, after:$cursor){
      nodes{ number title closed }
      pageInfo{ hasNextPage endCursor }
    }
  }
}
"""

_OWNER_ID_QUERY = """
query($owner:String!){
  %(root)s(login:$owner){ id }
}
"""

_CREATE_PROJECT = """
mutation($input: CreateProjectV2Input!){
  createProjectV2(input:$input){
    projectV2{ id number title }
  }
}
"""

_ACCESS_HINT = (
    "check owner/owner_type and that the token has Projects access (a user-owned board needs "
    "a classic PAT with the 'project' scope; a fine-grained PAT's Projects permission covers "
    "org-owned boards only)"
)


def _field_summary(field: ProjectField) -> dict[str, Any]:
    """A field's desired state for display in a plan: its type, plus any option names."""
    summary: dict[str, Any] = {"data_type": field.data_type}
    if field.options is not None:
        summary["options"] = [option.name for option in field.options]
    return summary


async def _query_owner(
    gql: GraphQL, config: ProjectsConfig, document: str, /, **variables: object
) -> dict[str, Any]:
    """Run an owner-rooted query and return the owner node — ``{}`` when it isn't readable."""
    root = "user" if config.owner_type == "user" else "organization"
    data = await gql.query(document % {"root": root}, owner=config.owner, **variables)
    return data.get(root) or {}


async def resolve_number(gql: GraphQL, config: ProjectsConfig) -> int | None:
    """Return the board's number, or ``None`` when a ``title``-addressed board doesn't exist."""
    if config.number is not None:
        return config.number

    matches: list[int] = []
    cursor: str | None = None
    while True:
        owner = await _query_owner(gql, config, _LIST_PROJECTS_QUERY, cursor=cursor)
        connection = owner.get("projectsV2")
        if connection is None:
            msg = f"can't list Projects v2 boards for {config.owner!r} — {_ACCESS_HINT}"
            raise ProjectNotFoundError(msg)
        matches.extend(
            node["number"]
            for node in connection["nodes"]
            if node and not node["closed"] and node["title"] == config.title
        )
        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            break
        cursor = page["endCursor"]

    if len(matches) > 1:
        listed = ", ".join(f"#{number}" for number in sorted(matches))
        msg = (
            f"{config.owner} has {len(matches)} Projects v2 boards titled {config.title!r} "
            f"({listed}) — address the intended one by 'number' instead of 'title'"
        )
        raise AmbiguousProjectError(msg)
    return matches[0] if matches else None


async def require_number(gql: GraphQL, config: ProjectsConfig) -> int:
    """The board's number, for callers that can only read an existing board."""
    number = await resolve_number(gql, config)
    if number is None:
        msg = (
            f"Projects v2 board {config.label} not found — create it with 'projects apply', "
            "or address an existing board by 'number'"
        )
        raise ProjectNotFoundError(msg)
    return number


async def query_project(
    gql: GraphQL, config: ProjectsConfig, query: str, number: int, /, **variables: object
) -> dict[str, Any]:
    """Run a projectV2 query against an already-resolved board number and return its node."""
    owner = await _query_owner(gql, config, query, number=number, **variables)
    project = owner.get("projectV2")
    if project is None:
        msg = (
            f"Projects v2 board {config.owner}/#{number} not found — check the number, and "
            f"{_ACCESS_HINT}"
        )
        raise ProjectNotFoundError(msg)
    return project


class ProjectsManager:
    """Reconcile a Projects v2 board's custom fields and single-select options."""

    domain = "projects"

    def __init__(self, gql: GraphQL) -> None:
        """Build the manager on an async GraphQL client scoped to the target board's owner."""
        self._gql = gql
        self.number: int | None = None

    async def plan(self, desired: ProjectsConfig) -> list[Change]:
        """Return the changes needed to bring the board into desired state."""
        self.number = await resolve_number(self._gql, desired)
        if self.number is None:
            return [self._create_board(desired)]
        project = await self._fetch(desired, self.number)
        return self._field_changes(project, desired)

    def _field_changes(self, project: dict[str, Any], desired: ProjectsConfig) -> list[Change]:
        changes: list[Change] = []
        for field in desired.fields:
            current = project["fields"].get(field.name)
            if current is None:
                changes.append(self._create(project["id"], field))
            elif current["data_type"] != _FIELD_TYPE[field.data_type]:
                changes.append(
                    Change.diagnostic(
                        self.domain,
                        f"field:{field.name}",
                        f"exists as {current['data_type']} but config declares "
                        f"{_FIELD_TYPE[field.data_type]}; GitHub has no field-type mutation, "
                        "so rename or recreate the field by hand",
                    )
                )
            elif field.data_type == "single_select":
                change = self._reconcile_options(current, field)
                if change is not None:
                    changes.append(change)
        return changes

    def _create_board(self, desired: ProjectsConfig) -> Change:
        async def apply() -> None:
            number = await resolve_number(self._gql, desired)
            if number is None:
                number = await self._create_and_number(desired)
            project = await self._fetch(desired, number)
            changes = self._field_changes(project, desired)
            blocked = [change for change in changes if change.unresolved]
            if blocked:
                detail = "; ".join(f"{change.target} {change.error}" for change in blocked)
                msg = f"board #{number} exists, but its schema can't be reconciled — {detail}"
                raise ConfigError(msg)

            async def _apply_field(change: Change) -> None:
                try:
                    await change.apply()
                except GitHubError as exc:
                    msg = (
                        f"board #{number} exists, but applying {change.target} failed: "
                        f"{api_message(exc)} (re-run to finish reconciling it)"
                    )
                    raise ProjectSchemaError(msg) from exc

            await asyncio.gather(*(_apply_field(change) for change in changes))

        return Change(
            domain=self.domain,
            action=Action.CREATE,
            target=f"board:{desired.title}",
            before=None,
            after={
                "owner": desired.owner,
                "title": desired.title,
                "fields": {field.name: _field_summary(field) for field in desired.fields},
            },
            apply=apply,
        )

    async def _create_and_number(self, desired: ProjectsConfig) -> int:
        """Create the declared board and return the number GitHub assigned it."""
        owner = await _query_owner(self._gql, desired, _OWNER_ID_QUERY)
        if not owner.get("id"):
            msg = f"can't resolve {desired.owner_type} {desired.owner!r} — {_ACCESS_HINT}"
            raise ProjectNotFoundError(msg)
        data = await self._gql.query(
            _CREATE_PROJECT, input={"ownerId": owner["id"], "title": desired.title}
        )
        created = data["createProjectV2"]["projectV2"]
        if created["title"] != desired.title:
            msg = (
                f"created board #{created['number']} but GitHub stored its title as "
                f"{created['title']!r}, not the declared {desired.title!r} — a later run "
                "could not find it by title; rename it in GitHub or address it by 'number'"
            )
            raise ProjectSchemaError(msg)
        return int(created["number"])

    async def _fetch(self, desired: ProjectsConfig, number: int) -> dict[str, Any]:
        project = await query_project(self._gql, desired, _PROJECT_QUERY, number)
        fields: dict[str, dict[str, Any]] = {}
        for node in project["fields"]["nodes"]:
            if not node:
                continue
            fields[node["name"]] = {
                "id": node["id"],
                "data_type": node["dataType"],
                "options": node.get("options"),
            }
        return {"id": project["id"], "fields": fields}

    def _create(self, project_id: str, field: ProjectField) -> Change:
        field_input: dict[str, Any] = {
            "projectId": project_id,
            "dataType": _FIELD_TYPE[field.data_type],
            "name": field.name,
        }
        if field.data_type == "single_select":
            assert field.options is not None  # noqa: S101 — guaranteed by ProjectField validator
            field_input["singleSelectOptions"] = [
                {"name": o.name, "color": o.color, "description": o.description}
                for o in field.options
            ]

        async def apply() -> None:
            await self._gql.query(_CREATE_FIELD, input=field_input)

        return Change(
            domain=self.domain,
            action=Action.CREATE,
            target=f"field:{field.name}",
            before=None,
            after=_field_summary(field),
            apply=apply,
        )

    def _reconcile_options(self, current: dict[str, Any], field: ProjectField) -> Change | None:
        assert field.options is not None  # noqa: S101 — guaranteed by ProjectField validator
        current_options = current["options"] or []
        by_name = {option["name"]: option for option in current_options}

        payload: list[dict[str, Any]] = []
        for option in field.options:
            entry = {"name": option.name, "color": option.color, "description": option.description}
            existing = by_name.get(option.name)
            if existing is not None:
                entry["id"] = existing["id"]
            payload.append(entry)

        desired_view = [
            {"name": e["name"], "color": e["color"], "description": e["description"]}
            for e in payload
        ]
        current_view = [
            {"name": o["name"], "color": o["color"], "description": o.get("description") or ""}
            for o in current_options
        ]
        if desired_view == current_view:
            return None

        desired_names = {option.name for option in field.options}
        removed = [
            option["name"] for option in current_options if option["name"] not in desired_names
        ]
        field_id = current["id"]

        async def apply() -> None:
            await self._gql.query(
                _UPDATE_FIELD, input={"fieldId": field_id, "singleSelectOptions": payload}
            )

        target = f"field:{field.name}:options"
        if removed:
            target += f" (removes {', '.join(removed)})"
        return Change(
            domain=self.domain,
            action=Action.UPDATE,
            target=target,
            before=[option["name"] for option in current_options],
            after=[option.name for option in field.options],
            apply=apply,
        )


class ProjectError(Exception):
    """Base for the ways a configured Projects v2 board fails to resolve to exactly one board."""


class ProjectNotFoundError(ProjectError):
    """Raised when the configured Projects v2 board can't be read."""


class AmbiguousProjectError(ProjectError):
    """Raised when a ``title``-addressed config matches more than one board."""


class ProjectSchemaError(ProjectError):
    """Raised when a created board can't be addressed by the title that was declared for it."""
