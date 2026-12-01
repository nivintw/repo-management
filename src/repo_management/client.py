# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""GitHub client construction and repository lookup."""

from __future__ import annotations

import os
import warnings
from typing import TYPE_CHECKING

from github import Auth, BadCredentialsException, Github, GithubException, GithubRetry
from urllib3.util import Retry

from repo_management.config import ConfigError

if TYPE_CHECKING:
    from datetime import datetime

    from github.Repository import Repository

TOKEN_ENV = "GITHUB_TOKEN"  # noqa: S105 — env var name, not a secret
SOURCE_REPO_ENV = "GITHUB_REPOSITORY"

# The one condition that ends the whole run rather than one repository: a token GitHub rejects.
# It won't fix itself, and every repository would fail the same way, so every layer that isolates
# or rewraps failures lets it through to surface once at the CLI boundary.
FLEET_FATAL = (BadCredentialsException,)

# Rate limits, GitHub server errors and network failures all clear up on their own, so a request
# that hits one is retried without limit rather than failed. A response carrying Retry-After waits
# that long, and a rate-limited 403 waits until GitHub's reset time; anything else — including a
# 429 without Retry-After — backs off exponentially, capped at two minutes between tries. A run
# that never recovers is bounded by the workflow job's timeout.
# PyGithub's own default gives up after ten tries, which surfaced a rate limit as a per-repo
# failure — and the next repository then hit the same limit. PATCH joins the retried methods
# because PyGithub's default leaves it out, which made a rate-limited PATCH fail immediately.
RETRY = GithubRetry(
    total=None,
    backoff_factor=1,
    status_forcelist=[429, *range(500, 600)],
    allowed_methods=Retry.DEFAULT_ALLOWED_METHODS | {"GET", "POST", "PATCH"},
)


def api_message(exc: GithubException) -> str:
    """Render a GitHub API rejection for an operator.

    PyGithub parses the API's response body into ``data``; ``str(exc)`` is the
    status-plus-repr form, which is noise in front of an operator. Every surface that reports an
    API failure renders it through here, so the same 403 reads the same way wherever it was
    caught — at the CLI boundary, or isolated to one repo mid-fleet.

    This returns the whole payload rather than digging out ``data["message"]``, which would read
    more cleanly but drop detail that matters: a 422's actual explanation lives in its ``errors``
    array, not its message (``{"message": "Validation Failed", "errors": [...]}``). Falls back to
    ``str(exc)`` when the response carried no body at all.
    """
    return str(exc.data or exc)


def get_client(token: str | None = None) -> Github:
    """Build an authenticated GitHub client.

    Args:
        token: A token to use directly. When omitted, the ``GITHUB_TOKEN``
            environment variable is read.

    Returns:
        An authenticated :class:`github.Github` client.

    Raises:
        ConfigError: If no token is available, or the token isn't header-safe.
    """
    source = "--token" if token else TOKEN_ENV
    # A token read from a file or a here-doc routinely carries a trailing newline. Surrounding
    # whitespace is unambiguously not part of the credential, so strip it rather than fail —
    # before the emptiness check, so a whitespace-only value reads as no token at all.
    token = (token or os.environ.get(TOKEN_ENV) or "").strip()
    if not token:
        msg = f"no GitHub token: pass one explicitly or set {TOKEN_ENV}"
        raise ConfigError(msg)
    # Anything left that can't go in an HTTP header must be rejected *here*, where the message
    # can name the source without quoting the value. Left to `requests`/`http.client`, it raises
    # an error that either embeds the whole `Authorization` value or repeats once per repository
    # as an unexpected failure. GitHub tokens are plain ASCII, so anything else (a pasted em dash,
    # a smart quote) is a copy-paste accident.
    if not token.isascii() or not token.isprintable() or any(char.isspace() for char in token):
        msg = (
            f"the GitHub token from {source} contains whitespace, non-ASCII or non-printable "
            "characters and can't be sent as an HTTP header; check how it was set"
        )
        raise ConfigError(msg)
    return Github(auth=Auth.Token(token), retry=RETRY)


def get_repo(client: Github, full_name: str) -> Repository:
    """Fetch a repository by ``owner/name``.

    Args:
        client: An authenticated GitHub client.
        full_name: The repository in ``owner/name`` form.

    Returns:
        The :class:`github.Repository.Repository`.

    Raises:
        ConfigError: If the repository cannot be fetched.
        BadCredentialsException: Unwrapped — see ``FLEET_FATAL``.
    """
    try:
        return client.get_repo(full_name)
    except FLEET_FATAL:
        raise
    except GithubException as exc:
        msg = f"cannot access repository {full_name!r}: {api_message(exc)}"
        raise ConfigError(msg) from exc


def source_secret_timestamps(client: Github) -> dict[str, datetime]:
    """Map each source Actions secret name to when it was last updated.

    The ``apply`` workflow runs inside a *source* repository whose own Actions secrets populate
    the ``value_from_env`` sources the CLI then propagates to the managed repos. GitHub never
    exposes a secret's value, but it does expose each secret's ``updated_at`` — read here from
    the source repo the very same way a target repo's secrets are read. This lets the secrets
    manager skip re-pushing a target secret whose value is already at least as new as the
    source, and overwrite only when the source secret changed more recently.

    The source repo is taken from ``GITHUB_REPOSITORY`` (always set under GitHub Actions).

    Two preconditions for a secret to be timestamp-propagated (both silently degrade to
    skip-if-exists, never a wrong overwrite — see the note on the bias below):

    - The env var must be named identically to the source secret it reads — ``FOO:
      ${{ secrets.FOO }}`` — because the map is keyed by source *secret* name while the manager
      looks it up by the config's ``value_from_env`` (env-var) name. A divergent mapping
      (``FOO: ${{ secrets.BAR }}``) simply won't match. This repo's ``test_workflow_secrets``
      enforces the identity for its own workflows.
    - The source secret must be a *repo-level* Actions secret; ``get_secrets()`` doesn't return
      org-level secrets inherited by the repo.

    Returns an empty map when ``GITHUB_REPOSITORY`` is unset (e.g. a local run) or the source
    secrets can't be read (the token lacks the permission). Callers then fall back to the
    write-only skip-if-exists policy rather than failing — so a read error biases toward leaving
    an existing secret in place, *not* propagating a rotation. That's non-blocking by design
    (one read error must not red the whole fleet reconcile), but it means ``--force-secrets``
    remains the only *guaranteed* way to push a rotation when this read is unavailable.
    """
    source = os.environ.get(SOURCE_REPO_ENV)
    if not source:
        return {}
    try:
        repo = client.get_repo(source)
        return {
            secret.name: secret.updated_at
            for secret in repo.get_secrets()
            if secret.updated_at is not None
        }
    except FLEET_FATAL:
        raise  # its own error, not a misleading "rerun with --force-secrets" hint
    except GithubException as exc:
        warnings.warn(
            f"cannot read source secret timestamps from {source!r} ({api_message(exc)}); "
            "existing secrets will NOT be re-pushed this run — rerun with --force-secrets to "
            "force a rotation to propagate",
            stacklevel=2,
        )
        return {}
