"""Deterministic 15-min Telegram status report for ops_platform."""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import time
import urllib.parse
import urllib.request
from typing import Any, Callable

from .http_client import kaneo_get_resilient
from .masking import anonymize_text

TSI = dt.timezone(dt.timedelta(hours=3), name="TSİ")


def _load_env_file(path: str) -> dict[str, str]:
    p = pathlib.Path(str(path or ""))
    if not p.is_file():
        return {}
    out: dict[str, str] = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _default_cmd_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
    r = subprocess.run(argv, text=True, capture_output=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def _default_telegram_transport(url: str, fields: dict[str, Any], timeout: float) -> tuple[int, dict]:
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))


def _save_state_atomic(state_dir: pathlib.Path, state: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / "state.json"
    tmp = state_dir / "state.json.tmp"
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)


def build_and_send_status_report(
    cfg: dict[str, Any],
    *,
    dry_run: bool = False,
    force: bool = False,
    now_tsi: dt.datetime | None = None,
    command_runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
    kaneo_transport: Callable[[str, str, dict[str, str], float], tuple[int, dict, Any]] | None = None,
    telegram_transport: Callable[[str, dict[str, Any], float], tuple[int, dict]] | None = None,
    clock: Any | None = None,
) -> dict[str, Any]:
    """Build deterministic status report and send to Telegram within active TSİ hours."""
    ops = cfg.get("ops_platform") or {}
    sr = ops.get("status_report") or {}
    masking_cfg = ops.get("masking") or {}

    now = now_tsi if now_tsi is not None else dt.datetime.now(TSI)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TSI)
    else:
        now = now.astimezone(TSI)

    hours = sr.get("active_hours_tsi") or [7, 23]
    start_h, end_h = int(hours[0]), int(hours[1])
    in_window = start_h <= now.hour <= end_h
    if not in_window and not force:
        return {
            "ok": True,
            "status": "green",
            "sent": False,
            "skipped_window": True,
            "text": "",
            "reason": "outside_active_window",
            "findings": [],
        }

    kaneo_env = _load_env_file(str(sr.get("kaneo_secret_file") or ""))
    tg_env = _load_env_file(str(sr.get("telegram_secret_file") or ""))
    kaneo_key = kaneo_env.get("KANEO_API_KEY", "")
    tg_token = tg_env.get("TELEGRAM_BOT_TOKEN", "")
    tg_chat = tg_env.get("TELEGRAM_ALLOWED_CHAT_ID", "")

    if not kaneo_key or not tg_token or not tg_chat:
        return {
            "ok": False,
            "status": "red",
            "sent": False,
            "skipped_window": False,
            "text": "",
            "reason": "invalid_external_config",
            "findings": ["[BLOCKER][RULE-SEC-01] status_report:1 missing external secret config"],
        }

    runner = command_runner if command_runner is not None else _default_cmd_runner
    timeout_s = max(1.0, min(60.0, float(sr.get("timeout_s") or 20.0)))
    min_interval = float(sr.get("min_interval_s") if sr.get("min_interval_s") is not None else 1.0)
    clk = clock if clock is not None else time

    lines: list[str] = [f"Orchestrator Status ({now.strftime('%Y-%m-%d %H:%M')} TSİ)"]
    for unit in sr.get("system_units") or []:
        rc, out, _ = runner(["systemctl", "is-active", str(unit)], timeout_s)
        lines.append(f"- sys {unit}: {(out.strip() or ('active' if rc == 0 else 'inactive'))}")
    for unit in sr.get("user_units") or []:
        rc, out, _ = runner(["systemctl", "--user", "is-active", str(unit)], timeout_s)
        lines.append(f"- usr {unit}: {(out.strip() or ('active' if rc == 0 else 'inactive'))}")
    for ctr in sr.get("containers") or []:
        rc, out, _ = runner(["docker", "inspect", "-f", "{{.State.Status}}", str(ctr)], timeout_s)
        lines.append(f"- ctr {ctr}: {(out.strip() or ('running' if rc == 0 else 'down'))}")

    api_url = str(sr.get("kaneo_api_url") or "").rstrip("/")
    pid = str(sr.get("plt_project_id") or "")
    if api_url and pid and kaneo_transport is not None:
        try:
            todo_cnt = 0
            page = 1
            while page <= 20:
                data, _ = kaneo_get_resilient(
                    f"{api_url}/task/tasks/{pid}?status=to-do&limit=100&page={page}",
                    {"x-api-key": kaneo_key},
                    transport=kaneo_transport,
                    clock=clk,
                    timeout_s=timeout_s,
                    min_interval_s=min_interval,
                    cache={},
                )
                cols = (data.get("data") or data).get("columns") or [] if isinstance(data, dict) else []
                todo_cnt += sum(len(c.get("tasks") or []) for c in cols)
                pag = data.get("pagination") if isinstance(data, dict) else {}
                total_pages = int((pag or {}).get("totalPages") or 1)
                if page >= total_pages:
                    break
                page += 1
            lines.append(f"- kaneo todo: {todo_cnt}")
        except Exception:
            lines.append("- kaneo todo: unavailable")

    max_len = int(sr.get("max_len") or 1200)
    raw_text = "\n".join(lines)
    safe_text = (anonymize_text(raw_text, masking_cfg) or "")[:max_len]

    state_dir = pathlib.Path(str(sr.get("state_dir") or ""))
    if str(sr.get("state_dir") or ""):
        _save_state_atomic(state_dir, {"ts": now.isoformat(), "sent": not dry_run})

    if dry_run:
        return {
            "ok": True,
            "status": "green",
            "sent": False,
            "skipped_window": False,
            "text": safe_text,
            "reason": "dry_run",
            "findings": [],
        }

    tg_fn = telegram_transport if telegram_transport is not None else _default_telegram_transport
    try:
        code, resp = tg_fn(
            f"https://api.telegram.org/bot{tg_token}/sendMessage",
            {"chat_id": tg_chat, "text": safe_text},
            timeout_s,
        )
        ok_tg = 200 <= int(code) < 300 and (not isinstance(resp, dict) or resp.get("ok", True) is not False)
    except Exception:
        ok_tg = False

    if not ok_tg:
        return {
            "ok": False,
            "status": "red",
            "sent": False,
            "skipped_window": False,
            "text": safe_text,
            "reason": "telegram_send_failed",
            "findings": ["[BLOCKER][RULE-CONC-02] status_report:1 telegram delivery failed"],
        }

    return {
        "ok": True,
        "status": "green",
        "sent": True,
        "skipped_window": False,
        "text": safe_text,
        "reason": "ok",
        "findings": [],
    }
