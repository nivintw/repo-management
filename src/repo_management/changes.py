# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""The :class:`Change` type — one planned modification to a repository or Projects board.

Managers return ``Change`` objects from their async ``plan`` method. Each change carries a
human-readable before/after for display plus an async ``apply`` callable that performs the
write. ``plan`` and ``apply`` therefore share a single code path: the CLI prints changes
during ``plan`` and awaits ``change.apply()`` during ``apply``.

A change may also carry a ``preflight`` — a side-effect-free callable that resolves the
write's payload (e.g. a secret value from the environment) so ``apply`` can validate every
write *before* performing the first one; a plan whose payload won't resolve isn't written at
all. A write the API rejects costs only that change.

``wave`` orders dependent writes within a single plan without serializing independent ones:
changes in the same wave run concurrently, and ascending waves run in order (e.g. ``wave=0``
deletes finish before ``wave=1`` replacement creates or branch-policy patterns, and
``wave=10`` archives a repository only after every other write has succeeded).

And a *diagnostic* :class:`Change` (built via :meth:`Change.diagnostic`) stands in for
something the plan can't act on — a desired value that wouldn't resolve or can't take effect,
a domain whose read failed, a repository that couldn't be fetched. It is reported and blocks
its plan, never applied.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

REDACTED = "***"

# Wave constants for ordering dependent writes within a single repository plan.
WAVE_UNARCHIVE = -1
WAVE_DEFAULT = 0
WAVE_FOLLOW_UP = 1
WAVE_ARCHIVE = 10


class Action(StrEnum):
    """The kind of modification a change represents."""

    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


@dataclass
class Change:
    """A single planned modification produced by a manager.

    Attributes:
        domain: The manager that produced the change, e.g. ``"settings"``.
        action: Whether this creates, updates, or deletes.
        target: A short identifier for the thing changing, e.g. ``"label:bug"``.
        before: The current value (``None`` for a creation).
        after: The desired value (``None`` for a deletion).
        apply: Async callable performing the write against the GitHub API.
        secret: When true, ``before``/``after`` are redacted in :meth:`describe`.
        preflight: Optional side-effect-free callable that resolves this write's payload (e.g.
            reads a secret's value from the environment). ``apply`` runs every change's
            ``preflight`` closures before that plan's first write, so a missing value costs the
            whole plan rather than half of it. Other plans still apply.
            ``None`` when there's no payload to resolve (deletes, already-resolved variables).
        error: When set, this is a *diagnostic*, not a change to apply — a desired value that
            can't be applied (see :attr:`unresolved` and :meth:`diagnostic`). Build one only
            via :meth:`diagnostic`, which keeps the payload inert and the ``apply`` fail-loud.
        wave: Execution wave within a plan. Same-wave changes run concurrently; higher waves
            run after lower waves complete.
    """

    domain: str
    action: Action
    target: str
    before: object | None
    after: object | None
    apply: Callable[[], Awaitable[None]]
    secret: bool = False
    preflight: Callable[[], None] | None = None
    error: str | None = None
    wave: int = WAVE_DEFAULT

    def __post_init__(self) -> None:
        """Reject an illegal half-diagnostic: an ``error`` set alongside a write payload."""
        if self.error is not None and (
            self.before is not None or self.after is not None or self.preflight is not None
        ):
            msg = "a diagnostic Change carries no payload — build it via Change.diagnostic()"
            raise ValueError(msg)

    @classmethod
    def diagnostic(cls, domain: str, target: str, error: str) -> Change:
        """Build a diagnostic: something the plan can't act on, not a change to apply.

        Carries desired values that wouldn't resolve or can't take effect, and reads that
        failed (one domain's, or the whole repository's). Either way the plan can't be trusted,
        so it must not be written to.

        Renders as a ``!`` line (:meth:`describe`), partitions into ``Plan.problems``, and
        costs its plan the apply — ``plan`` exits non-zero and ``apply`` skips that plan. Its
        ``apply`` raises, so if it is ever invoked it fails loud rather than writing.
        """

        async def _apply() -> None:
            msg = f"refusing to apply a diagnostic: {error}"
            raise RuntimeError(msg)

        return cls(domain, Action.UPDATE, target, None, None, _apply, error=error)

    @property
    def unresolved(self) -> bool:
        """Whether this is a diagnostic rather than a change to apply."""
        return self.error is not None

    def describe(self) -> str:
        """Return a one-line, human-readable summary of the change (or diagnostic)."""
        if self.unresolved:
            return f"! [{self.domain}] {self.target}: {self.error}"
        before = self._render(self.before)
        after = self._render(self.after)
        if self.action is Action.CREATE:
            return f"+ [{self.domain}] {self.target} = {after}"
        if self.action is Action.DELETE:
            return f"- [{self.domain}] {self.target} (was {before})"
        return f"~ [{self.domain}] {self.target}: {before} -> {after}"

    def _render(self, value: object | None) -> str:
        if self.secret:
            return REDACTED
        return repr(value)
