"""RBAC enforcement for decision-layer LLM & training operations."""
from __future__ import annotations

from .. import auth as _auth


def require_role(identity: dict | None, action: str) -> None:
    """Require that `identity` holds a role permitting `action`, failing closed."""
    role = (identity or {}).get("role")
    if not _auth.can(role, action):
        actor = (identity or {}).get("user") or "anonymous"
        raise PermissionError(f"actor={actor!r} role={role!r} denied action={action!r}")
