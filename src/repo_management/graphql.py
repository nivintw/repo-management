# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""A thin async GraphQL client sharing :class:`~repo_management.client.AsyncGitHubClient`.

GitHub **Projects v2** is GraphQL-only, so
:class:`~repo_management.managers.projects.ProjectsManager` and the roadmap automations
(``projects status`` / ``insights`` / ``reconcile``) drive it through GraphQL instead. This
wraps the authenticated :class:`AsyncGitHubClient`, reusing its HTTP/2 pool, rate-limit retry
policy, and concurrency semaphore.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from repo_management.client import AsyncGitHubClient


class GraphQL(Protocol):
    """The async GraphQL capability :class:`ProjectsManager` and the automations depend on.

    Depending on this structural type rather than the concrete :class:`GraphQLClient` keeps
    the board logic testable with a fake and documents that it needs only ``query``.
    """

    async def query(self, document: str, /, **variables: object) -> dict[str, Any]:
        """Execute a GraphQL document and return its ``data`` payload."""
        ...


class GraphQLClient:
    """Issue async GraphQL queries and mutations through :class:`AsyncGitHubClient`."""

    def __init__(self, client: AsyncGitHubClient) -> None:
        """Wrap an authenticated :class:`AsyncGitHubClient`."""
        self._client = client

    async def query(self, document: str, /, **variables: object) -> dict[str, Any]:
        """Execute a GraphQL query or mutation and return its ``data`` payload.

        Args:
            document: The GraphQL query or mutation document.
            **variables: Values for the document's declared variables.

        Returns:
            The ``data`` object of the response (the mapping under the top-level ``data`` key).

        Raises:
            repo_management.client.GitHubError: If the response carries HTTP or GraphQL errors.
        """
        return await self._client.graphql(document, variables)
