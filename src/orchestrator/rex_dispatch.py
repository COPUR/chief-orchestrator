"""Rex named-session execution helper for chief agy dispatches (PLT-740 / UC-PLT-740).

Restores Rex named-session dispatch while preserving fail-closed scored Gemini neon/carbon
model routing (zero default effort), checking Rex server health before launch, persisting
the session reference in dispatch/workflow metadata, and degrading cleanly with a
non-blocking debt finding when the Rex server is unreachable.
Zero new runtime dependencies; no Redis; all env read via config.rex_dispatch_env().
"""

from __future__ import annotations

import logging
import os
import pathlib
import re
import shutil
import subprocess
from typing import Any, Callable, Mapping

from . import config as _cfg_mod
from . import debt_escalation as _de
from . import model_routing as _mr
from .mask import mask as _mask

_LOGGER = logging.getLogger("orchestrator.rex_dispatch")
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _slug(value: str, fallback: str = "") -> str:
    cleaned = _SLUG_RE.sub("-", str(value or "").strip().lower()).strip("-")
    return cleaned or fallback


def resolve_rex_session_name(
    family: str,
    card_key: str = "",
    *,
    prefix: str | None = None,
) -> str:
    """Resolve deterministic named Rex session label for a family/card dispatch."""
    pfx = _slug(prefix or _cfg_mod.rex_dispatch_env()["session_prefix"], "chief")
    fam = _slug(family, "adhoc")
    card = _slug(card_key, "")
    if card:
        return f"{pfx}-{fam}-{card}"
    return f"{pfx}-{fam}"


def _resolve_rex_binary(rex_bin: str | None = None) -> str:
    candidate = str(rex_bin or _cfg_mod.rex_dispatch_env()["rex_bin"] or "").strip()
    if candidate:
        p = pathlib.Path(os.path.expanduser(candidate))
        return str(p) if p.is_file() and os.access(p, os.X_OK) else ""
    found = shutil.which("rex")
    if found:
        return found
    local_bin = pathlib.Path("~/.local/bin/rex").expanduser()
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return ""


def _default_health_runner(cmd: list[str], *, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=False, text=True, capture_output=True, timeout=timeout, check=False)


