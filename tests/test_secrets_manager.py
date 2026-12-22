# SPDX-FileCopyrightText: © 2026 Tyler Nivin
# SPDX-License-Identifier: MIT

"""Tests for the secrets manager."""

from __future__ import annotations

import base64
from datetime import UTC, datetime

import pytest
from conftest import FakeGitHub, make_public_key, make_repo, make_secret_item
from nacl import public

from repo_management.changes import Action
from repo_management.config import ConfigError, Secret, SharedConfig
from repo_management.managers.secrets import SecretsManager

_OLD = datetime(2026, 1, 1, tzinfo=UTC)
_NEW = datetime(2026, 6, 1, tzinfo=UTC)
_BASE = "/repos/org/repo/actions/secrets"


async def test_no_secrets_is_noop(fake_gh: FakeGitHub) -> None:
    """A repo config without a secrets section yields no changes."""
    assert await SecretsManager().plan(fake_gh.client, make_repo(), SharedConfig()) == []
    assert fake_gh.calls == []


async def test_new_secret_produces_create_and_encrypts_with_nacl(fake_gh: FakeGitHub) -> None:
    """A missing secret yields a redacted CREATE whose apply encrypts using the public key."""
    priv, pub_payload = make_public_key("pk-1")
    fake_gh.on("GET", _BASE, {"secrets": []})
    fake_gh.on("GET", f"{_BASE}/public-key", pub_payload)
    fake_gh.on("PUT", f"{_BASE}/NEW_SECRET", None, status=201)
    desired = SharedConfig(secrets=[Secret(name="NEW_SECRET", value="literalvalue")])

    changes = await SecretsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    change = changes[0]
    assert change.action is Action.CREATE
    assert change.target == "secret:NEW_SECRET"
    assert (change.before, change.after) == (None, "(set)")
    assert change.secret is True
    assert "literalvalue" not in change.describe()

    await change.apply()
    sent = fake_gh.calls_to("PUT", f"{_BASE}/NEW_SECRET")[0].json_body
    assert sent["key_id"] == "pk-1"
    decrypted = public.SealedBox(priv).decrypt(base64.b64decode(sent["encrypted_value"]))
    assert decrypted == b"literalvalue"


