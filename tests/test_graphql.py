# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the thin async GraphQL client."""

from __future__ import annotations

import pytest
from conftest import FakeGitHub

from repo_management.client import GitHubError
from repo_management.graphql import GraphQLClient


async def test_query_returns_data_payload(fake_gh: FakeGitHub) -> None:
    """The client unwraps the response's `data` object and passes variables through."""
    fake_gh.on("POST", "/graphql", {"data": {"viewer": {"login": "x"}}})

    gql = GraphQLClient(fake_gh.client)
    result = await gql.query("query($n:Int!){ viewer{ login } }", n=1)

    assert result == {"viewer": {"login": "x"}}
    call = fake_gh.calls_to("POST", "/graphql")[0]
    assert call.json_body == {
        "query": "query($n:Int!){ viewer{ login } }",
        "variables": {"n": 1},
    }


async def test_query_raises_on_graphql_errors(fake_gh: FakeGitHub) -> None:
    """GraphQL errors inside an HTTP 200 payload raise GitHubError."""
    fake_gh.on("POST", "/graphql", {"errors": [{"message": "boom"}]})

    gql = GraphQLClient(fake_gh.client)
    with pytest.raises(GitHubError, match="boom"):
        await gql.query("query { viewer { login } }")