def check_rex_server_health(
    *,
    rex_bin: str | None = None,
    timeout_s: int | None = None,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> dict[str, Any]:
    """Check whether the local Rex server is active and reachable."""
    env_cfg = _cfg_mod.rex_dispatch_env()
    to_s = max(1, int(timeout_s or env_cfg["health_timeout_s"]))
    resolved = _resolve_rex_binary(rex_bin)
    if not resolved:
        return {"healthy": False, "reason": "rex_binary_missing", "rex_bin": ""}
    exec_fn = runner or _default_health_runner
    cmd = [resolved, "--timeout", f"{to_s}s", "server", "status"]
    try:
        proc = exec_fn(cmd, timeout=to_s + 2)
    except subprocess.TimeoutExpired:
        return {"healthy": False, "reason": "rex_health_timeout", "rex_bin": resolved}
    except OSError as exc:
        return {"healthy": False, "reason": "rex_server_unreachable", "detail": _mask(str(exc))[:160], "rex_bin": resolved}
    if proc.returncode == 0:
        return {"healthy": True, "reason": "ok", "rex_bin": resolved}
    detail = _mask((proc.stderr or proc.stdout or "").strip())[:160]
    return {"healthy": False, "reason": "rex_server_unreachable", "detail": detail, "rex_bin": resolved}


def _validate_scored_gemini_routing(routing_decision: Mapping[str, Any] | None) -> dict[str, Any]:
    """Fail-closed validation of scored Gemini neon/carbon routing before any Rex interaction."""
    if not isinstance(routing_decision, Mapping) or not routing_decision:
        raise _mr.MissingRoutingDecisionError(
            "missing scored routing decision; refusing Rex named-session dispatch (no default effort)"
        )
    valid = _mr.validate_routing_decision(routing_decision)
    effort = str(valid["effort"]).strip().lower()
    concrete = _mr.resolve_adapter_model(str(valid["model"]), effort)
    if not concrete.startswith(("gemini-4-neon-", "gemini-4-carbon-")):
        raise _mr.InvalidRoutingAttributeError(
            f"disallowed concrete_model {concrete!r}; only gemini-4-neon-* and gemini-4-carbon-* are permitted"
        )
    return {**valid, "concrete_model": concrete}


def record_rex_unavailable_debt(
    *,
    family: str,
    card_key: str,
    reason: str,
    debt_store: Any = None,
    repo: str = "",
    attempt_key: str = "",
) -> dict[str, Any] | None:
    """Record a non-blocking debt finding when Rex is unavailable so fallback never stalls the pipeline."""
    store = debt_store
    if store is None:
        try:
            loaded = _cfg_mod.load()
            if isinstance(loaded.get("release"), dict) and loaded["release"]:
                store = _de.open_debt_store(loaded)
        except Exception as exc:
            _LOGGER.warning("rex fallback debt store unavailable: %s", _mask(str(exc)))
            return None
    if store is None:
        return None
    fam = str(family or "PLT").strip().upper()
    ck = str(card_key or fam).strip().upper()
    src = f"rex:{fam}:{ck or attempt_key}"
    finding = _mask(f"rex_unavailable ({reason}): fell back to direct agy execution without blocking dispatch")
    try:
        return store.record_debt(
            family=fam,
            repo=str(repo or "COPUR/chief-orchestrator"),
            card_key=ck,
            gate="rex_dispatch",
            finding=finding,
            severity="minor",
            src_ref=src,
        )
    except Exception as exc:
        _LOGGER.warning("rex fallback debt write skipped: %s", _mask(str(exc)))
        return None


def prepare_rex_dispatch(
    *,
    family: str,
    card_key: str,
    routing_decision: Mapping[str, Any] | None,
    rex_enabled: bool | None = None,
    rex_health_checker: Callable[[], Mapping[str, Any]] | None = None,
    debt_store: Any = None,
    repo: str = "",
    attempt_key: str = "",
    rex_bin: str | None = None,
    timeout_s: int | None = None,
) -> dict[str, Any]:
    """Validate scored routing fail-closed, check Rex health, and prepare named-session env or debt fallback."""
    _validate_scored_gemini_routing(routing_decision)
    env_cfg = _cfg_mod.rex_dispatch_env()
    enabled = env_cfg["enabled"] if rex_enabled is None else bool(rex_enabled)
    card_u = str(card_key or "").strip().upper()

    if not enabled:
        return {
            "mode": "direct_disabled",
            "rex_active": False,
            "rex_session": None,
            "rex_fallback_reason": "rex_disabled_by_config",
            "rex_debt_id": "",
            "env_updates": {
                "AGY_IN_REX": "0",
                "CHIEF_CARD_ID": card_u,
            },
            "debt_recorded": None,
        }

    session_name = resolve_rex_session_name(family, card_u, prefix=env_cfg["session_prefix"])
    health = (
        dict(rex_health_checker())
        if rex_health_checker is not None
        else check_rex_server_health(rex_bin=rex_bin, timeout_s=timeout_s)
    )
    if bool(health.get("healthy")):
        env_updates = {
            "AGY_IN_REX": "1",
            "REX_SESSION_NAME": session_name,
            "CHIEF_CARD_ID": card_u,
        }
        if env_cfg.get("wrapper_bin"):
            env_updates["AGY_IN_REX_BIN"] = str(env_cfg["wrapper_bin"])
        if health.get("rex_bin"):
            env_updates["REX_BIN"] = str(health["rex_bin"])
        return {
            "mode": "rex_named_session",
            "rex_active": True,
            "rex_session": session_name,
            "rex_fallback_reason": "",
            "rex_debt_id": "",
            "rex_health": health,
            "env_updates": env_updates,
            "debt_recorded": None,
        }

    reason = str(health.get("reason") or "rex_server_unreachable")
    debt_rec = record_rex_unavailable_debt(
        family=family,
        card_key=card_u,
        reason=reason,
        debt_store=debt_store,
        repo=repo,
        attempt_key=attempt_key,
    )
    debt_id = str((debt_rec or {}).get("debt_id") or "")
    return {
        "mode": "direct_fallback",
        "rex_active": False,
        "rex_session": None,
        "rex_fallback_reason": reason,
        "rex_debt_id": debt_id,
        "rex_health": health,
        "env_updates": {
            "AGY_IN_REX": "0",
            "CHIEF_CARD_ID": card_u,
        },
        "debt_recorded": debt_rec,
    }
