"""Default deny + server-owned production approval (SACP step 0, ADR-SACP-017).

An action is allowed only when the role's RBAC allow-list names it; ABAC and
guardrails can only narrow that. High-risk mutations in production always
carry requires_approval, whatever policies.yml says.
"""

from __future__ import annotations

from typing import Any

import pytest

from ai_control_plane.config.loader import load_guardrails, load_policies
from ai_control_plane.core.models import AgentIdentity, PolicyRule
from ai_control_plane.core.policies import (
    DEFAULT_PROD_APPROVAL_POLICY_ID,
    PolicyEngine,
    is_high_risk_prod_action,
)

from .conftest import evaluate_tool
from .test_shipped_config_parity import SHIPPED_CONFIG_DIR

SHIPPED = SHIPPED_CONFIG_DIR / "policies.yml"


def _rbac(role: str, allowed: list[str]) -> PolicyRule:
    return PolicyRule(
        name=f"rbac-{role}",
        description=f"rbac {role}",
        effect="allow",
        conditions={
            "rule_type": "rbac",
            "role": role,
            "allowed_actions": allowed,
            "denied_actions": [],
            "denied_patterns": [],
            "allowed_patterns": ["k8s_apply_*"] if "k8s_apply" in allowed else [],
        },
    )


@pytest.fixture
def shipped_engine() -> PolicyEngine:
    return PolicyEngine(rules=load_policies(SHIPPED) + load_guardrails(SHIPPED))


@pytest.mark.parametrize(
    ("action", "context", "expected"),
    [
        ("k8s_apply", {"environment": "prod"}, True),
        ("k8s_apply_prod", {"environment": "dev"}, True),
        ("k8s_apply_dev", {"environment": "dev"}, False),
        ("helm_upgrade", {"environment": "prod"}, True),
        ("k8s_delete_namespace", {"environment": "prod"}, True),
        ("git_force_push", {"environment": "prod"}, True),
        ("git_push", {"environment": "prod"}, False),
        ("git_read", {"environment": "prod"}, False),
    ],
)
def test_high_risk_classification(action: str, context: dict[str, Any], expected: bool) -> None:
    assert is_high_risk_prod_action(action, {**context, "action": action}) is expected


def test_unknown_action_denied(infra_identity: AgentIdentity) -> None:
    engine = PolicyEngine(rules=[_rbac("infra", ["git_read"])])
    decision = evaluate_tool(engine, infra_identity, "totally_new_tool")
    assert decision.allowed is False
    assert decision.evaluation_path == "rbac"


def test_unknown_role_denied() -> None:
    engine = PolicyEngine(rules=[_rbac("infra", ["git_read"])])
    nobody = AgentIdentity(
        agent_id="x", project_id="rust-gateway", role="ghost", jwt_claims={}, did=None
    )
    assert evaluate_tool(engine, nobody, "git_read").allowed is False


def test_rbac_allow_is_explicit_path(infra_identity: AgentIdentity) -> None:
    engine = PolicyEngine(rules=[_rbac("infra", ["git_read"])])
    decision = evaluate_tool(engine, infra_identity, "git_read")
    assert decision.allowed is True
    assert decision.requires_approval is False
    assert decision.evaluation_path == "rbac_allow"


def test_prod_k8s_without_any_rule_requires_approval(infra_identity: AgentIdentity) -> None:
    """The shipped-config gap: RBAC allow + no ABAC/guardrail used to end in default_allow."""
    engine = PolicyEngine(rules=[_rbac("infra", ["k8s_apply", "helm_upgrade"])])
    for action in ("k8s_apply", "helm_upgrade"):
        decision = evaluate_tool(engine, infra_identity, action, {"environment": "prod"})
        assert decision.allowed is True
        assert decision.requires_approval is True, action
        assert decision.policy_id == DEFAULT_PROD_APPROVAL_POLICY_ID
        assert decision.evaluation_path == "approval"


