"""Test credentials for POST /policy/evaluate caller authentication (SACP step 0).

Every principal the HTTP tests act as gets a service key. Secrets are
deterministic test values, never real keys.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

PRINCIPALS = (
    "agent1",
    "agent2",
    "agent3",
    "unknown-agent",
    "unknown-agent-xyz",
    "no-such-agent",
    "rust-prod",
)
KEY_VERSION = 1


def _key_id(agent_id: str) -> str:
    return f"test-{agent_id}"


def _secret(agent_id: str) -> str:
    return f"test-secret-{agent_id}"


def write_service_keys(path: Path) -> Path:
    lines = ["keys:"]
    for agent in PRINCIPALS:
        lines += [
            f"  - key_id: {_key_id(agent)}",
            f"    key_version: {KEY_VERSION}",
            f"    secret_sha256: {hashlib.sha256(_secret(agent).encode()).hexdigest()}",
            f"    principal: {agent}",
        ]
    lines += [
        "    delegations:",
        "      - {subject_pattern: 'key-*', role: tenant, projects: [rust-gateway]}",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def acp_headers(agent_id: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer acpk.{_key_id(agent_id)}.{_secret(agent_id)}",
        "X-ACP-Key-Version": str(KEY_VERSION),
    }
