"""Shadow rollout of the default-deny tightening (ADR-SACP-017).

``ACP_POLICY_ENFORCEMENT=shadow`` lets a request through when only the new,
stricter rules would stop it, and audits what enforce would have done. It
never loosens caller authentication, reserved attributes, the kill switch or
any rule that already denied before the tightening.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ai_control_plane.api.server import create_app, policy_enforcement_from_env
from ai_control_plane.config.loader import load_guardrails, load_policies
from ai_control_plane.core.models import AgentIdentity, KillSwitch
from ai_control_plane.core.policies import (
    DEFAULT_PROD_APPROVAL_POLICY_ID,
    ENFORCEMENT_ENFORCE,
    ENFORCEMENT_SHADOW,
    PolicyEngine,
    parse_enforcement_mode,
)
from tests.acp_auth import acp_headers

from .conftest import evaluate_tool
from .test_shipped_config_parity import SHIPPED_CONFIG_DIR

SHIPPED = SHIPPED_CONFIG_DIR / "policies.yml"


def _engine(mode: str, kill_switch: KillSwitch | None = None) -> PolicyEngine:
    return PolicyEngine(
        rules=load_policies(SHIPPED) + load_guardrails(SHIPPED),
        kill_switch=kill_switch,
        enforcement=mode,
    )


# ── mode parsing: absent = enforce, unknown = enforce (fail-closed) ──────────


@pytest.mark.parametrize(
    ("raw", "mode", "valid"),
    [
        (None, ENFORCEMENT_ENFORCE, True),
        ("", ENFORCEMENT_ENFORCE, True),
        ("enforce", ENFORCEMENT_ENFORCE, True),
        (" SHADOW ", ENFORCEMENT_SHADOW, True),
        ("shdow", ENFORCEMENT_ENFORCE, False),
        ("off", ENFORCEMENT_ENFORCE, False),
    ],
)
def test_parse_enforcement_mode(raw: str | None, mode: str, valid: bool) -> None:
    assert parse_enforcement_mode(raw) == (mode, valid)


def test_env_default_is_enforce(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACP_POLICY_ENFORCEMENT", raising=False)
    assert policy_enforcement_from_env() == ENFORCEMENT_ENFORCE


def test_env_typo_resolves_to_enforce(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACP_POLICY_ENFORCEMENT", "shaddow")
    assert policy_enforcement_from_env() == ENFORCEMENT_ENFORCE


def test_engine_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError):
        PolicyEngine(rules=[], enforcement="permissive")


# ── enforce: the tightening applies, nothing is marked shadow ────────────────


def test_enforce_prod_k8s_requires_approval(infra_identity: AgentIdentity) -> None:
    decision = evaluate_tool(
        _engine(ENFORCEMENT_ENFORCE),
        infra_identity,
        "k8s_apply",
        {"environment": "prod", "plan_submitted": True},
    )
    assert decision.allowed is True
    assert decision.requires_approval is True
    assert decision.shadow is None


def test_enforce_push_without_branch_denied(infra_identity: AgentIdentity) -> None:
    decision = evaluate_tool(_engine(ENFORCEMENT_ENFORCE), infra_identity, "git_push")
    assert decision.allowed is False
    assert decision.shadow is None


# ── shadow: only the new rules are relaxed, and each relaxation is recorded ──


def test_shadow_prod_k8s_passes_but_records_approval(infra_identity: AgentIdentity) -> None:
    decision = evaluate_tool(
        _engine(ENFORCEMENT_SHADOW),
        infra_identity,
        "k8s_apply",
        {"environment": "prod", "plan_submitted": True},
    )
    assert decision.allowed is True
    assert decision.requires_approval is False
    assert decision.evaluation_path == "default_allow"
    assert decision.shadow is not None
    assert decision.shadow["requires_approval"] is True
    assert decision.shadow["policy_id"] == DEFAULT_PROD_APPROVAL_POLICY_ID


def test_shadow_push_without_branch_passes_but_records_deny(
    infra_identity: AgentIdentity,
) -> None:
    decision = evaluate_tool(_engine(ENFORCEMENT_SHADOW), infra_identity, "git_push")
    assert decision.allowed is True
    assert decision.shadow is not None
    assert decision.shadow["allowed"] is False
    assert decision.shadow["reason"].startswith("branch_required")


def test_shadow_same_outcome_has_no_shadow_record(backend_identity: AgentIdentity) -> None:
    decision = evaluate_tool(_engine(ENFORCEMENT_SHADOW), backend_identity, "git_read")
    assert decision.allowed is True
    assert decision.shadow is None


@pytest.mark.parametrize(
    ("identity_fixture", "tool", "args", "policy_id"),
    [
        ("backend_identity", "k8s_apply", {}, "rbac-backend"),
        ("backend_identity", "totally_unknown_tool", {}, "rbac-backend"),
        ("backend_identity", "git_read", {"data_category": "PII"}, "Restrict-PII"),
        ("infra_identity", "git_push", {"branch": "main"}, "No-direct-merge"),
        ("infra_identity", "k8s_apply", {"environment": "prod"}, "Require-plan"),
    ],
)
def test_shadow_keeps_pre_existing_denials(
    request: pytest.FixtureRequest,
    identity_fixture: str,
    tool: str,
    args: dict[str, object],
    policy_id: str,
) -> None:
    identity = request.getfixturevalue(identity_fixture)
    decision = evaluate_tool(_engine(ENFORCEMENT_SHADOW), identity, tool, args)
    assert decision.allowed is False
    assert decision.policy_id == policy_id


def test_shadow_keeps_kill_switch(backend_identity: AgentIdentity) -> None:
    engine = _engine(ENFORCEMENT_SHADOW, KillSwitch(active=True, reason="maintenance"))
    assert evaluate_tool(engine, backend_identity, "git_read").allowed is False


def test_shadow_keeps_project_binding(backend_identity: AgentIdentity) -> None:
    decision = _engine(ENFORCEMENT_SHADOW).evaluate(
        backend_identity, "git_read", {}, "another-project"
    )
    assert decision.allowed is False


# ── HTTP: caller auth stays enforced; shadow decisions are audited ───────────


@pytest.fixture
def shadow_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("ACP_POLICY_ENFORCEMENT", "shadow")
    return TestClient(create_app())


def _push(client: TestClient, headers: dict[str, str], **args: object):
    return client.post(
        "/policy/evaluate",
        headers=headers,
        json={
            "agent_id": "agent2",
            "project_id": "rust-gateway",
            "tool_name": "git.push",
            "role": "backend",
            "args": args,
        },
    )


def test_shadow_http_still_requires_caller_auth(shadow_client: TestClient) -> None:
    response = _push(shadow_client, {})
    assert response.status_code == 401
    assert response.json()["allowed"] is False


def test_shadow_http_still_rejects_reserved_attributes(shadow_client: TestClient) -> None:
    response = _push(shadow_client, acp_headers("agent2"), environment="dev")
    assert response.json()["allowed"] is False


def test_shadow_http_decision_is_audited(shadow_client: TestClient) -> None:
    response = _push(shadow_client, acp_headers("agent2"))
    assert response.status_code == 200
    assert response.json()["allowed"] is True

    events = shadow_client.get("/telemetry/events").json()
    payload = [e for e in events if e["event_type"] == "policy.evaluate"][-1]["payload"]
    assert payload["enforcement"] == ENFORCEMENT_SHADOW
    assert payload["policy_version"].startswith("sha256:")
    assert payload["shadow"]["would_allowed"] is False
    assert payload["shadow"]["would_reason"].startswith("branch_required")
    assert shadow_client.get("/apex/status").json()["telemetry_chain_valid"] is True


def test_enforce_http_denies_same_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ACP_POLICY_ENFORCEMENT", raising=False)
    client = TestClient(create_app())
    response = _push(client, acp_headers("agent2"))
    assert response.json()["allowed"] is False
    events = client.get("/telemetry/events").json()
    payload = [e for e in events if e["event_type"] == "policy.evaluate"][-1]["payload"]
    assert payload["enforcement"] == ENFORCEMENT_ENFORCE
    assert "shadow" not in payload
