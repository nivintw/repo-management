# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the secrets manager."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from conftest import make_secret

from repo_management.changes import Action
from repo_management.config import ConfigError, Secret, SharedConfig
from repo_management.managers.secrets import SecretsManager

_OLD = datetime(2026, 1, 1, tzinfo=UTC)
_NEW = datetime(2026, 6, 1, tzinfo=UTC)


def test_no_secrets_is_noop(repo: MagicMock) -> None:
    """A repo config without a secrets section yields no changes."""
    desired = SharedConfig()
    assert SecretsManager().plan(repo, desired) == []


def test_new_secret_produces_create(repo: MagicMock) -> None:
    """A secret not in get_secrets() yields one create change with redacted values."""
    repo.get_secrets.return_value = []
    desired = SharedConfig(secrets=[Secret(name="NEW_SECRET", value="literalvalue")])

    changes = SecretsManager().plan(repo, desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "secret:NEW_SECRET"
    assert (change.before, change.after) == (None, "(set)")
    assert change.secret is True
    change.apply()
    repo.create_secret.assert_called_once_with("NEW_SECRET", "literalvalue")
    assert "literalvalue" not in change.describe()


def test_new_secret_defers_resolution_to_apply(
    repo: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A to-be-created value_from_env secret plans without its value present; apply resolves it.

    A secret's value is write-only payload — never shown, never diffed — so a read-only plan must
    not demand it. The plan succeeds with the env var unset; the write resolves it.
    """
    monkeypatch.delenv("SECRET_SRC", raising=False)
    repo.get_secrets.return_value = []
    desired = SharedConfig(secrets=[Secret(name="TOK", value_from_env="SECRET_SRC")])

    changes = SecretsManager().plan(repo, desired)  # must not raise despite SECRET_SRC unset

    assert len(changes) == 1
    assert changes[0].action is Action.CREATE
    assert changes[0].after == "(set)"
    monkeypatch.setenv("SECRET_SRC", "resolved-at-write")
    changes[0].apply()
    repo.create_secret.assert_called_once_with("TOK", "resolved-at-write")


def test_new_secret_apply_errors_when_value_truly_absent(
    repo: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolution happens at the write, so a still-absent value fails there — not at plan."""
    monkeypatch.delenv("SECRET_SRC", raising=False)
    repo.get_secrets.return_value = []
    desired = SharedConfig(secrets=[Secret(name="TOK", value_from_env="SECRET_SRC")])

    change = SecretsManager().plan(repo, desired)[0]  # no crash at plan
    with pytest.raises(ConfigError):
        change.apply()


def test_new_secret_carries_a_preflight(repo: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """The create change carries a preflight that resolves the value without writing.

    apply runs every preflight before the first write, so a missing secret aborts with nothing
    written (the pre-write, all-or-nothing guarantee) even though the value resolves lazily.
    """
    monkeypatch.delenv("SECRET_SRC", raising=False)
    repo.get_secrets.return_value = []
    desired = SharedConfig(secrets=[Secret(name="TOK", value_from_env="SECRET_SRC")])

    change = SecretsManager().plan(repo, desired)[0]
    preflight = change.preflight
    assert preflight is not None
    with pytest.raises(ConfigError):  # value absent -> preflight fails before any write
        preflight()
    repo.create_secret.assert_not_called()
    monkeypatch.setenv("SECRET_SRC", "v")
    resolvable = SecretsManager().plan(repo, desired)[0].preflight
    assert resolvable is not None
    resolvable()  # resolvable -> no-op, still no write
    repo.create_secret.assert_not_called()


def test_existing_secret_is_skipped(repo: MagicMock) -> None:
    """A secret already present is left untouched by default — no churn, no resolve."""
    repo.get_secrets.return_value = [make_secret("EXISTING_SECRET")]
    # A value_from_env source whose env var is unset would raise if resolved — proving the
    # skipped secret is never resolved.
    desired = SharedConfig(secrets=[Secret(name="EXISTING_SECRET", value_from_env="UNSET_VAR")])

    assert SecretsManager().plan(repo, desired) == []


def test_force_repushes_existing_secret(repo: MagicMock) -> None:
    """force=True re-pushes an existing secret as an update (for rotation)."""
    repo.get_secrets.return_value = [make_secret("EXISTING_SECRET")]
    desired = SharedConfig(secrets=[Secret(name="EXISTING_SECRET", value="literalvalue")])

    changes = SecretsManager(force=True).plan(repo, desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.UPDATE
    assert (change.before, change.after) == ("(exists)", "(set)")
    assert change.secret is True
    change.apply()
    repo.create_secret.assert_called_once_with("EXISTING_SECRET", "literalvalue")
    assert "literalvalue" not in change.describe()


def test_source_newer_than_target_repushes(
    repo: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source secret updated more recently than the target is re-pushed (rotation propagates)."""
    monkeypatch.setenv("TOKEN_SRC", "rotated-value")
    repo.get_secrets.return_value = [make_secret("TOKEN", updated_at=_OLD)]
    desired = SharedConfig(secrets=[Secret(name="TOKEN", value_from_env="TOKEN_SRC")])

    changes = SecretsManager(source_secrets={"TOKEN_SRC": _NEW}).plan(repo, desired)

    assert [c.action for c in changes] == [Action.UPDATE]
    changes[0].apply()
    repo.create_secret.assert_called_once_with("TOKEN", "rotated-value")


def test_force_overrides_a_source_older_than_target(
    repo: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Force wins over the timestamp verdict: an older source is still re-pushed under force.

    plan_config always threads source_secrets (possibly {}), so force and the timestamp policy
    coexist on the real --force-secrets path — pin that force takes precedence.
    """
    monkeypatch.setenv("TOKEN_SRC", "v")
    repo.get_secrets.return_value = [make_secret("TOKEN", updated_at=_NEW)]  # target NEWER
    desired = SharedConfig(secrets=[Secret(name="TOKEN", value_from_env="TOKEN_SRC")])

    changes = SecretsManager(force=True, source_secrets={"TOKEN_SRC": _OLD}).plan(repo, desired)

    assert [c.action for c in changes] == [Action.UPDATE]


def test_mixed_batch_resolves_each_secret_independently(
    repo: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One plan call with re-push + skip + create secrets resolves each on its own merits."""
    monkeypatch.setenv("FRESH_SRC", "v")  # only the re-pushed and created secrets resolve
    monkeypatch.setenv("NEW_SRC", "v")
    repo.get_secrets.return_value = [
        make_secret("FRESH", updated_at=_OLD),  # source newer -> UPDATE
        make_secret("STALE", updated_at=_NEW),  # source older -> skip
    ]
    desired = SharedConfig(
        secrets=[
            Secret(name="FRESH", value_from_env="FRESH_SRC"),
            Secret(name="STALE", value_from_env="STALE_SRC"),
            Secret(name="NEW", value_from_env="NEW_SRC"),  # absent target -> CREATE
        ]
    )

    changes = SecretsManager(
        source_secrets={"FRESH_SRC": _NEW, "STALE_SRC": _OLD, "NEW_SRC": _NEW}
    ).plan(repo, desired)

    assert {c.target: c.action for c in changes} == {
        "secret:FRESH": Action.UPDATE,
        "secret:NEW": Action.CREATE,
    }


def test_source_not_newer_than_target_is_skipped(repo: MagicMock) -> None:
    """A target at least as new as its source is left untouched — our workflow already set it."""
    repo.get_secrets.return_value = [make_secret("TOKEN", updated_at=_NEW)]
    desired = SharedConfig(secrets=[Secret(name="TOKEN", value_from_env="TOKEN_SRC")])

    # Older source, and the equal-timestamp boundary, both skip (comparison is strictly newer).
    assert SecretsManager(source_secrets={"TOKEN_SRC": _OLD}).plan(repo, desired) == []
    assert SecretsManager(source_secrets={"TOKEN_SRC": _NEW}).plan(repo, desired) == []


def test_source_without_timestamp_is_skipped(repo: MagicMock) -> None:
    """A secret whose source carries no timestamp keeps the write-only skip-if-exists default."""
    repo.get_secrets.return_value = [make_secret("TOKEN", updated_at=_OLD)]
    # value_from_env not present in the source map, and an inline-value secret with no source.
    from_env = SharedConfig(secrets=[Secret(name="TOKEN", value_from_env="MISSING_SRC")])
    inline = SharedConfig(secrets=[Secret(name="TOKEN", value="literal")])

    assert SecretsManager(source_secrets={"OTHER": _NEW}).plan(repo, from_env) == []
    assert SecretsManager(source_secrets={"TOKEN": _NEW}).plan(repo, inline) == []


def test_target_without_timestamp_is_skipped(repo: MagicMock) -> None:
    """A target secret with no updated_at can't be dated, so it's left untouched, not re-pushed."""
    repo.get_secrets.return_value = [make_secret("TOKEN", updated_at=None)]
    desired = SharedConfig(secrets=[Secret(name="TOKEN", value_from_env="TOKEN_SRC")])

    assert SecretsManager(source_secrets={"TOKEN_SRC": _NEW}).plan(repo, desired) == []


def test_container_secret_without_updated_at_attr_degrades(repo: MagicMock) -> None:
    """A container whose secrets lack updated_at entirely reads as undatable, not AttributeError.

    The SecretsContainer protocol only promises a name; plan_secrets reads updated_at via getattr
    so a container that doesn't expose it (or a future/mock one) degrades to skip-if-exists.
    """
    repo.get_secrets.return_value = [SimpleNamespace(name="TOKEN")]  # no updated_at attribute
    desired = SharedConfig(secrets=[Secret(name="TOKEN", value_from_env="TOKEN_SRC")])

    assert SecretsManager(source_secrets={"TOKEN_SRC": _NEW}).plan(repo, desired) == []


def test_absent_secret_creates_regardless_of_source(
    repo: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An absent target is still created even when a (newer) source timestamp exists."""
    monkeypatch.setenv("TOKEN_SRC", "value")
    repo.get_secrets.return_value = []
    desired = SharedConfig(secrets=[Secret(name="TOKEN", value_from_env="TOKEN_SRC")])

    changes = SecretsManager(source_secrets={"TOKEN_SRC": _NEW}).plan(repo, desired)

    assert [c.action for c in changes] == [Action.CREATE]


def test_unlisted_secret_is_untouched(repo: MagicMock) -> None:
    """Management is per item: a secret the config doesn't list is never deleted."""
    repo.get_secrets.return_value = [make_secret("OTHER_TOOLS_SECRET")]
    desired = SharedConfig(secrets=[Secret(name="WANTED", value="v")])

    changes = SecretsManager().plan(repo, desired)

    assert {change.target: change.action for change in changes} == {"secret:WANTED": Action.CREATE}


def test_empty_secrets_section_deletes_nothing(repo: MagicMock) -> None:
    """An empty list is not a "delete everything" instruction."""
    repo.get_secrets.return_value = [make_secret("KEEP")]

    assert SecretsManager().plan(repo, SharedConfig(secrets=[])) == []
    repo.get_secrets.assert_not_called()  # nothing to manage, so nothing to list


@pytest.mark.parametrize("force", [False, True], ids=["default", "force"])
def test_absent_secret_is_deleted_when_present(repo: MagicMock, *, force: bool) -> None:
    """``absent: true`` deletes an existing secret, ignoring its value fields and ``force``."""
    repo.get_secrets.return_value = [make_secret("RETIRED")]
    with pytest.warns(UserWarning, match="absent: true"):
        desired = SharedConfig(
            secrets=[Secret(name="RETIRED", value_from_env="UNSET_VAR", absent=True)]
        )

    changes = SecretsManager(force=force).plan(repo, desired)

    assert [(change.target, change.action) for change in changes] == [
        ("secret:RETIRED", Action.DELETE)
    ]
    assert (changes[0].before, changes[0].after) == ("(exists)", None)
    changes[0].apply()
    repo.delete_secret.assert_called_once_with("RETIRED")
    repo.create_secret.assert_not_called()


def test_absent_secret_missing_is_noop(repo: MagicMock) -> None:
    """``absent: true`` on a secret that doesn't exist plans nothing."""
    desired = SharedConfig(secrets=[Secret(name="RETIRED", absent=True)])

    assert SecretsManager(force=True).plan(repo, desired) == []


def test_absent_secret_matches_the_live_name_case_insensitively(repo: MagicMock) -> None:
    """GitHub stores ``GIST_PAT``; a config's ``gist_pat`` still deletes it."""
    repo.get_secrets.return_value = [make_secret("GIST_PAT")]
    desired = SharedConfig(secrets=[Secret(name="gist_pat", absent=True)])

    [change] = SecretsManager().plan(repo, desired)

    assert (change.action, change.target) == (Action.DELETE, "secret:GIST_PAT")
    change.apply()
    repo.delete_secret.assert_called_once_with("GIST_PAT")


def test_present_secret_in_lowercase_is_not_recreated(repo: MagicMock) -> None:
    """A lowercase name for an existing uppercase secret is the same secret, so no create."""
    repo.get_secrets.return_value = [make_secret("TOKEN")]

    assert (
        SecretsManager().plan(repo, SharedConfig(secrets=[Secret(name="token", value="v")])) == []
    )


def test_rotation_addresses_the_live_name(repo: MagicMock) -> None:
    """A forced re-push of config ``token`` targets and writes the live ``TOKEN``."""
    repo.get_secrets.return_value = [make_secret("TOKEN")]

    [change] = SecretsManager(force=True).plan(
        repo, SharedConfig(secrets=[Secret(name="token", value="v")])
    )

    assert (change.action, change.target) == (Action.UPDATE, "secret:TOKEN")
    change.apply()
    repo.create_secret.assert_called_once_with("TOKEN", "v")


def test_absent_secret_ignores_a_newer_source_timestamp(repo: MagicMock) -> None:
    """Source-timestamp re-push never applies to an ``absent`` entry; it is only deleted."""
    old = datetime(2026, 1, 1, tzinfo=UTC)
    repo.get_secrets.return_value = [make_secret("RETIRED", updated_at=old)]
    desired = SharedConfig(secrets=[Secret(name="RETIRED", absent=True)])
    newer = {"RETIRED": datetime(2026, 6, 1, tzinfo=UTC)}

    changes = SecretsManager(source_secrets=newer).plan(repo, desired)

    assert [(c.action, c.target) for c in changes] == [(Action.DELETE, "secret:RETIRED")]
