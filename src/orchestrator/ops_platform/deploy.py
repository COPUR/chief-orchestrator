"""Idempotent systemd unit renderer & installer for ops_platform (RULE-SEC-01)."""
from __future__ import annotations

import pathlib
import re
import subprocess
from typing import Any, Callable

_PLACEHOLDER_RE = re.compile(r"__[A-Z0-9_]+__")
_INLINE_SECRET_RE = re.compile(
    r"(?im)^\s*Environment\s*=\s*\"?(?:KANEO_API_KEY|GITHUB_PROJECTS_TOKEN|GH_TOKEN|TELEGRAM_BOT_TOKEN|SECRET|PASSWORD|TOKEN)\s*=",
)
_REQUIRED_KEYS = (
    "service_user",
    "install_dir",
    "state_dir",
    "systemd_unit_dir",
    "sync_env_file",
    "telegram_env_file",
    "sync_on_calendar",
    "report_on_calendar",
)


def _default_cmd_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
    r = subprocess.run(argv, text=True, capture_output=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def _render_units(d: dict[str, Any]) -> dict[str, str]:
    user = d["service_user"]
    install_dir = d["install_dir"]
    state_dir = d["state_dir"]
    sync_env = d["sync_env_file"]
    tg_env = d["telegram_env_file"]
    sync_cal = d["sync_on_calendar"]
    rep_cal = d["report_on_calendar"]

    return {
        "kaneo-github-sync.service": (
            "[Unit]\n"
            "Description=One-way Kaneo to GitHub Projects v2 Sync\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"User={user}\n"
            f"WorkingDirectory={install_dir}\n"
            f"EnvironmentFile={sync_env}\n"
            f"ExecStart={install_dir}/run-kaneo-github-sync.sh\n"
            "TimeoutStartSec=300\n"
        ),
        "kaneo-github-sync.timer": (
            "[Unit]\n"
            "Description=Periodic Kaneo to GitHub Projects v2 Sync\n\n"
            "[Timer]\n"
            f"OnCalendar={sync_cal}\n"
            "Persistent=true\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        ),
        "orchestrator-status-report.service": (
            "[Unit]\n"
            "Description=Deterministic Orchestrator Telegram Status Report\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"User={user}\n"
            f"WorkingDirectory={install_dir}\n"
            f"StateDirectory={pathlib.Path(str(state_dir)).name}\n"
            f"EnvironmentFile={tg_env}\n"
            f"ExecStart={install_dir}/run-status-report.sh\n"
            "TimeoutStartSec=120\n"
        ),
        "orchestrator-status-report.timer": (
            "[Unit]\n"
            "Description=Periodic Deterministic Orchestrator Status Report\n\n"
            "[Timer]\n"
            f"OnCalendar={rep_cal}\n"
            "Persistent=true\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        ),
    }


def install_ops_units(
    cfg: dict[str, Any],
    *,
    target_root: str | pathlib.Path | None = None,
    command_runner: Callable[[list[str], float], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Render and idempotently install ops systemd service and timer units."""
    ops = cfg.get("ops_platform") or {}
    d = ops.get("deploy") or {}
    findings: list[str] = []

    for k in _REQUIRED_KEYS:
        v = str(d.get(k) or "").strip()
        if not v or _PLACEHOLDER_RE.search(v):
            findings.append(f"[BLOCKER][RULE-SEC-01] deploy.{k}:1 missing or unresolved placeholder")
        elif k.endswith("_env_file") and ("=" in v or re.search(r"gh[pousr]_|github_pat_|\d{6,}:[A-Za-z0-9_-]{20,}", v)):
            findings.append(f"[BLOCKER][RULE-SEC-01] deploy.{k}:1 inline secret forbidden in env file path")

    if isinstance(d.get("extra_env"), dict):
        for ek, ev in d["extra_env"].items():
            if any(tok in str(ek).upper() for tok in ("TOKEN", "SECRET", "KEY", "PASS")) and str(ev).strip():
                findings.append(f"[BLOCKER][RULE-SEC-01] deploy.extra_env:1 inline secret {ek} forbidden")

    if findings:
        return {
            "ok": False,
            "status": "red",
            "changed": False,
            "installed_units": [],
            "unit_paths": {},
            "reason": "invalid_deploy_config",
            "findings": findings,
        }

    units = _render_units(d)
    for name, content in units.items():
        if _PLACEHOLDER_RE.search(content):
            findings.append(f"[BLOCKER][RULE-SEC-01] {name}:1 unresolved placeholder token")
        if _INLINE_SECRET_RE.search(content):
            findings.append(f"[BLOCKER][RULE-SEC-01] {name}:1 inline secret assignment forbidden")

    if findings:
        return {
            "ok": False,
            "status": "red",
            "changed": False,
            "installed_units": [],
            "unit_paths": {},
            "reason": "invalid_deploy_config",
            "findings": findings,
        }

    unit_dir = pathlib.Path(str(target_root)) if target_root is not None else pathlib.Path(str(d["systemd_unit_dir"]))
    unit_dir.mkdir(parents=True, exist_ok=True)
    changed = False
    unit_paths: dict[str, str] = {}
    for name, content in units.items():
        p = unit_dir / name
        unit_paths[name] = str(p)
        if not p.exists() or p.read_text(encoding="utf-8") != content:
            p.write_text(content, encoding="utf-8")
            changed = True

    runner = command_runner if command_runner is not None else _default_cmd_runner
    if changed:
        for cmd in (
            ["systemctl", "daemon-reload"],
            ["systemctl", "enable", "--now", "kaneo-github-sync.timer", "orchestrator-status-report.timer"],
        ):
            rc, _out, _err = runner(cmd, 30.0)
            if rc != 0:
                return {
                    "ok": False,
                    "status": "red",
                    "changed": True,
                    "installed_units": sorted(units),
                    "unit_paths": unit_paths,
                    "reason": "systemctl_failed",
                    "findings": [f"[BLOCKER][RULE-CONC-02] deploy:1 systemctl failed rc={rc}"],
                }

    return {
        "ok": True,
        "status": "green",
        "changed": changed,
        "installed_units": sorted(units),
        "unit_paths": unit_paths,
        "reason": "ok",
        "findings": [],
    }
