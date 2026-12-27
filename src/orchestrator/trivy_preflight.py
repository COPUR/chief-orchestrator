"""Vulnerability scanner (Trivy) DB preflight guard, single-flight bootstrap, and fail-fast classification.

Trace: UC-PLT-130 / PLT-FS-81 / PLT-F180 (PLT-247).
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import pathlib
import re
import subprocess
import threading
import time
from typing import Any, Callable

from temporalio.exceptions import ApplicationError

from . import config as _cfg_mod
from .mask import mask as _mask

_LOGGER = logging.getLogger("orchestrator.trivy_preflight")
_INPROC_LOCKS: dict[str, threading.Lock] = {}
_INPROC_LOCKS_GUARD = threading.Lock()

_PATH_RE = re.compile(r"(?:/[A-Za-z0-9_.-]+){2,}")
_IP_PORT_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?\b")
_HOME_RE = re.compile(r"~/[^\s'\",;:]+")


def sanitize_preflight_text(text: str) -> str:
    """Redact filesystem paths, IPs/ports, and secrets before telemetry or exception emission."""
    out = _mask(str(text or ""))
    out = _PATH_RE.sub("[REDACTED_PATH]", out)
    out = _HOME_RE.sub("[REDACTED_PATH]", out)
    out = _IP_PORT_RE.sub("[REDACTED_HOST]", out)
    return out


def _get_inproc_lock(key: str) -> threading.Lock:
    with _INPROC_LOCKS_GUARD:
        lk = _INPROC_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _INPROC_LOCKS[key] = lk
        return lk


def inspect_trivy_db(cache_dir: str | pathlib.Path) -> dict[str, Any]:
    """Check whether the configured Trivy DB cache exists, is non-empty, and is readable."""
    if not str(cache_dir or "").strip():
        return {"ok": False, "reason_code": "vuln_db_config_invalid"}
    root = pathlib.Path(cache_dir)
    if not root.exists():
        return {"ok": False, "reason_code": "vuln_db_missing"}
    if not os.access(root, os.R_OK | os.X_OK):
        return {"ok": False, "reason_code": "vuln_db_unreadable"}
    db_file = root / "db" / "trivy.db"
    if not db_file.exists():
        return {"ok": False, "reason_code": "vuln_db_missing"}
    if not db_file.is_file() or not os.access(db_file, os.R_OK):
        return {"ok": False, "reason_code": "vuln_db_unreadable"}
    try:
        size = db_file.stat().st_size
    except OSError:
        return {"ok": False, "reason_code": "vuln_db_unreadable"}
    if size <= 0:
        return {"ok": False, "reason_code": "vuln_db_empty"}
    return {"ok": True, "reason_code": "vuln_db_ready", "size_bytes": size}


def _default_bootstrap_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, shell=False, text=True, capture_output=True, timeout=timeout)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def ensure_trivy_db_ready(
    *,
    cache_dir: str | pathlib.Path | None = None,
    policy_mode: str | None = None,
    trivy_bin: str | None = None,
    lock_timeout_s: int | None = None,
    bootstrap_timeout_s: int | None = None,
    temporal_namespace: str | None = None,
    runner: Callable[[list[str], int], tuple[int, str, str]] | None = None,
    telemetry_sink: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Validate Trivy DB readiness; single-flight bootstrap or raise non-retryable ApplicationError."""
    env_cfg = _cfg_mod.trivy_preflight_env()
    c_dir = str(cache_dir if cache_dir is not None else env_cfg["cache_dir"]).strip()
    mode = str(policy_mode if policy_mode is not None else env_cfg["policy_mode"]).strip().lower()
    t_bin = str(trivy_bin if trivy_bin is not None else env_cfg["trivy_bin"]).strip() or "trivy"
    l_timeout = int(lock_timeout_s if lock_timeout_s is not None else env_cfg["lock_timeout_s"])
    b_timeout = int(bootstrap_timeout_s if bootstrap_timeout_s is not None else env_cfg["bootstrap_timeout_s"])
    ns = str(temporal_namespace if temporal_namespace is not None else env_cfg["temporal_namespace"])

    def _emit(
        *,
        preflight_ok: bool,
        bootstrap_attempted: bool,
        bootstrap_succeeded: bool,
        reason_code: str,
        owner_action_required: bool,
    ) -> dict[str, Any]:
        rec = {
            "event": "security_scan_db_preflight",
            "temporal_namespace": ns,
            "policy_mode": mode,
            "preflight_ok": preflight_ok,
            "bootstrap_attempted": bootstrap_attempted,
            "bootstrap_succeeded": bootstrap_succeeded,
            "reason_code": reason_code,
            "owner_action_required": owner_action_required,
        }
        _LOGGER.info("%s", json.dumps(rec, sort_keys=True))
        if telemetry_sink is not None:
            telemetry_sink(rec)
        return rec

    if mode not in ("bootstrap", "fail_fast") or not c_dir:
        rec = _emit(
            preflight_ok=False,
            bootstrap_attempted=False,
            bootstrap_succeeded=False,
            reason_code="vuln_db_config_invalid",
            owner_action_required=True,
        )
        raise ApplicationError(
            "vulnerability DB preflight configuration invalid; owner action required",
            rec,
            type="vuln_db_config_invalid",
            non_retryable=True,
        )

    check = inspect_trivy_db(c_dir)
    if check["ok"]:
        return {**_emit(preflight_ok=True, bootstrap_attempted=False, bootstrap_succeeded=False, reason_code="vuln_db_ready", owner_action_required=False), "cache_dir": c_dir}

    reason = str(check["reason_code"])
    if reason in ("vuln_db_unreadable", "vuln_db_config_invalid") or mode == "fail_fast":
        rec = _emit(
            preflight_ok=False,
            bootstrap_attempted=False,
            bootstrap_succeeded=False,
            reason_code=reason,
            owner_action_required=True,
        )
        raise ApplicationError(
            f"vulnerability DB preflight failed ({reason}); owner action required",
            rec,
            type=reason,
            non_retryable=True,
        )

    # Single-flight bootstrap (in-process lock + cross-process flock)
    root = pathlib.Path(c_dir)
    root.mkdir(parents=True, exist_ok=True)
    lock_file = root / ".trivy-db-bootstrap.lock"
    inproc = _get_inproc_lock(str(root.resolve()))
    deadline = time.monotonic() + max(1, l_timeout)
    acquired_inproc = inproc.acquire(timeout=max(1.0, float(l_timeout)))
    if not acquired_inproc:
        rec = _emit(preflight_ok=False, bootstrap_attempted=True, bootstrap_succeeded=False, reason_code="vuln_db_lock_timeout", owner_action_required=True)
        raise ApplicationError("vulnerability DB bootstrap lock timeout", rec, type="vuln_db_lock_timeout", non_retryable=True)

    try:
        with lock_file.open("a+", encoding="utf-8") as fh:
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        rec = _emit(preflight_ok=False, bootstrap_attempted=True, bootstrap_succeeded=False, reason_code="vuln_db_lock_timeout", owner_action_required=True)
                        raise ApplicationError("vulnerability DB bootstrap lock timeout", rec, type="vuln_db_lock_timeout", non_retryable=True)
                    time.sleep(0.05)
            try:
                # Double-check after acquiring lock
                recheck = inspect_trivy_db(c_dir)
                if recheck["ok"]:
                    return {**_emit(preflight_ok=True, bootstrap_attempted=False, bootstrap_succeeded=False, reason_code="vuln_db_ready", owner_action_required=False), "cache_dir": c_dir}

                exec_fn = runner or _default_bootstrap_runner
                rc, _out, err = exec_fn([t_bin, "image", "--download-db-only", "--cache-dir", c_dir], b_timeout)
                post = inspect_trivy_db(c_dir)
                if rc != 0 or not post["ok"]:
                    rec = _emit(preflight_ok=False, bootstrap_attempted=True, bootstrap_succeeded=False, reason_code="vuln_db_bootstrap_failed", owner_action_required=True)
                    raise ApplicationError(
                        f"vulnerability DB bootstrap failed: {sanitize_preflight_text(err[-200:])}",
                        rec,
                        type="vuln_db_bootstrap_failed",
                        non_retryable=True,
                    )
                return {**_emit(preflight_ok=True, bootstrap_attempted=True, bootstrap_succeeded=True, reason_code="vuln_db_bootstrapped", owner_action_required=False), "cache_dir": c_dir}
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        inproc.release()
