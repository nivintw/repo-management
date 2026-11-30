# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Shared pydantic base model and per-item ``absent`` handling."""

from __future__ import annotations

import warnings

from pydantic import BaseModel, ConfigDict


class Strict(BaseModel):
    """Base model that rejects unknown keys, catching config typos early."""

    model_config = ConfigDict(extra="forbid")


def strip_absent_fields(model: type[Strict], data: object, key_fields: tuple[str, ...]) -> object:
    """Drop an ``absent: true`` entry's other fields from the raw input, warning if any were set.

    ``absent`` means "make sure this does not exist", so every other field is ignored. Dropping
    them before validation means no other validator (a label's color, a ruleset's rules) runs on
    them, and nothing downstream, such as ``env_sources()``, ever sees an absent secret's
    ``value_from_env``. Leaving them in the config is allowed — flipping an entry
    to absent shouldn't mean deleting its lines — but the warning keeps anyone from reading
    ``value_from_env: X`` next to ``absent: true`` and thinking X is still pushed.

    ``key_fields`` identify the item and are kept. Only the model's own fields are dropped, so a
    misspelt key still fails ``extra="forbid"``.
    Anything that isn't a raw mapping (an already-built model) passes through untouched.
    """
    if not isinstance(data, dict) or data.get("absent") is not True:
        return data
    ignored = sorted(
        k for k in data if k in model.model_fields and k not in {*key_fields, "absent"}
    )
    if ignored:
        warnings.warn(
            f"{model.__name__.lower()} {data.get(key_fields[0])!r} has 'absent: true', so "
            f"{ignored} "
            f"{'is' if len(ignored) == 1 else 'are'} ignored: it will only be deleted if it "
            "exists, never created or updated",
            stacklevel=2,
        )
    return {k: v for k, v in data.items() if k not in ignored}
