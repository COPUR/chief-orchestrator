"""ORCH-82: Portable Linux VM Chief Order Dispatch (UC-PLT-01 / PLT-FS-01 / PLT-F01).

Runs fully inside the Linux VM via /opt/agent-host/bin/agy_dispatch.sh (argv list, no shell,
no limactl, no Mac keychain, no Mac paths). Feature-flagged (default off), idempotent,
hold/stop-aware, bounded timeout, and secret-safe.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import pathlib
import re
import subprocess
import urllib.request
from typing import Any, Callable

from temporalio import activity

from . import kaneo_assign
from .mask import mask

LOG = logging.getLogger(__name__)
TSI_TZ = dt.timezone(dt.timedelta(hours=3), name="TSİ")
FORBIDDEN_PORTABILITY_TOKENS = ("limactl", "/Users/", "keychain", "osascript")
REQUIRED_RESULT_FIELDS = ("family", "order", "exit_code", "conversation_id", "status", "result")


class VmDispatchError(RuntimeError):
    """Base error for VM dispatch failures, carrying structured Temporal outcome."""

    def __init__(self, message: str, outcome: dict | None = None):
        super().__init__(message)
        self.outcome = outcome or {}


class InvalidFamilyError(VmDispatchError):
    """Raised when the requested family is not in the configured allowlist."""


class HoldBlockedError(VmDispatchError):
    """Raised when an active hold/stop marker blocks dispatch."""


class PortabilityError(VmDispatchError):
    """Raised when a Mac-only command or path is detected."""


class MissingResultFileError(VmDispatchError):
    """Raised when agy_dispatch.sh produces no readable result JSON file."""


class DispatchTimeoutError(VmDispatchError):
    """Raised when agy_dispatch.sh exceeds the configured bounded timeout."""


class VmDispatchFailure(VmDispatchError):
    """Raised when agy_dispatch.sh exits non-zero or reports status != ok."""


def _now_tsi() -> str:
    return dt.datetime.now(TSI_TZ).isoformat(timespec="seconds")


def _assert_portable_str(value: str, label: str) -> None:
    low = value.lower()
    for token in FORBIDDEN_PORTABILITY_TOKENS:
        if token.lower() in low:
            raise PortabilityError(f"{label} violates VM portability rule: contains {token!r}")


def _redact(value: Any, secret: str | None) -> Any:
    if isinstance(value, str):
        s = value.replace(secret, "[REDACTED]") if secret else value
        return mask(s)
    if isinstance(value, dict):
        return {k: _redact(v, secret) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, secret) for v in value]
    return value


def load_vm_secret(secret_file: str) -> str | None:
    """Read a VM-local secret file (raw key or KEY=VALUE .env). Never touches Mac keychain or alters permissions."""
    if not secret_file:
        return None
    _assert_portable_str(secret_file, "secret_file")
    p = pathlib.Path(os.path.expanduser(secret_file))
    if not p.exists():
        return None
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("KANEO_API_KEY="):
            val = s.split("=", 1)[1].strip().strip('"').strip("'")
            return val or None
    val = raw.strip()
    return val or None


def validate_family(family: str, allowed_families: list[str]) -> str:
    allowed = {str(f).strip().upper() for f in (allowed_families or []) if str(f).strip()}
    if not isinstance(family, str) or not family.strip():
        raise InvalidFamilyError("family must be a non-empty string")
    fam = family.strip()
    if fam != fam.upper() or fam not in allowed:
        raise InvalidFamilyError(f"unknown or unapproved family {family!r}")
    return fam


def check_hold_markers(hold_dir: str, family: str, card_key: str, released_cards: list[str] | None = None) -> None:
    released = {str(c).strip() for c in (released_cards or []) if str(c).strip()}
    if card_key and card_key in released:
        return
    base = pathlib.Path(os.path.expanduser(hold_dir))
    if not base.exists() or not base.is_dir():
        raise HoldBlockedError(
            f"dispatch blocked: hold directory missing (fail-closed): {base}",
            outcome={"status": "blocked", "reason": "hold_dir_missing", "hold_dir": str(base)},
        )
    candidates = (f"{family}.hold", f"{family}.stop", "GLOBAL.hold", "GLOBAL.stop", "halt", "stop")
    for name in candidates:
        marker = base / name
        if marker.exists():
            raise HoldBlockedError(
                f"dispatch blocked by active marker {marker.name}",
                outcome={"status": "blocked", "reason": f"marker:{marker.name}"},
            )


def build_dispatch_command(
    cfg: dict,
    family: str,
    order_path: str,
    conversation_id: str | None = None,
) -> list[str]:
    vcfg = cfg["vm_dispatch"]
    fam = validate_family(family, vcfg.get("families") or [])
    script_path = str(vcfg.get("script_path") or "/opt/agent-host/bin/agy_dispatch.sh")
    cmd = [script_path, fam, str(order_path)]
    if conversation_id:
        cmd.append(str(conversation_id))
    for part in cmd:
        _assert_portable_str(part, "dispatch_command")
    return cmd


def _default_runner(cmd: list[str], *, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=False, text=True, capture_output=True, timeout=timeout)


def _load_idempotency_store(state_file: pathlib.Path) -> dict:
    if not state_file.exists():
        return {}
    return json.loads(state_file.read_text(encoding="utf-8"))


def _save_idempotency_record(state_file: pathlib.Path, key: str, outcome: dict) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    data = _load_idempotency_store(state_file)
    data[key] = outcome
    tmp = state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, state_file)


def _extract_result_path(stdout: str) -> pathlib.Path | None:
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    if not lines:
        return None
    return pathlib.Path(os.path.expanduser(lines[-1]))


def _parse_result_file(result_path: pathlib.Path | None) -> dict:
    if result_path is None or not result_path.exists():
        raise MissingResultFileError(
            f"missing VM dispatch result JSON: {result_path}",
            outcome={"status": "failed", "reason": "missing_result_file", "result_path": str(result_path or "")},
        )
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MissingResultFileError(
            f"unreadable VM dispatch result JSON {result_path}: {exc}",
            outcome={"status": "failed", "reason": "invalid_result_json", "result_path": str(result_path)},
        ) from exc
    if not isinstance(data, dict) or not all(k in data for k in REQUIRED_RESULT_FIELDS):
        raise MissingResultFileError(
            f"incomplete VM dispatch result JSON {result_path}",
            outcome={"status": "failed", "reason": "incomplete_result_json", "result_path": str(result_path)},
        )
    return data


_PR_URL_RE = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+")
_VALID_CHIEF_STATUSES = frozenset({"done", "blocked", "failed", "needs_decision"})


def _extract_last_json_obj(text: str) -> dict | None:
    dec = json.JSONDecoder()
    last: dict | None = None
    s = str(text or "")
    idx = 0
    while idx < len(s):
        pos = s.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end = dec.raw_decode(s, pos)
            if isinstance(obj, dict):
                last = obj
            idx = end
        except ValueError:
            idx = pos + 1
    return last


def parse_chief_outcome(result_obj: Any, *, expected_card_key: str = "") -> dict[str, Any]:
    """Parse structured chief outcome from result.structured_output or last JSON in result.response."""
    data: dict | None = None
    if isinstance(result_obj, dict):
        so = result_obj.get("structured_output")
        if isinstance(so, dict):
            data = so
        elif isinstance(result_obj.get("response"), str):
            data = _extract_last_json_obj(result_obj["response"])
        elif any(k in result_obj for k in ("status", "pr_url", "blocked_reason")):
            data = result_obj
    elif isinstance(result_obj, str):
        data = _extract_last_json_obj(result_obj)

    if not isinstance(data, dict):
        return {
            "status": "unknown",
            "pr_url": "",
            "summary": "",
            "blocked_reason": "",
            "counts_as_done": False,
            "kaneo_target_status": None,
        }

    raw_status = str(data.get("status") or "").strip().lower()
    status = raw_status if raw_status in _VALID_CHIEF_STATUSES else "unknown"
    raw_pr = str(data.get("pr_url") or "").strip()
    m_pr = _PR_URL_RE.search(raw_pr)
    pr_url = m_pr.group(0) if m_pr else ""
    summary = str(data.get("summary") or "").strip()
    blocked_reason = str(data.get("blocked_reason") or "").strip()
    card = str(data.get("card") or "").strip()

    if card and expected_card_key and card.upper() != expected_card_key.upper():
        return {
            "status": "mismatch",
            "pr_url": pr_url,
            "summary": summary,
            "blocked_reason": f"card mismatch: expected {expected_card_key}, got {card}",
            "counts_as_done": False,
            "kaneo_target_status": None,
        }

    if status == "done":
        if not pr_url:
            return {
                "status": "done_without_pr",
                "pr_url": "",
                "summary": summary,
                "blocked_reason": "done reported without valid PR URL",
                "counts_as_done": False,
                "kaneo_target_status": None,
            }
        return {
            "status": "done",
            "pr_url": pr_url,
            "summary": summary,
            "blocked_reason": "",
            "counts_as_done": True,
            "kaneo_target_status": "in-review",
        }

    if status in ("blocked", "needs_decision"):
        return {
            "status": status,
            "pr_url": pr_url,
            "summary": summary,
            "blocked_reason": blocked_reason,
            "counts_as_done": False,
            "kaneo_target_status": "decision-needed",
        }

    return {
        "status": status,
        "pr_url": pr_url,
        "summary": summary,
        "blocked_reason": blocked_reason,
        "counts_as_done": False,
        "kaneo_target_status": None,
    }


def _format_kaneo_comment(
    family: str,
    order_path: str,
    status: str,
    result_path: str,
    ts_tsi: str,
    *,
    pr_url: str = "",
    blocked_reason: str = "",
) -> str:
    order_name = pathlib.Path(str(order_path or "")).name or "order.md"
    pr_part = pr_url if pr_url else "PR: none"
    parts = [f"[VM-DISPATCH] family={family} order={order_name} status={status} {pr_part}"]
    if blocked_reason:
        parts.append(f"blocked_reason={blocked_reason}")
    parts.append(f"at={ts_tsi} (TSİ)")
    return " ".join(parts)


def _vm_kaneo_transport(base_url: str, api_key: str):
    """VM-local HTTP transport for kaneo_assign.KaneoClient (no Docker container, no Mac host)."""
    def call(method: str, path: str, body: dict | None = None):
        url = f"{base_url.rstrip('/')}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={"x-api-key": api_key, "content-type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw[:500]}
            return resp.status, parsed
    return call


def _record_kaneo(
    cfg: dict,
    vcfg: dict,
    secret: str | None,
    card_key: str,
    task_id: str,
    comment_text: str,
    kaneo_poster: Callable[..., dict] | None,
    kaneo_transport: Callable[..., tuple[int, dict]] | None = None,
    target_status: str | None = None,
) -> tuple[bool, str]:
    if not card_key and not task_id:
        return False, "skipped-no-card"
    if not secret and kaneo_transport is None:
        return False, "blocked-on-EL"
    if kaneo_poster is not None:
        kaneo_poster(vcfg.get("kaneo_base_url", "http://127.0.0.1:5173"), secret, task_id or card_key, comment_text)
        return True, "commented"
    if not task_id:
        return False, "blocked-no-task-id"
    transport = kaneo_transport or _vm_kaneo_transport(vcfg.get("kaneo_base_url", "http://127.0.0.1:5173"), secret or "")
    if kaneo_transport is not None and not cfg.get("kaneo"):
        code, _ = transport("POST", f"/api/comment/{task_id}", {"content": comment_text})
        if target_status:
            transport("PUT", f"/api/task/status/{task_id}", {"status": target_status})
        return 200 <= int(code) < 300, "commented" if 200 <= int(code) < 300 else "failed"
    from . import config as _config
    base_kaneo = cfg.get("kaneo") or _config.DEFAULTS["kaneo"]
    kaneo_cfg = {**base_kaneo, "writes_enabled": True}
    client = kaneo_assign.KaneoClient({"kaneo": kaneo_cfg}, transport=transport)
    try:
        res = client.comment(task_id, comment_text, card=card_key)
        if target_status and res.get("result") == "commented":
            client.set_status(task_id, target_status, card=card_key)
    except (kaneo_assign.ProjectRefused, kaneo_assign.OperationRefused) as exc:
        return False, f"refused:{exc}"
    ok = res.get("result") == "commented"
    return ok, str(res.get("result", "failed"))


@activity.defn
def dispatch_vm_chief_order(
    cfg: dict,
    family: str,
    order_path: str,
    card_key: str = "",
    attempt_key: str = "",
    conversation_id: str | None = None,
    task_id: str = "",
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    kaneo_poster: Callable[..., dict] | None = None,
    legacy_dispatch: Callable[[], dict] | None = None,
    kaneo_transport: Callable[..., tuple[int, dict]] | None = None,
) -> dict:
    """Dispatch a family chief order inside the Linux VM and record outcome in Kaneo + Temporal."""
    vcfg = cfg["vm_dispatch"]
    if not vcfg.get("enabled", False):
        if legacy_dispatch is not None:
            res = dict(legacy_dispatch())
        else:
            res = {"orders": str(order_path), "action": "would_send", "gui_lock": "not_used"}
        res["mode"] = "legacy_dry_run"
        return res

    fam = validate_family(family, vcfg.get("families") or [])
    check_hold_markers(
        vcfg.get("hold_dir", "~/grok-handover/locks"),
        fam,
        card_key,
        vcfg.get("released_cards") or [],
    )

    idem_key = attempt_key or f"{card_key}:{order_path}:1"
    state_file = pathlib.Path(os.path.expanduser(vcfg.get("state_file", "var/vm_dispatch/idempotency.json")))
    existing = _load_idempotency_store(state_file).get(idem_key)
    if existing is not None:
        return {**existing, "idempotent_replay": True}

    cmd = build_dispatch_command(cfg, fam, order_path, conversation_id=conversation_id)
    timeout_s = int(vcfg.get("timeout_s", 2700))
    secret = load_vm_secret(vcfg.get("kaneo_secret_file", ""))
    exec_fn = runner or _default_runner
    ts_tsi = _now_tsi()

    try:
        proc = exec_fn(cmd, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        outcome = _redact(
            {
                "mode": "vm_dispatch",
                "family": fam,
                "order": str(order_path),
                "card_key": card_key,
                "attempt_key": idem_key,
                "exit_code": -1,
                "conversation_id": conversation_id,
                "status": "timeout",
                "result_path": "",
                "timestamp_tsi": ts_tsi,
            },
            secret,
        )
        _save_idempotency_record(state_file, idem_key, outcome)
        comment = _redact(_format_kaneo_comment(fam, str(order_path), "timeout", "", ts_tsi), secret)
        k_ok, k_st = _record_kaneo(cfg, vcfg, secret, card_key, task_id, comment, kaneo_poster, kaneo_transport)
        outcome["kaneo_recorded"], outcome["kaneo_status"] = k_ok, k_st
        raise DispatchTimeoutError(f"VM dispatch timed out after {timeout_s}s", outcome=outcome) from exc

    result_path = _extract_result_path(proc.stdout)
    parsed = _parse_result_file(result_path)
    exit_code = int(parsed["exit_code"])
    status = str(parsed["status"])
    proc_ok = proc.returncode == 0 and exit_code == 0 and status == "ok"
    if proc_ok:
        chief = parse_chief_outcome(parsed["result"], expected_card_key=card_key)
        final_status = chief["status"]
        pr_url = chief["pr_url"]
        blocked_reason = chief["blocked_reason"]
        kaneo_target = chief["kaneo_target_status"]
    else:
        final_status = "failed"
        pr_url = ""
        blocked_reason = ""
        kaneo_target = None

    outcome = _redact(
        {
            "mode": "vm_dispatch",
            "family": parsed["family"],
            "order": parsed["order"],
            "card_key": card_key,
            "attempt_key": idem_key,
            "exit_code": exit_code if exit_code != 0 else proc.returncode,
            "conversation_id": parsed["conversation_id"],
            "status": final_status,
            "pr_url": pr_url,
            "blocked_reason": blocked_reason,
            "result": parsed["result"],
            "result_path": str(result_path),
            "timestamp_tsi": ts_tsi,
            "idempotent_replay": False,
        },
        secret,
    )
    comment = _redact(
        _format_kaneo_comment(
            fam,
            str(order_path),
            final_status,
            str(result_path),
            ts_tsi,
            pr_url=pr_url,
            blocked_reason=blocked_reason,
        ),
        secret,
    )
    k_ok, k_st = _record_kaneo(
        cfg,
        vcfg,
        secret,
        card_key,
        task_id,
        comment,
        kaneo_poster,
        kaneo_transport,
        target_status=kaneo_target,
    )
    outcome["kaneo_recorded"] = k_ok
    outcome["kaneo_status"] = k_st
    _save_idempotency_record(state_file, idem_key, outcome)
    LOG.info("vm_dispatch completed: family=%s card=%s status=%s", fam, card_key, final_status)

    if not proc_ok:
        raise VmDispatchFailure(
            f"VM dispatch failed: family={fam} rc={proc.returncode} exit_code={exit_code} status={status}",
            outcome=outcome,
        )
    return outcome
