"""HTTP contract for /policy/evaluate caller authentication (SACP step 0)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ai_control_plane.api.server import create_app
from tests.acp_auth import acp_headers


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


def _body(agent_id: str = "agent2", **extra) -> dict:
    return {
        "agent_id": agent_id,
        "project_id": "rust-gateway",
        "tool_name": "git.read",
        "args": {},
        **extra,
    }


def test_no_credentials_is_401_and_denied(client: TestClient) -> None:
    r = client.post("/policy/evaluate", json=_body())
    assert r.status_code == 401
    assert r.json()["allowed"] is False
    assert r.json()["reason"] == "caller_auth_missing"


def test_wrong_secret_is_401(client: TestClient) -> None:
    h = acp_headers("agent2")
    h["Authorization"] = h["Authorization"].rsplit(".", 1)[0] + ".guessed"
    r = client.post("/policy/evaluate", json=_body(), headers=h)
    assert (r.status_code, r.json()["reason"]) == (401, "caller_auth_invalid")


def test_stale_key_version_is_401(client: TestClient) -> None:
    h = {**acp_headers("agent2"), "X-ACP-Key-Version": "0"}
    r = client.post("/policy/evaluate", json=_body(), headers=h)
    assert (r.status_code, r.json()["reason"]) == (401, "caller_key_version_mismatch")


def test_valid_key_cannot_act_as_another_agent(client: TestClient) -> None:
    r = client.post("/policy/evaluate", json=_body("agent1"), headers=acp_headers("agent2"))
    assert (r.status_code, r.json()["reason"]) == (403, "subject_not_bound_to_caller")


@pytest.mark.parametrize("key", ["role", "environment", "approval_status", "jwt_claims"])
def test_reserved_args_rejected(client: TestClient, key: str) -> None:
    r = client.post("/policy/evaluate", json=_body(args={key: "x"}), headers=acp_headers("agent2"))
    assert r.status_code == 403
    assert r.json()["reason"].startswith("reserved_attribute_in_args")


def test_self_bound_call_allowed(client: TestClient) -> None:
    r = client.post("/policy/evaluate", json=_body(), headers=acp_headers("agent2"))
    assert r.status_code == 200
    assert r.json()["allowed"] is True


def test_delegated_subject_gets_grant_role_not_body_role(client: TestClient) -> None:
    ok = client.post("/policy/evaluate", json=_body("key-123"), headers=acp_headers("rust-prod"))
    assert ok.status_code == 200  # evaluated as role 'tenant'
    bad = client.post(
        "/policy/evaluate", json=_body("key-123", role="backend"), headers=acp_headers("rust-prod")
    )
    assert (bad.status_code, bad.json()["reason"]) == (403, "delegated_role_not_granted")


def test_missing_key_file_denies_everything(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ACP_SERVICE_KEYS_FILE", str(tmp_path / "absent.yml"))
    r = TestClient(create_app()).post(
        "/policy/evaluate", json=_body(), headers=acp_headers("agent2")
    )
    assert (r.status_code, r.json()["reason"]) == (401, "caller_auth_unconfigured")
