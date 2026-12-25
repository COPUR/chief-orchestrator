"""Provider-agnostic Gate A role adapters (PLT-187 / UC-PLT-80)."""
from __future__ import annotations

from typing import Any


def build_role_adapter(role_name: str, gate_a_cfg: dict[str, Any]) -> dict[str, Any]:
    """Return provider-agnostic role configuration for Gate A checks."""
    roles = (gate_a_cfg or {}).get("roles") or {}
    cfg = dict(roles.get(role_name) or {})
    return {
        "role": role_name,
        "provider": str(cfg.get("provider") or "stub"),
        "model": str(cfg.get("model") or "role-default"),
        "effort": str(cfg.get("effort") or "high"),
    }
