"""Caller authentication for POST /policy/evaluate (SACP step 0).

Before this module the PDP trusted whatever ``agent_id`` the request body
carried, so any host that could reach ACP could act as ``rust-prod`` (or any
other registered agent) and inherit its roles. It also let request ``args``
override the attributes ABAC rules decide on (``role``, ``environment``,
``approval_status``, unverified ``jwt_claims``).

Contract after this change:

* Every call carries ``Authorization: Bearer acpk.<key_id>.<secret>`` and
  ``X-ACP-Key-Version: <n>``. The key resolves server-side to a *principal*
  (an agent in ``agents.yml``). Secrets are stored only as SHA-256 hex.
* ``key_version`` must equal the stored version of that key id; at most the
  versions listed as active are accepted, so rotation is "add v+1, roll the
  caller, retire v" (same shape as the gateway's tenant keys, PR #113).
* The subject that policy is evaluated for is either the principal itself, or
  a subject the principal is explicitly allowed to *delegate* for (the gateway
  evaluating on behalf of tenant keys). A delegated subject's role comes from
  the key's grant, never from the body.
* Attributes that decide policy are server-owned. Request ``args`` that try to
  set them are rejected, and the server writes ``environment`` itself.
* Everything fails closed: missing key file, malformed header, unknown key,
  wrong version, expired or revoked key, or a body that claims another
  identity all produce a deny.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

#: Attribute names a caller may never set through ``args``.
RESERVED_ARG_KEYS: frozenset[str] = frozenset(
    {
        "agent_id",
        "project_id",
        "role",
        "tool_name",
        "action",
        "environment",
        "approval_status",
        "jwt_claims",
        "principal",
        "subject",
    }
)

_TOKEN_PREFIX = "acpk"


class CallerAuthError(Exception):
    """Authentication or identity-binding failure; ``reason`` is safe to return."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Delegation:
    """Subjects a principal may evaluate on behalf of, and the role they get."""

    subject_pattern: str
    role: str
    projects: tuple[str, ...]


