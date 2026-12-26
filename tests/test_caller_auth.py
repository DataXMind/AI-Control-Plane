"""Unit tests for api/caller_auth.py (SACP step 0). No FastAPI needed."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from ai_control_plane.api.caller_auth import (
    CallerAuthError,
    authenticate,
    bind_subject,
    load_service_keys,
    sanitize_args,
    server_attributes,
)

SECRET = "gw-secret-v2"


@pytest.fixture()
def keys(tmp_path: Path):
    f = tmp_path / "service_keys.yml"
    f.write_text(
        "keys:\n"
        "  - key_id: gw-prod\n"
        "    key_version: 2\n"
        f"    secret_sha256: {hashlib.sha256(SECRET.encode()).hexdigest()}\n"
        "    principal: rust-prod\n"
        "    delegations:\n"
        "      - {subject_pattern: 'key-*', role: tenant, projects: [rust-gateway]}\n"
        "  - key_id: gw-old\n"
        "    key_version: 1\n"
        f"    secret_sha256: {hashlib.sha256(b'old').hexdigest()}\n"
        "    principal: rust-prod\n"
        "    status: revoked\n"
        "  - key_id: gw-exp\n"
        "    key_version: 3\n"
        f"    secret_sha256: {hashlib.sha256(b'exp').hexdigest()}\n"
        "    principal: rust-prod\n"
        "    not_after: 1000\n",
        encoding="utf-8",
    )
    return load_service_keys(f)


def _auth(keys, token, version="2", now=2000.0):
    return authenticate(f"Bearer {token}" if token is not None else None, version, keys, now=now)


def test_valid_key_resolves_principal(keys):
    p = _auth(keys, f"acpk.gw-prod.{SECRET}")
    assert (p.agent_id, p.key_version) == ("rust-prod", 2)


@pytest.mark.parametrize(
    ("token", "version", "reason"),
    [
        (None, "2", "caller_auth_missing"),
        ("garbage", "2", "caller_auth_malformed"),
        ("acpk.gw-prod", "2", "caller_auth_malformed"),
        (f"acpk.gw-prod.{SECRET}", None, "caller_key_version_missing"),
        (f"acpk.gw-prod.{SECRET}", "x", "caller_key_version_missing"),
        ("acpk.gw-prod.wrong", "2", "caller_auth_invalid"),
        (f"acpk.nope.{SECRET}", "2", "caller_auth_invalid"),
        (f"acpk.gw-prod.{SECRET}", "1", "caller_key_version_mismatch"),
        ("acpk.gw-old.old", "1", "caller_key_revoked"),
        ("acpk.gw-exp.exp", "3", "caller_key_expired"),
    ],
)
def test_auth_failures_fail_closed(keys, token, version, reason):
    with pytest.raises(CallerAuthError) as exc:
        _auth(keys, token, version)
    assert exc.value.reason == reason


def test_missing_or_empty_key_file_is_unconfigured(tmp_path: Path):
    with pytest.raises(CallerAuthError, match="caller_auth_unconfigured"):
        load_service_keys(tmp_path / "absent.yml")
    (tmp_path / "empty.yml").write_text("keys: []\n")
    with pytest.raises(CallerAuthError, match="caller_auth_unconfigured"):
        load_service_keys(tmp_path / "empty.yml")


def test_duplicate_key_id_rejected(tmp_path: Path):
    h = hashlib.sha256(b"x").hexdigest()
    f = tmp_path / "k.yml"
    f.write_text(
        "keys:\n"
        f"  - {{key_id: a, key_version: 1, secret_sha256: {h}, principal: p}}\n"
        f"  - {{key_id: a, key_version: 2, secret_sha256: {h}, principal: q}}\n"
    )
    with pytest.raises(CallerAuthError):
        load_service_keys(f)


def test_bind_subject_self_and_delegation(keys):
    p = _auth(keys, f"acpk.gw-prod.{SECRET}")
    s = bind_subject(p, "rust-prod", None, "rust-gateway")
    assert not s.delegated and s.role is None
    d = bind_subject(p, "key-42", None, "rust-gateway")
    assert d.delegated and d.role == "tenant"
    for agent, role, project, reason in [
        ("infra-bot", None, "rust-gateway", "subject_not_bound_to_caller"),
        ("key-42", "backend", "rust-gateway", "delegated_role_not_granted"),
        ("key-42", None, "other-project", "subject_not_bound_to_caller"),
    ]:
        with pytest.raises(CallerAuthError) as exc:
            bind_subject(p, agent, role, project)
        assert exc.value.reason == reason


@pytest.mark.parametrize(
    "key", ["role", "ROLE", "environment", "approval_status", "jwt_claims", "agent_id"]
)
def test_reserved_args_rejected(key):
    with pytest.raises(CallerAuthError, match="reserved_attribute_in_args"):
        sanitize_args({key: "x", "path": "a"})


def test_server_attributes_default_prod(monkeypatch):
    monkeypatch.delenv("ACP_ENVIRONMENT", raising=False)
    assert server_attributes() == {"environment": "prod"}
    monkeypatch.setenv("ACP_ENVIRONMENT", "  ")
    assert server_attributes()["environment"] == "prod"
