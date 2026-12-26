"""All control-plane data contracts — single source of truth for types."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal, Optional, Union
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

_FROZEN = ConfigDict(frozen=True)


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


class TaskState(StrEnum):
    """Lifecycle state for a task."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    DONE = "DONE"
    FAILED = "FAILED"


class ProjectConfig(BaseModel):
    """Registered project with repo, environments, and role bindings."""

    model_config = _FROZEN

    id: str
    repo: str
    default_branch: str
    environments: dict[str, dict[str, Any]]
    roles: dict[str, dict[str, Any]]
    docs: dict[str, Any]


class AgentConfig(BaseModel):
    """Agent identity binding: runner, roles, and model profile."""

    model_config = _FROZEN

    id: str
    name: str
    roles: list[str]
    runner: str
    model_profile: str
    capabilities: list[str]
    restrictions: list[str]


class ModelProfile(BaseModel):
    """LLM provider account and per-day token budget."""

    model_config = _FROZEN

    name: str
    provider: str
    account_type: str
    api_key_env: str
    max_tokens_per_day: int
    allowed_tasks: list[str]


class PolicyRule(BaseModel):
    """ABAC/RBAC rule with conditions and allow/deny effect."""

    model_config = _FROZEN

    name: str
    description: str
    conditions: dict[str, Any]
    effect: Literal["allow", "deny"]


class Task(BaseModel):
    """Unit of work assigned to an agent within a project."""

    model_config = _FROZEN

    id: UUID = Field(default_factory=uuid4)
    project_id: str
    agent_id: str
    task_type: str
    payload: dict[str, Any]
    created_at: datetime = Field(default_factory=_utc_now)


class TaskStatus(BaseModel):
    """Current execution state of a task."""

    model_config = _FROZEN

    task_id: UUID
    state: TaskState
    progress: int = Field(default=0, ge=0, le=100)
    updated_at: datetime = Field(default_factory=_utc_now)


class PolicyDecision(BaseModel):
    """Result of policy evaluation for TypeScript PolicyClient."""

    model_config = _FROZEN

    allowed: bool
    reason: str
    requires_approval: bool
    policy_id: Optional[str] = None  # noqa: UP045
    evaluation_path: Optional[str] = None  # noqa: UP045 — rbac | abac | guardrail | kill_switch | identity | approval | rbac_allow
    #: Set only in shadow enforcement: what enforce mode would have returned
    #: when it is stricter than the decision actually given (ADR-SACP-017).
    shadow: Optional[dict[str, Any]] = None  # noqa: UP045


class AgentIdentity(BaseModel):
    """Verified agent identity for cross-language policy checks."""

    model_config = _FROZEN

    agent_id: str
    project_id: str
    role: str
    jwt_claims: dict[str, Any]
    did: Union[str, None] = None  # noqa: UP007


class ApprovalRequest(BaseModel):
    """Human-in-the-loop approval request for a gated action."""

    model_config = _FROZEN

    id: UUID = Field(default_factory=uuid4)
    event_type: str
    context: dict[str, Any]
    created_at: datetime = Field(default_factory=_utc_now)


class ApprovalDecision(BaseModel):
    """Recorded outcome of an approval request."""

    model_config = _FROZEN

    request_id: UUID
    approved: bool
    approver: str
    decided_at: datetime = Field(default_factory=_utc_now)


class RegisteredAction(BaseModel):
    """Canonical action name registered for policy and MCP binding."""

    model_config = _FROZEN

    name: str


class RbacRolePolicy(BaseModel):
    """RBAC allowed/denied action sets for a single role."""

    model_config = _FROZEN

    allowed_actions: list[str] = Field(default_factory=list)
    denied_actions: list[str] = Field(default_factory=list)


class RbacConfig(BaseModel):
    """RBAC configuration keyed by role name."""

    model_config = _FROZEN

    roles: dict[str, RbacRolePolicy]


class GuardrailTarget(BaseModel):
    """Roles and actions a guardrail applies to."""

    model_config = _FROZEN

    roles: list[str] = Field(default_factory=list)
    actions: list[str] = Field(default_factory=list)


class Guardrail(BaseModel):
    """Pre-execution guardrail check configuration."""

    model_config = _FROZEN

    id: str
    description: str = ""
    applies_to: GuardrailTarget


class KillSwitch(BaseModel):
    """Global circuit breaker — when active, all policy evaluations deny."""

    model_config = _FROZEN

    active: bool = False
    reason: str = ""


class TelemetryEvent(BaseModel):
    """Append-only audit/telemetry record."""

    model_config = _FROZEN

    event_id: str = Field(default_factory=lambda: str(uuid4()))
    event_type: str
    agent_id: str
    project_id: str
    payload: dict[str, Any]
    timestamp: datetime = Field(default_factory=_utc_now)
    event_hash: str = ""
    previous_hash: Union[str, None] = None  # noqa: UP007
    id: UUID = Field(default_factory=uuid4)


class AnalyzeFinding(BaseModel):
    """Argos Detect stage output (C+-3 / ADR-3)."""

    model_config = _FROZEN

    anomaly_detected: bool
    event_count: int
    z_score_anomaly: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class RepairProposal(BaseModel):
    """Argos Repair stage output."""

    model_config = _FROZEN

    action: str
    target: str
    rationale: str


class ReviewDecision(BaseModel):
    """Argos Review stage output."""

    model_config = _FROZEN

    approved: bool
    requires_approval: bool
    approval_id: str | None = None


class MutateResult(BaseModel):
    """Argos Mutate stage output — proposal only, no YAML write."""

    model_config = _FROZEN

    applied: bool
    proposal: dict[str, Any] = Field(default_factory=dict)


class McpError(BaseModel):
    """JSON-RPC style error envelope for MCP tool failures."""

    model_config = _FROZEN

    code: int
    message: str
    data: Union[dict[str, Any], None] = None  # noqa: UP007


__all__ = [
    "AgentConfig",
    "AgentIdentity",
    "AnalyzeFinding",
    "ApprovalDecision",
    "ApprovalRequest",
    "Guardrail",
    "GuardrailTarget",
    "KillSwitch",
    "McpError",
    "ModelProfile",
    "MutateResult",
    "PolicyDecision",
    "PolicyRule",
    "ProjectConfig",
    "RbacConfig",
    "RbacRolePolicy",
    "RegisteredAction",
    "RepairProposal",
    "ReviewDecision",
    "Task",
    "TaskState",
    "TaskStatus",
    "TelemetryEvent",
]