@dataclass(frozen=True)
class ServiceKey:
    key_id: str
    key_version: int
    secret_sha256: str
    principal: str
    status: str = "active"
    not_after: float | None = None
    delegations: tuple[Delegation, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class Principal:
    agent_id: str
    key_id: str
    key_version: int
    delegations: tuple[Delegation, ...]


@dataclass(frozen=True)
class EvaluationSubject:
    agent_id: str
    role: str | None  # None = resolve from registry (principal acting as itself)
    principal: str
    delegated: bool


def load_service_keys(path: Path) -> dict[str, ServiceKey]:
    """Parse ``service_keys.yml``. Raises ``CallerAuthError`` on any problem."""
    if not path.is_file():
        raise CallerAuthError("caller_auth_unconfigured")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise CallerAuthError("caller_auth_unconfigured") from exc
    keys: dict[str, ServiceKey] = {}
    for entry in raw.get("keys", []) or []:
        try:
            delegations = tuple(
                Delegation(
                    subject_pattern=str(d["subject_pattern"]),
                    role=str(d["role"]),
                    projects=tuple(str(p) for p in d.get("projects", [])),
                )
                for d in entry.get("delegations", []) or []
            )
            key = ServiceKey(
                key_id=str(entry["key_id"]),
                key_version=int(entry["key_version"]),
                secret_sha256=str(entry["secret_sha256"]).lower(),
                principal=str(entry["principal"]),
                status=str(entry.get("status", "active")),
                not_after=float(entry["not_after"]) if entry.get("not_after") else None,
                delegations=delegations,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CallerAuthError("caller_auth_unconfigured") from exc
        if len(key.secret_sha256) != 64:
            raise CallerAuthError("caller_auth_unconfigured")
        if key.key_id in keys:
            raise CallerAuthError("caller_auth_unconfigured")
        keys[key.key_id] = key
    if not keys:
        raise CallerAuthError("caller_auth_unconfigured")
    return keys


def default_service_keys_path(config_dir: Path) -> Path:
    override = os.environ.get("ACP_SERVICE_KEYS_FILE")
    return Path(override) if override else config_dir / "service_keys.yml"


def authenticate(
    authorization: str | None,
    key_version_header: str | None,
    keys: dict[str, ServiceKey],
    *,
    now: float | None = None,
) -> Principal:
    """Resolve the calling principal from headers, or raise ``CallerAuthError``."""
    if not authorization or not authorization.startswith("Bearer "):
        raise CallerAuthError("caller_auth_missing")
    token = authorization[len("Bearer ") :].strip()
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != _TOKEN_PREFIX or not parts[1] or not parts[2]:
        raise CallerAuthError("caller_auth_malformed")
    key_id, secret = parts[1], parts[2]
    if key_version_header is None or not key_version_header.strip().isdigit():
        raise CallerAuthError("caller_key_version_missing")

    key = keys.get(key_id)
    presented = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    # Compare even for unknown key ids so timing does not reveal which ids exist.
    expected = key.secret_sha256 if key is not None else "0" * 64
    if not hmac.compare_digest(presented, expected) or key is None:
        raise CallerAuthError("caller_auth_invalid")
    if int(key_version_header) != key.key_version:
        raise CallerAuthError("caller_key_version_mismatch")
    if key.status != "active":
        raise CallerAuthError("caller_key_revoked")
    current = time.time() if now is None else now
    if key.not_after is not None and current >= key.not_after:
        raise CallerAuthError("caller_key_expired")
    return Principal(
        agent_id=key.principal,
        key_id=key.key_id,
        key_version=key.key_version,
        delegations=key.delegations,
    )


def bind_subject(
    principal: Principal,
    body_agent_id: str,
    body_role: str | None,
    project_id: str,
) -> EvaluationSubject:
    """Decide which subject and role the request is evaluated as."""
    if body_agent_id == principal.agent_id:
        # Acting as itself: the role (if any) is still checked against the
        # registry by the caller of this function (_resolve_role).
        return EvaluationSubject(
            agent_id=principal.agent_id,
            role=body_role,
            principal=principal.agent_id,
            delegated=False,
        )
    for grant in principal.delegations:
        if not fnmatchcase(body_agent_id, grant.subject_pattern):
            continue
        if grant.projects and project_id not in grant.projects:
            continue
        if body_role is not None and body_role != grant.role:
            raise CallerAuthError("delegated_role_not_granted")
        return EvaluationSubject(
            agent_id=body_agent_id, role=grant.role, principal=principal.agent_id, delegated=True
        )
    raise CallerAuthError("subject_not_bound_to_caller")


def sanitize_args(args: dict[str, Any]) -> dict[str, Any]:
    """Reject caller-supplied values for server-owned attributes."""
    clash = sorted(k for k in args if k.lower() in RESERVED_ARG_KEYS)
    if clash:
        raise CallerAuthError("reserved_attribute_in_args:" + ",".join(clash))
    return dict(args)


def server_attributes() -> dict[str, str]:
    """Attributes ACP owns. Unknown deployment environment fails closed to prod.

    ``approval_status`` is deliberately NOT set here: absent means "no
    approval decision yet", which keeps the ``requires_approval`` guardrail
    flow working, while a caller can no longer assert ``approved`` (it is a
    reserved key). Wiring a server-side approval lookup (approval id ->
    ApprovalGate) is a follow-up.
    """
    env = os.environ.get("ACP_ENVIRONMENT", "prod").strip().lower() or "prod"
    return {"environment": env}


def client_auth_headers() -> dict[str, str]:
    """Headers an in-repo caller (CLI, MCP git server) sends to /policy/evaluate.

    Reads ``ACP_SERVICE_KEY`` (``acpk.<key_id>.<secret>``) and
    ``ACP_SERVICE_KEY_VERSION``. When either is missing nothing is added and
    the server denies the call: the client never invents credentials.
    """
    key = os.environ.get("ACP_SERVICE_KEY", "").strip()
    version = os.environ.get("ACP_SERVICE_KEY_VERSION", "").strip()
    if not key or not version:
        return {}
    return {"Authorization": f"Bearer {key}", "X-ACP-Key-Version": version}


def hash_secret(secret: str) -> str:
    """Helper for provisioning: the value to store as ``secret_sha256``."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()