async def test_new_secret_defers_resolution_to_apply(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """value_from_env plans without the env var set; apply resolves it at write time."""
    monkeypatch.delenv("SECRET_SRC", raising=False)
    priv, pub_payload = make_public_key()
    fake_gh.on("GET", _BASE, {"secrets": []})
    fake_gh.on("GET", f"{_BASE}/public-key", pub_payload)
    fake_gh.on("PUT", f"{_BASE}/TOK", None, status=201)
    desired = SharedConfig(secrets=[Secret(name="TOK", value_from_env="SECRET_SRC")])

    changes = await SecretsManager().plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    assert changes[0].action is Action.CREATE
    monkeypatch.setenv("SECRET_SRC", "resolved-at-write")
    await changes[0].apply()
    sent = fake_gh.calls_to("PUT", f"{_BASE}/TOK")[0].json_body
    assert (
        public.SealedBox(priv).decrypt(base64.b64decode(sent["encrypted_value"]))
        == b"resolved-at-write"
    )


async def test_new_secret_apply_errors_when_value_truly_absent(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Still-absent env var fails at write time."""
    monkeypatch.delenv("SECRET_SRC", raising=False)
    fake_gh.on("GET", _BASE, {"secrets": []})
    desired = SharedConfig(secrets=[Secret(name="TOK", value_from_env="SECRET_SRC")])

    change = (await SecretsManager().plan(fake_gh.client, make_repo(), desired))[0]
    with pytest.raises(ConfigError):
        await change.apply()


async def test_new_secret_carries_a_preflight(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preflight resolves the value without issuing any write."""
    monkeypatch.delenv("SECRET_SRC", raising=False)
    fake_gh.on("GET", _BASE, {"secrets": []})
    desired = SharedConfig(secrets=[Secret(name="TOK", value_from_env="SECRET_SRC")])

    change = (await SecretsManager().plan(fake_gh.client, make_repo(), desired))[0]
    assert change.preflight is not None
    with pytest.raises(ConfigError):
        change.preflight()
    assert fake_gh.calls_to("PUT", f"{_BASE}/TOK") == []

    monkeypatch.setenv("SECRET_SRC", "v")
    change.preflight()
    assert fake_gh.calls_to("PUT", f"{_BASE}/TOK") == []


async def test_existing_secret_is_skipped(fake_gh: FakeGitHub) -> None:
    """An existing secret is left untouched by default."""
    fake_gh.on("GET", _BASE, {"secrets": [make_secret_item("EXISTING_SECRET")]})
    desired = SharedConfig(secrets=[Secret(name="EXISTING_SECRET", value_from_env="UNSET_VAR")])
    assert await SecretsManager().plan(fake_gh.client, make_repo(), desired) == []


async def test_force_repushes_existing_secret(fake_gh: FakeGitHub) -> None:
    """force=True re-pushes an existing secret as UPDATE."""
    priv, pub_payload = make_public_key()
    fake_gh.on("GET", _BASE, {"secrets": [make_secret_item("EXISTING_SECRET")]})
    fake_gh.on("GET", f"{_BASE}/public-key", pub_payload)
    fake_gh.on("PUT", f"{_BASE}/EXISTING_SECRET", None, status=204)
    desired = SharedConfig(secrets=[Secret(name="EXISTING_SECRET", value="literalvalue")])

    changes = await SecretsManager(force=True).plan(fake_gh.client, make_repo(), desired)

    assert len(changes) == 1
    assert (changes[0].action, changes[0].before, changes[0].after) == (
        Action.UPDATE,
        "(exists)",
        "(set)",
    )
    await changes[0].apply()
    sent = fake_gh.calls_to("PUT", f"{_BASE}/EXISTING_SECRET")[0].json_body
    assert (
        public.SealedBox(priv).decrypt(base64.b64decode(sent["encrypted_value"])) == b"literalvalue"
    )


async def test_source_newer_than_target_repushes(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source secret newer than the target triggers an UPDATE."""
    monkeypatch.setenv("TOKEN_SRC", "rotated-value")
    _, pub_payload = make_public_key()
    fake_gh.on("GET", _BASE, {"secrets": [make_secret_item("TOKEN", _OLD)]})
    fake_gh.on("GET", f"{_BASE}/public-key", pub_payload)
    fake_gh.on("PUT", f"{_BASE}/TOKEN", None, status=204)
    desired = SharedConfig(secrets=[Secret(name="TOKEN", value_from_env="TOKEN_SRC")])

    changes = await SecretsManager(source_secrets={"TOKEN_SRC": _NEW}).plan(
        fake_gh.client, make_repo(), desired
    )
    assert [c.action for c in changes] == [Action.UPDATE]
    await changes[0].apply()
    assert len(fake_gh.calls_to("PUT", f"{_BASE}/TOKEN")) == 1


async def test_force_overrides_source_older_than_target(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """force=True takes precedence over an older source timestamp."""
    monkeypatch.setenv("TOKEN_SRC", "v")
    fake_gh.on("GET", _BASE, {"secrets": [make_secret_item("TOKEN", _NEW)]})
    desired = SharedConfig(secrets=[Secret(name="TOKEN", value_from_env="TOKEN_SRC")])

    changes = await SecretsManager(force=True, source_secrets={"TOKEN_SRC": _OLD}).plan(
        fake_gh.client, make_repo(), desired
    )
    assert [c.action for c in changes] == [Action.UPDATE]


async def test_mixed_batch_resolves_each_secret_independently(
    fake_gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mixed create/update/skip batch handles each secret independently."""
    monkeypatch.setenv("FRESH_SRC", "v")
    monkeypatch.setenv("NEW_SRC", "v")
    fake_gh.on(
        "GET",
        _BASE,
        {"secrets": [make_secret_item("FRESH", _OLD), make_secret_item("STALE", _NEW)]},
    )
    desired = SharedConfig(
        secrets=[
            Secret(name="FRESH", value_from_env="FRESH_SRC"),
            Secret(name="STALE", value_from_env="STALE_SRC"),
            Secret(name="NEW", value_from_env="NEW_SRC"),
        ]
    )

    changes = await SecretsManager(
        source_secrets={"FRESH_SRC": _NEW, "STALE_SRC": _OLD, "NEW_SRC": _NEW}
    ).plan(fake_gh.client, make_repo(), desired)

    assert {c.target: c.action for c in changes} == {
        "secret:FRESH": Action.UPDATE,
        "secret:NEW": Action.CREATE,
    }


async def test_source_not_newer_or_missing_timestamps_skip(fake_gh: FakeGitHub) -> None:
    """Equal/older sources, missing timestamps, and inline secrets skip existing secrets."""
    fake_gh.on(
        "GET",
        _BASE,
        {"secrets": [make_secret_item("TOKEN", _NEW), make_secret_item("UNDATED", None)]},
    )
    desired_env = SharedConfig(secrets=[Secret(name="TOKEN", value_from_env="TOKEN_SRC")])
    desired_inline = SharedConfig(secrets=[Secret(name="TOKEN", value="lit")])
    desired_undated = SharedConfig(secrets=[Secret(name="UNDATED", value_from_env="TOKEN_SRC")])

    assert (
        await SecretsManager(source_secrets={"TOKEN_SRC": _OLD}).plan(
            fake_gh.client, make_repo(), desired_env
        )
        == []
    )
    assert (
        await SecretsManager(source_secrets={"TOKEN_SRC": _NEW}).plan(
            fake_gh.client, make_repo(), desired_env
        )
        == []
    )
    assert (
        await SecretsManager(source_secrets={"TOKEN": _NEW}).plan(
            fake_gh.client, make_repo(), desired_inline
        )
        == []
    )
    assert (
        await SecretsManager(source_secrets={"TOKEN_SRC": _NEW}).plan(
            fake_gh.client, make_repo(), desired_undated
        )
        == []
    )


async def test_empty_secrets_section_skips_api(fake_gh: FakeGitHub) -> None:
    """Empty secrets list makes no API calls."""
    assert await SecretsManager().plan(fake_gh.client, make_repo(), SharedConfig(secrets=[])) == []
    assert fake_gh.calls == []


@pytest.mark.parametrize("force", [False, True], ids=["default", "force"])
async def test_absent_secret_is_deleted_when_present(fake_gh: FakeGitHub, *, force: bool) -> None:
    """absent: true deletes an existing secret regardless of force."""
    fake_gh.on("GET", _BASE, {"secrets": [make_secret_item("RETIRED")]})
    fake_gh.on("DELETE", f"{_BASE}/RETIRED", None, status=204)
    with pytest.warns(UserWarning, match="absent: true"):
        desired = SharedConfig(
            secrets=[Secret(name="RETIRED", value_from_env="UNSET_VAR", absent=True)]
        )

    changes = await SecretsManager(force=force).plan(fake_gh.client, make_repo(), desired)

    assert [(c.target, c.action) for c in changes] == [("secret:RETIRED", Action.DELETE)]
    await changes[0].apply()
    assert len(fake_gh.calls_to("DELETE", f"{_BASE}/RETIRED")) == 1


async def test_absent_and_case_insensitive_matching(fake_gh: FakeGitHub) -> None:
    """Lowercase config names match GitHub's uppercase stored names for skip, rotate, and delete."""
    _, pub_payload = make_public_key()
    fake_gh.on("GET", _BASE, {"secrets": [make_secret_item("GIST_PAT")]})
    fake_gh.on("GET", f"{_BASE}/public-key", pub_payload)
    fake_gh.on("PUT", f"{_BASE}/GIST_PAT", None, status=204)
    fake_gh.on("DELETE", f"{_BASE}/GIST_PAT", None, status=204)

    assert (
        await SecretsManager().plan(
            fake_gh.client, make_repo(), SharedConfig(secrets=[Secret(name="gist_pat", value="v")])
        )
        == []
    )

    [rot] = await SecretsManager(force=True).plan(
        fake_gh.client, make_repo(), SharedConfig(secrets=[Secret(name="gist_pat", value="v")])
    )
    assert (rot.action, rot.target) == (Action.UPDATE, "secret:GIST_PAT")
    await rot.apply()
    assert len(fake_gh.calls_to("PUT", f"{_BASE}/GIST_PAT")) == 1

    [delete] = await SecretsManager(source_secrets={"GIST_PAT": _NEW}).plan(
        fake_gh.client, make_repo(), SharedConfig(secrets=[Secret(name="gist_pat", absent=True)])
    )
    assert (delete.action, delete.target) == (Action.DELETE, "secret:GIST_PAT")
    await delete.apply()
    assert len(fake_gh.calls_to("DELETE", f"{_BASE}/GIST_PAT")) == 1