def test_missing_environment_is_prod(infra_identity: AgentIdentity) -> None:
    engine = PolicyEngine(rules=[_rbac("infra", ["k8s_apply"])])
    assert evaluate_tool(engine, infra_identity, "k8s_apply").requires_approval is True


def test_dev_k8s_needs_no_approval(infra_identity: AgentIdentity) -> None:
    engine = PolicyEngine(rules=[_rbac("infra", ["k8s_apply"])])
    decision = evaluate_tool(engine, infra_identity, "k8s_apply_dev", {"environment": "dev"})
    assert decision.allowed is True
    assert decision.requires_approval is False


def test_abac_allow_cannot_drop_prod_approval(infra_identity: AgentIdentity) -> None:
    allow_no_approval = PolicyRule(
        name="lax-allow",
        description="allow without approval",
        effect="allow",
        conditions={"rule_type": "abac", "action": "k8s_apply_*", "environment": "prod"},
    )
    engine = PolicyEngine(rules=[_rbac("infra", ["k8s_apply"]), allow_no_approval])
    decision = evaluate_tool(engine, infra_identity, "k8s_apply", {"environment": "prod"})
    assert decision.allowed is True
    assert decision.policy_id == "lax-allow"
    assert decision.requires_approval is True


def test_abac_allow_cannot_skip_guardrail(infra_identity: AgentIdentity) -> None:
    allow = PolicyRule(
        name="allow-k8s",
        description="allow k8s",
        effect="allow",
        conditions={"rule_type": "abac", "action": "k8s_apply_*", "environment": "dev"},
    )
    plan = PolicyRule(
        name="require-plan",
        description="plan required",
        effect="deny",
        conditions={"rule_type": "guardrail", "check": "plan_required", "actions": ["k8s_apply_*"]},
    )
    engine = PolicyEngine(rules=[_rbac("infra", ["k8s_apply"]), allow, plan])
    decision = evaluate_tool(engine, infra_identity, "k8s_apply_dev", {"environment": "dev"})
    assert decision.allowed is False
    assert decision.policy_id == "require-plan"


def test_shipped_guardrail_covers_suffixed_k8s_actions(
    shipped_engine: PolicyEngine,
    infra_identity: AgentIdentity,
) -> None:
    """Require-plan names k8s.apply; it must also cover k8s_apply_prod."""
    decision = evaluate_tool(
        shipped_engine, infra_identity, "k8s_apply_prod", {"environment": "prod"}
    )
    assert decision.allowed is False
    assert decision.policy_id == "Require-plan"


def test_shipped_prod_k8s_with_plan_still_needs_approval(
    shipped_engine: PolicyEngine,
    infra_identity: AgentIdentity,
) -> None:
    for action in ("k8s_apply", "helm_upgrade", "k8s_apply_prod"):
        decision = evaluate_tool(
            shipped_engine, infra_identity, action, {"environment": "prod", "plan_submitted": True}
        )
        assert decision.allowed is True
        assert decision.requires_approval is True, action


def test_push_without_branch_denied(
    shipped_engine: PolicyEngine, infra_identity: AgentIdentity
) -> None:
    decision = evaluate_tool(shipped_engine, infra_identity, "git_push", {"environment": "prod"})
    assert decision.allowed is False
    assert decision.reason.startswith("branch_required")


def test_push_to_feature_branch_allowed(
    shipped_engine: PolicyEngine, infra_identity: AgentIdentity
) -> None:
    decision = evaluate_tool(
        shipped_engine, infra_identity, "git_push", {"environment": "prod", "branch": "feature/x"}
    )
    assert decision.allowed is True
    assert decision.requires_approval is False


def test_read_without_branch_still_allowed(
    shipped_engine: PolicyEngine, backend_identity: AgentIdentity
) -> None:
    decision = evaluate_tool(shipped_engine, backend_identity, "git_read")
    assert decision.allowed is True
    assert decision.evaluation_path == "rbac_allow"
