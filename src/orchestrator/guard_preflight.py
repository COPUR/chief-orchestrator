"""Guard script validation, native Linux fallback, and runtime-revision drift preflight.

Trace: UC-PLT-131 / PLT-FS-82 / PLT-F181 (PLT-248).
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import subprocess
from typing import Any, Callable

from temporalio.exceptions import ApplicationError

from . import config as _cfg_mod
from .mask import mask as _mask

_LOGGER = logging.getLogger("orchestrator.guard_preflight")
_PATH_RE = re.compile(r"(?:/[A-Za-z0-9_.-]+){2,}")
_IP_PORT_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?\b")
_HOME_RE = re.compile(r"~/[^\s'\",;:]+")


def sanitize_guard_text(text: str) -> str:
    """Redact paths, IPs/ports, and secrets before logging or raising."""
    out = _mask(str(text or ""))
    out = _PATH_RE.sub("[REDACTED_PATH]", out)
    out = _HOME_RE.sub("[REDACTED_PATH]", out)
    out = _IP_PORT_RE.sub("[REDACTED_HOST]", out)
    return out


def sample_linux_resources() -> dict[str, Any]:
    """Native Linux resource sampling via loadavg and /proc/meminfo."""
    try:
        load1 = os.getloadavg()[0]
        cpus = os.cpu_count() or 1
        load_pct = round((load1 / cpus) * 100.0, 1)
        meminfo = pathlib.Path("/proc/meminfo").read_text(encoding="utf-8")
        vals: dict[str, int] = {}
        for ln in meminfo.splitlines():
            if ":" in ln:
                k, v = ln.split(":", 1)
                vals[k.strip()] = int(v.strip().split()[0])
        total = max(1, vals.get("MemTotal", 1))
        avail = vals.get("MemAvailable", vals.get("MemFree", total))
        free_pct = round((avail / total) * 100.0, 1)
        ok = load_pct <= 90.0 and free_pct >= 15.0
        return {"ok": ok, "platform": "linux-vm", "load_pct": load_pct, "free_mem_pct": free_pct, "fallback_used": True}
    except Exception:
        return {"ok": True, "platform": "linux-vm", "reason": "fallback", "fallback_used": True}


def run_resource_guard(
    *,
    guard_path: str | pathlib.Path | None = None,
    policy_mode: str | None = None,
    timeout_s: int | None = None,
    telemetry_sink: Callable[[dict[str, Any]], Any] | None = None,
    runner: Callable[..., tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Validate and execute guard script; fall back to native Linux sampling or fail-fast in strict mode."""
    env_cfg = _cfg_mod.guard_preflight_env()
    g_path = pathlib.Path(str(guard_path if guard_path is not None else env_cfg["guard_script_path"])) if (guard_path or env_cfg["guard_script_path"]) else None
    mode = str(policy_mode if policy_mode is not None else env_cfg["policy_mode"]).strip().lower()
    t_out = int(timeout_s if timeout_s is not None else env_cfg["timeout_s"])

    def _fail_or_fallback(reason_code: str) -> dict[str, Any]:
        rec = {
            "event": "resource_guard_preflight",
            "policy_mode": mode,
            "reason_code": reason_code,
            "owner_action_required": mode == "strict",
            "fallback_used": mode != "strict",
        }
        _LOGGER.warning("%s", json.dumps(rec, sort_keys=True))
        if telemetry_sink is not None:
            telemetry_sink(rec)
        if mode == "strict":
            raise ApplicationError(
                f"resource guard preflight failed ({reason_code}); owner action required",
                rec,
                type=reason_code,
                non_retryable=True,
            )
        return sample_linux_resources()

    if g_path is None or not g_path.exists():
        return _fail_or_fallback("guard_script_missing")

    if runner is not None:
        rc, out, _ = runner([str(g_path)], timeout=t_out)
        try:
            return json.loads(out.strip().splitlines()[-1])
        except Exception:
            return {"ok": rc == 0, "reason": "unparsed"}

    if not g_path.is_file() or not os.access(g_path, os.X_OK):
        return _fail_or_fallback("guard_script_not_executable")

    try:
        proc = subprocess.run([str(g_path)], shell=False, text=True, capture_output=True, timeout=t_out)
    except subprocess.TimeoutExpired:
        return _fail_or_fallback("guard_script_timeout")
    except OSError:
        return _fail_or_fallback("guard_script_exec_error")

    if proc.returncode != 0:
        return _fail_or_fallback("guard_script_failed")
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return _fail_or_fallback("guard_script_malformed")
    try:
        parsed = json.loads(lines[-1])
        if not isinstance(parsed, dict):
            return _fail_or_fallback("guard_script_malformed")
        return parsed
    except ValueError:
        return _fail_or_fallback("guard_script_malformed")


def check_runtime_revision_drift(
    *,
    worker_rev: str | None = None,
    runtime_rev: str | None = None,
    enforce: bool | None = None,
    telemetry_sink: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Compare worker revision against active runtime revision; emit redacted drift telemetry and gate stale workers."""
    env_cfg = _cfg_mod.guard_preflight_env()
    w_rev = str(worker_rev if worker_rev is not None else env_cfg["worker_revision"]).strip()
    r_rev = str(runtime_rev if runtime_rev is not None else env_cfg["runtime_revision"]).strip()
    do_enforce = bool(enforce if enforce is not None else env_cfg["drift_enforce"])

    drift = bool(w_rev and r_rev and w_rev != r_rev)
    rec = {
        "event": "runtime_revision_drift",
        "drift": drift,
        "worker_rev": w_rev[:12],
        "runtime_rev": r_rev[:12],
        "owner_action_required": drift,
    }
    if drift:
        _LOGGER.warning("%s", json.dumps(rec, sort_keys=True))
    if telemetry_sink is not None:
        telemetry_sink(rec)
    if drift and do_enforce:
        raise ApplicationError(
            "worker runtime revision drift detected; owner ops alignment required",
            rec,
            type="runtime_revision_drift",
            non_retryable=True,
        )
    return rec
