#!/usr/bin/env python3
"""Independent VM health and Dependabot monitoring.

The same module is used by the Temporal activity and, as a standalone copy, by the
systemd watchdog. Importing this module needs only the Python standard library.
"""
from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import contextlib
import copy
import datetime as dt
import fcntl
import hashlib
import json
import os
import pwd
import re
import shutil
import uuid
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

FAMILIES = ("PLT", "DEN", "CON", "OPF", "MSF", "LEND", "CBDC", "PLT-BA", "BDAT-BA")
WORKERS = tuple(f"chief-orch-worker@{f.lower()}.service" for f in
                ("cbdc", "con", "lend", "msf", "opf", "plt", "den", "gate-a"))
CONTAINERS = ("ah-kaneo", "ah-temporal", "ah-temporal-ui", "ah-postgres",
              "agent-squads-mcp-orchestrator-agent-1")
SCHEDULE_ID = "vm-health-monitor"
WATCHDOG_TIMER = "vm-health-watchdog.timer"
INTERVAL = 7200
SEV_TR = {"critical": "kritik", "high": "yüksek"}
KANEO_PROJECTS = {
    "PLT": ("PLT",), "DEN": ("DEN",), "CON": ("CON",), "OPF": ("OPF",),
    "MSF": ("MSF",), "LEND": ("ELMS", "LP"), "CBDC": ("ELMS",),
}


def defaults() -> dict[str, Any]:
    home = Path.home()
    return {
        "home": str(home),
        "state_dir": str(home / ".local" / "state" / "vm-health-monitor"),
        "report": str(home / "grok-handover" / "dependabot-watch.md"),
        "legacy_state": str(home / "grok-handover" / "state" / "el-health-state.json"),
        "telegram_env": "/etc/agent-host/telegram.env",
        "gh_token": "/opt/agent-host/bin/gh-app-token.sh",
        "org": "COPUR",
        "github_api": "https://api.github.com",
        "telegram_api": "https://api.telegram.org",
        "temporal_target": "127.0.0.1:7233",
        "temporal_namespace": "agentops",
        "temporal_ui": "http://127.0.0.1:8233",
        "runtime_python": "/opt/agent-host/chief-orch-runtime/.venv/bin/python",
        "runtime": "/opt/agent-host/chief-orch-runtime",
        "root": "/",
        "disk_min": 10 * 1024 ** 3,
        "disk_cleanup_enabled": True,
        "den_runner": "copur-runner-den",
        "den_cache_max": 3 * 1024 ** 3,
        "temp_root": "/tmp",
    }


def cmd(args: list[str], timeout: float = 30, input: str | None = None,
        env: dict[str, str] | None = None, check: bool = True) -> str:
    p = subprocess.run(args, capture_output=True, text=True, errors="replace",
                       timeout=timeout, input=input, env=env)
    if check and p.returncode:
        raise RuntimeError(f"{Path(args[0]).name} exited {p.returncode}")
    return p.stdout


def user_ctl(cfg: dict, *args: str) -> list[str]:
    uid = Path(cfg["home"]).stat().st_uid
    return ["env", f"XDG_RUNTIME_DIR=/run/user/{uid}",
            f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
            "systemctl", "--user", *args]


def sql(query: str, db: str) -> list[list[str]]:
    out = cmd(["docker", "exec", "-i", "ah-postgres", "psql", "-X", "-q", "-v",
               "ON_ERROR_STOP=1", "-U", "kaneo", "-d", db, "-At", "-F", "\t"],
              input="BEGIN READ ONLY;\n" + query + ";\nCOMMIT;\n")
    return [line.split("\t") for line in out.splitlines()
            if line.strip() and line.strip() not in ("BEGIN", "COMMIT", "ROLLBACK")]


def timestamp(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dt.datetime):
        return value.timestamp()
    try:
        d = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.timestamp()
    except ValueError:
        return 0.0


def read_env_file(path: str) -> dict[str, str]:
    p = Path(path)
    if not p.exists():
        return {}
    out = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def sanitize(text: str, cfg: dict | None = None) -> str:
    """Remove secrets, links, filesystem paths and personal identifiers before delivery."""
    text = str(text)
    text = re.sub(r"https?://\S+", "[bağlantı]", text)
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[gizli]", text)
    text = re.sub(r"(?:github_pat_|gh[pousr]_|cio_|cgw_)[A-Za-z0-9_]+", "***", text)
    text = re.sub(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b", "***", text)
    text = re.sub(r"(?i)\b(bearer\s+)\S+", "***", text)
    text = re.sub(r"(?i)\b(password|passwd|secret|token|api_key)\s*[=:]\s*\S+", "***", text)
    text = re.sub(r"(?<![\w])(?:~|\.{1,2})?/[^\s;,()]*", "[yol]", text)
    text = re.sub(r"[A-Za-z]:\\[^\s]+", "[yol]", text)
    names: set[str] = set()
    with contextlib.suppress(Exception):
        u = pwd.getpwuid(os.getuid())
        names.add(u.pw_name)
        for part in re.split(r"[\s,._-]+", u.pw_name + " " + u.pw_gecos):
            if len(part) >= 3 and part.lower() not in ("guest", "user", "root"):
                names.add(part)
    if cfg:
        with contextlib.suppress(Exception):
            e = read_env_file(cfg["telegram_env"])
            for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_CHAT_ID", "TELEGRAM_CHAT_ID"):
                if e.get(k):
                    text = text.replace(e[k], "[gizli]")
    # Additional private words can be supplied by the local installation.
    if cfg:
        names.update(str(x) for x in cfg.get("private_words", []) if x)
    for n in sorted(names, key=len, reverse=True):
        text = re.sub(r"(?i)(?<!\w)" + re.escape(n) + r"(?!\w)", "[gizli]", text)
    return text


def _telegram_send_module():
    """Shared sender (DNS fallback + failure accounting), as package or sibling file."""
    try:
        from . import telegram_send as ts  # package import
        return ts
    except ImportError:
        import importlib.util

        path = Path(__file__).resolve().with_name("telegram_send.py")
        spec = importlib.util.spec_from_file_location("telegram_send", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod


def send_telegram(cfg: dict, text: str) -> dict:
    """Use the orchestrator's existing Telegram credentials and owner chat.

    Delivery goes through the shared sender: system DNS first, public-DNS fallback
    (1.1.1.1/8.8.8.8, pinned IP, correct SNI and Host) with backoff. Consecutive
    failures are counted in the monitor state dir; after 2 an alert goes out
    through the fallback path.
    """
    e = read_env_file(cfg["telegram_env"])
    token = e.get("TELEGRAM_BOT_TOKEN", "")
    chat = e.get("TELEGRAM_ALLOWED_CHAT_ID") or e.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        raise RuntimeError("telegram configuration missing")
    ts = _telegram_send_module()
    res = ts.deliver(token, chat, sanitize(text, cfg), state_dir=cfg["state_dir"], source="health-monitor")
    if not res.get("ok"):
        raise RuntimeError(f"telegram delivery failed ({res.get('error')})")
    return {"message_id": res.get("message_id"),
            "sent_at": dt.datetime.now().astimezone().isoformat(timespec="seconds")}


class Report:
    def __init__(self) -> None:
        self.issues: dict[str, dict[str, str]] = {}
        self.checked: set[str] = set()
        self.hold: set[str] = set()
        self.superseded: set[str] = set()

    def add(self, group: str, key: str, text: str, repeat: bool = False,
            recovery: str = "") -> None:
        self.issues[key] = {"group": group, "text": text,
                            "repeat": "1" if repeat else "", "recovery": recovery or text}


def render(items: list[str], recovery: bool = False, test: bool = False) -> str:
    prefix = "[TEST] " if test else ""
    if recovery:
        head = f"{prefix}İzleme: {len(items)} sorun düzeldi."
    else:
        head = f"{prefix}İzleme: {len(items)} yeni sorun tespit edildi."
    lines = ["", ""]
    shown = 0
    for item in items:
        item = " ".join(item.split())[:220]
        placed = False
        for i in range(2):
            sep = "; " if lines[i] else ""
            if len(lines[i]) + len(sep) + len(item) <= 480:
                lines[i] += sep + item
                placed = True
                shown += 1
                break
        if not placed:
            break
    if shown < len(items):
        lines[1] += ("; " if lines[1] else "") + f"ve {len(items) - shown} sorun daha"
    return "\n".join([head] + [line for line in lines if line])


@contextlib.contextmanager
def locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("invalid monitoring state")
    return data


def save_state(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def notify(state: dict, report: Report, send: Callable[[str], dict],
           test: bool = False) -> dict:
    """Send only transitions. Keep failed deliveries for the next run."""
    active = state.setdefault("active", {})
    pending = state.setdefault("pending", {})
    for key in report.superseded:
        if key not in report.issues:
            pending.pop(key, None)
    new: dict[str, dict] = {}
    for key, issue in report.issues.items():
        if key not in active or issue.get("repeat") or key in pending:
            new[key] = issue
    # Transient events whose delivery failed must still be delivered.
    for key, issue in pending.items():
        if key not in new:
            new[key] = issue
    cleared: dict[str, dict] = {}
    for key, issue in active.items():
        if key in report.issues or key in report.hold:
            continue
        if issue.get("group") in report.checked:
            cleared[key] = issue

    messages = []
    failed = False
    if new:
        msg = render([i["text"] for i in new.values()], test=test)
        try:
            receipt = send(msg)
            messages.append({"kind": "alert", "text": msg, **(receipt or {})})
            for key, issue in new.items():
                active[key] = {k: v for k, v in issue.items() if k != "repeat"}
                pending.pop(key, None)
        except Exception:
            failed = True
            pending.update(new)
    if cleared:
        msg = render([i.get("recovery") or i["text"] for i in cleared.values()],
                     recovery=True, test=test)
        try:
            receipt = send(msg)
            messages.append({"kind": "recovery", "text": msg, **(receipt or {})})
            for key in cleared:
                active.pop(key, None)
        except Exception:
            failed = True
    return {"messages": messages, "delivery_failed": failed,
            "active": sorted(active)}


# --------------------------------------------------------------------------- units
def _listed_units(output: str) -> dict[str, str]:
    out = {}
    for line in output.splitlines():
        parts = line.strip().lstrip("●").strip().split()
        if parts:
            out[parts[0]] = parts[1] if len(parts) > 1 and ".service" not in parts[1] else ""
            # list-units: UNIT LOAD ACTIVE SUB DESCRIPTION
            if len(parts) >= 3 and parts[1] in ("loaded", "not-found", "masked", "error"):
                out[parts[0]] = parts[2]
    return out


def properties(base: list[str], unit: str, *props: str) -> dict[str, str]:
    out = cmd(base + ["show", unit, "--no-pager", "-p", ",".join(props)])
    result = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            result[k] = v
    return result


def unit_name(name: str) -> str:
    return name.removesuffix(".service")


def check_worker_units(cfg: dict, r: Report) -> None:
    base = ["systemctl"]
    for u in WORKERS:
        p = properties(base, u, "ActiveState")
        if p.get("ActiveState") != "active":
            r.add("workers", "unit:" + u, f"{unit_name(u)} çalışmıyor",
                  recovery=f"{unit_name(u)} yeniden çalışıyor")
    r.checked.add("workers")


def _completed_oneoff(p: dict[str, str], now: float) -> bool:
    if p.get("Transient") != "yes" and p.get("LoadState") != "not-found":
        return False
    if p.get("LoadState") == "not-found":
        return True
    cal = p.get("TimersCalendar", "")
    m = re.search(r"OnCalendar=(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})(?:\s+([^; }]+))?", cal)
    if not m:
        return False
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(m.group(3)) if m.group(3) else dt.datetime.now().astimezone().tzinfo
        when = dt.datetime.fromisoformat(m.group(1) + "T" + m.group(2)).replace(tzinfo=tz)
        return when.timestamp() <= now
    except Exception:
        return False


def check_units(cfg: dict, state: dict, r: Report, now: float) -> None:
    check_worker_units(cfg, r)
    known = state.setdefault("known_units", {})
    for scope in ("system", "user"):
        base = ["systemctl"] if scope == "system" else user_ctl(cfg)
        listed = _listed_units(cmd(base + ["list-units", "--all", "--plain", "--no-legend",
                                           "--no-pager", "--type=service,timer,socket"]))
        # systemctl exits with 1 when a pattern matches no unit files.
        files = cmd(base + ["list-unit-files", "--no-legend", "--no-pager",
                            "chief-orch*", "nightly-ml*"], check=False)
        wanted: set[str] = set()
        if scope == "system":
            wanted.update({"chief-orch-web.service", "dependabot-watch.timer",
                           "nightly-ml-training.timer", WATCHDOG_TIMER})
        else:
            wanted.add("docker-mcp-gateway.service")
        for u in listed:
            if u.startswith("chief-orch") or (u.startswith("nightly-ml") and u.endswith(".timer")):
                wanted.add(u)
        for line in files.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            u, enabled = parts[0], parts[1]
            if u.endswith("@.service") or u.endswith("@.timer"):
                continue
            if (u.startswith("chief-orch") or (u.startswith("nightly-ml") and u.endswith(".timer"))) \
                    and enabled in ("enabled", "enabled-runtime", "transient"):
                wanted.add(u)
        previous = set(known.get(scope, []))
        wanted.update(previous)
        remember = set()
        for u in sorted(wanted):
            if scope == "system" and u in WORKERS:
                remember.add(u)
                continue
            p = properties(base, u, "LoadState", "ActiveState", "SubState", "Type", "Result",
                           "Transient", "TimersCalendar", "LastTriggerUSec")
            active = p.get("ActiveState", "")
            oneoff = u.startswith("nightly-ml") and ("oneoff" in u or p.get("Transient") == "yes")
            if oneoff and active != "active":
                if _completed_oneoff(p, now) or p.get("SubState") == "elapsed":
                    continue
            if p.get("LoadState") == "not-found" and u in previous and not oneoff:
                # Forget extra units that were intentionally uninstalled.
                required = u in ("chief-orch-web.service", "dependabot-watch.timer",
                                 "nightly-ml-training.timer", "docker-mcp-gateway.service", WATCHDOG_TIMER)
                if not required:
                    continue
            ok = active == "active"
            if p.get("Type") == "oneshot" and u.endswith(".service"):
                ok = active in ("active", "activating") or (
                    active == "inactive" and p.get("Result", "success") in ("success", ""))
            remember.add(u)
            if not ok:
                key = ("user-unit:" if scope == "user" else "unit:") + u
                r.add("units", key, f"{unit_name(u)} çalışmıyor",
                      recovery=f"{unit_name(u)} yeniden çalışıyor")
        known[scope] = sorted(remember)
    r.checked.add("units")


def docker_containers() -> dict[str, dict]:
    out = cmd(["docker", "ps", "-a", "--format", "{{.Names}}"])
    names = set(out.split())
    present = [c for c in CONTAINERS if c in names]
    result: dict[str, dict] = {}
    if present:
        data = json.loads(cmd(["docker", "inspect", *present]))
        for d in data:
            result[d["Name"].lstrip("/")] = {
                "status": d.get("State", {}).get("Status"),
                "restarts": int(d.get("RestartCount") or 0),
                "id": d.get("Id", ""),
            }
    return result


def check_containers(r: Report, data: dict[str, dict], names=CONTAINERS) -> None:
    for c in names:
        status = data.get(c, {}).get("status", "missing")
        if status != "running":
            group = "core-containers" if c in ("ah-temporal", "ah-postgres") else "containers"
            r.add(group, "container:" + c, f"{c} konteyneri çalışmıyor",
                  recovery=f"{c} konteyneri yeniden çalışıyor")
    r.checked.add("core-containers")
    if tuple(names) == CONTAINERS:
        r.checked.add("containers")


def check_postgres(r: Report) -> None:
    try:
        cmd(["docker", "exec", "ah-postgres", "pg_isready", "-q"], timeout=10)
    except Exception:
        r.add("postgres", "postgres", "PostgreSQL yanıt vermiyor",
              recovery="PostgreSQL yeniden yanıt veriyor")
    r.checked.add("postgres")


def check_disk(cfg: dict, r: Report) -> None:
    s = os.statvfs(cfg["root"])
    free = s.f_bavail * s.f_frsize
    if free < cfg["disk_min"]:
        r.add("disk", "disk", f"Kök diskte {free / 1024 ** 3:.1f} GiB boş alan kaldı; 10 GiB sınırının altında",
              recovery="Kök diskte yeniden en az 10 GiB boş alan var")
    r.checked.add("disk")

# --------------------------------------------------------------------------- journal
TIME_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?")


def relevant_log_unit(d: dict) -> str:
    unit = str(d.get("UNIT") or d.get("USER_UNIT") or d.get("_SYSTEMD_UNIT") or "")
    if d.get("_SYSTEMD_USER_UNIT"):
        unit = str(d["_SYSTEMD_USER_UNIT"])
    ident = str(d.get("SYSLOG_IDENTIFIER") or d.get("_COMM") or "")
    if unit.startswith(("chief-orch", "nightly-ml", "dependabot-watch", "docker-mcp-gateway")):
        return unit
    if ident == "agy" or str(d.get("_COMM") or "") == "agy":
        return "agy"
    return ""


def log_categories(message: str, unit: str = "") -> set[str]:
    m = TIME_RE.sub("", message)
    low = m.lower()
    out: set[str] = set()
    code429 = re.search(r"(?<![\w./,:+-])429(?![\w./,+-])", m)
    errorish = bool(re.search(r"error|warn|fail|exception|denied|unauthor|forbidden|http|status|api|code", low))
    quota = re.search(r"quota|resource[_ -]exhausted|too many requests|rate[ _-]?limit(?:ed|\s+exceeded)?", low)
    if (quota or (code429 and errorish)) and (
            "agy" in low or "gemini" in low or "antigravity" in low or unit == "agy"
            or unit.startswith("chief-orch-worker@")):
        if not re.search(r"\binfo\b", low) or re.search(r"exceed|exhaust|error|fail|429", low):
            out.add("quota")
    if "please sign in" in low:
        out.add("signin")
    for code in ("401", "403"):
        explicit = re.search(
            rf"""(?i)(?:http(?:/\d(?:\.\d)?)?|status(?:_code)?|error(?:_code)?|api|code|response)[\s"':=(\[]*{code}(?!\d)""", m)
        textual = re.search(rf"(?<!\d){code}\s*[: -]?\s*(?:unauthori[sz]ed|forbidden|client error)", m, re.I)
        bare = re.search(rf"(?<![\w./,:+-]){code}(?![\w./,+-])", m)
        severe = re.search(r"\b(error|warning|warn|critical|fatal)\b|exception|traceback|failed", low)
        if explicit or textual or (bare and severe):
            out.add("auth" + code)
    if re.search(r"(?:activity|workflow)[^\n]{0,300}(?:is )?not registered|unregistered[ _-]+activity|"
                 r"activity[ _-]+(?:type[ _-]+)?(?:not[ _-]+registered|unregistered)|"
                 r"no such activity|unknown activity", m, re.I):
        out.add("unregistered")
    return out


# --------------------------------------------------------------------------- planned deploys
DEPLOY_MAX_SECONDS = 15 * 60


def deploy_windows(cfg: dict) -> list[dict]:
    p = Path(cfg["state_dir"]) / "deploy-windows.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        windows = data.get("windows", [])
        return [w for w in windows if isinstance(w, dict) and isinstance(w.get("start"), (int, float))]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, AttributeError):
        # An unreadable marker must not hide failures.
        return []


def begin_deploy(cfg: dict, units: list[str], revision: str = "", now: float | None = None) -> str:
    validate_deploy_units(units)
    now = time.time() if now is None else now
    d = Path(cfg["state_dir"])
    with locked(d / "deploy-windows.lock"):
        windows = deploy_windows(cfg)
        ident = uuid.uuid4().hex
        windows.append({"id": ident, "start": now, "end": None, "units": sorted(units),
                        "revision": revision, "success": False})
        save_state(d / "deploy-windows.json", {"windows": windows[-100:]})
    return ident


def end_deploy(cfg: dict, ident: str, success: bool, now: float | None = None) -> None:
    now = time.time() if now is None else now
    d = Path(cfg["state_dir"])
    with locked(d / "deploy-windows.lock"):
        windows = deploy_windows(cfg)
        for w in windows:
            if w.get("id") == ident:
                w["end"] = now
                w["success"] = bool(success)
                save_state(d / "deploy-windows.json", {"windows": windows})
                return
    raise RuntimeError("deployment marker not found")


def validate_deploy_units(units: list[str]) -> None:
    if not units:
        raise ValueError("no deployment units")
    for u in units:
        if not re.fullmatch(r"chief-orch[A-Za-z0-9_.@-]*\.service", u) or "telegram-bridge" in u:
            raise ValueError("deployment may restart only chief-orch services")


def in_deploy(windows: list[dict], unit: str, ts: float) -> bool:
    for w in windows:
        start = float(w["start"])
        end = w.get("end")
        stop = min(float(end) if end is not None else start + DEPLOY_MAX_SECONDS,
                   start + DEPLOY_MAX_SECONDS)
        if unit in w.get("units", []) and start <= ts <= stop:
            return True
    return False


def last_deploy(windows: list[dict]) -> dict[str, float]:
    """Latest successful deployment completion for each deployed unit."""
    result: dict[str, float] = {}
    for w in windows:
        if w.get("success") and w.get("end") is not None:
            for u in w.get("units", []):
                result[u] = max(result.get(u, 0.0), float(w["end"]))
    return result


def analyze_journal(entries: list[dict], windows: list[dict] | None = None) -> dict[str, int]:
    counts: dict[str, int] = {}
    starts: dict[str, int] = {}
    crashes: dict[str, int] = {}
    scheduled: dict[str, int] = {}
    windows = windows or []
    deployed = last_deploy(windows)

    def inc(d: dict, k: str) -> None:
        d[k] = d.get(k, 0) + 1

    for d in entries:
        unit = relevant_log_unit(d)
        if not unit:
            continue
        msg = d.get("MESSAGE", "")
        if isinstance(msg, list):
            with contextlib.suppress(Exception):
                msg = bytes(msg).decode("utf-8", "replace")
        if not isinstance(msg, str):
            continue
        ts = int(d.get("__REALTIME_TIMESTAMP") or 0) / 1_000_000
        for c in log_categories(msg, unit):
            if c == "unregistered" and ts and ts < deployed.get(unit, 0.0):
                continue
            inc(counts, c)
        if unit.startswith(("chief-orch", "docker-mcp-gateway")):
            planned = in_deploy(windows, unit, ts)
            if msg.startswith("Started "):
                if not planned:
                    inc(starts, unit)
            elif "Main process exited" in msg and (
                    "FAILURE" in msg or "code=killed" in msg or "code=dumped" in msg):
                graceful = planned and "FAILURE" not in msg and "code=killed" in msg and (
                    "status=15/TERM" in msg or "status=2/INT" in msg)
                if not graceful:
                    inc(crashes, unit)
            elif "Scheduled restart job" in msg:
                inc(scheduled, unit)
    for u in set(starts) | set(crashes) | set(scheduled):
        n = max(starts.get(u, 0), crashes.get(u, 0), scheduled.get(u, 0))
        if n >= 2:
            counts["restart:" + u] = n
    return counts


LOG_TEXT = {
    "quota": "agy kota veya 429 istek sınırı hatası",
    "signin": "agy oturum açma uyarısı",
    "auth401": "401 yetkilendirme hatası",
    "auth403": "403 erişim hatası",
    "unregistered": "kayıtlı olmayan aktivite hatası",
}


def check_journal(cfg: dict, state: dict, r: Report, now: float) -> None:
    since = float(state.get("journal_since") or (now - INTERVAL))
    out = cmd(["journalctl", "--no-pager", "-o", "json",
               "--output-fields=MESSAGE,_SYSTEMD_UNIT,_SYSTEMD_USER_UNIT,UNIT,USER_UNIT,SYSLOG_IDENTIFIER,_COMM",
               f"--since=@{since:.6f}", f"--until=@{now:.6f}"], timeout=60)
    previous_boundary = set(state.get("journal_boundary", []))
    entries = []
    boundary = []
    upper = int(now * 1_000_000)
    for line in out.splitlines():
        if not line.strip():
            continue
        d = json.loads(line)
        ts = int(d.get("__REALTIME_TIMESTAMP") or 0)
        cursor = str(d.get("__CURSOR") or "")
        if cursor and cursor in previous_boundary:
            continue
        if ts > upper:
            continue
        entries.append(d)
        if ts == upper:
            boundary.append(cursor)
    windows = deploy_windows(cfg)
    counts = analyze_journal(entries, windows)
    if last_deploy(windows) and "unregistered" not in counts:
        r.superseded.add("journal:unregistered")

    containers = state.get("_containers_current")
    if containers is not None:
        docker_prev = state.get("docker_restarts", {})
        docker_now = {}
        for c, info in containers.items():
            docker_now[c] = {"id": info["id"], "restarts": info["restarts"]}
            old = docker_prev.get(c)
            if old and old.get("id") == info["id"]:
                delta = info["restarts"] - int(old.get("restarts", 0))
                if delta >= 2:
                    counts["restart:" + c] = delta
        state["docker_restarts"] = docker_now
    try:
        events = cmd(["docker", "events", f"--since={since:.6f}", f"--until={now:.6f}",
                      "--filter", "type=container", "--filter", "event=die",
                      "--format", "{{.Actor.Attributes.name}}"], timeout=20)
        died: dict[str, int] = {}
        for c in events.splitlines():
            if c in CONTAINERS:
                died[c] = died.get(c, 0) + 1
        for c, n in died.items():
            if n >= 2:
                counts["restart:" + c] = max(n, counts.get("restart:" + c, 0))
    except Exception:
        if containers is None:
            raise

    for c, n in sorted(counts.items()):
        if c.startswith("restart:"):
            u = unit_name(c.split(":", 1)[1])
            r.add("journal", "journal:" + c, f"{u} son aralıkta {n} kez yeniden başladı veya çöktü",
                  recovery=f"{u} için tekrarlanan yeniden başlatma görülmüyor")
        else:
            r.add("journal", "journal:" + c, f"Son aralıkta {n} kez {LOG_TEXT[c]}",
                  recovery=f"Son aralıkta {LOG_TEXT[c]} görülmedi")
    state["journal_since"] = upper / 1_000_000
    state["journal_boundary"] = boundary
    r.checked.add("journal")


# --------------------------------------------------------------------------- Dependabot
def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def cells(line: str) -> list[str]:
    return [c.strip().strip(chr(96)).strip() for c in line.strip().strip("|").split("|")]


def is_header(line: str) -> bool:
    return line.strip().startswith("|") and any(
        c in ("repository", "repo", "depo") for c in (x.lower() for x in cells(line)))


def parse_findings(lines: list[str]) -> list[dict]:
    findings: list[dict] = []
    header: list[str] = []
    for line in lines:
        s = line.strip()
        if s.startswith("|"):
            row = cells(s)
            low = [c.lower() for c in row]
            if is_header(s):
                header = low
                continue
            if not header or all(re.fullmatch(r"[:\-\s]*", c) for c in row):
                continue
            ri = next(i for i, c in enumerate(header) if c in ("repository", "repo", "depo"))
            if ri >= len(row):
                continue
            repo = row[ri].split("/")[-1]
            if "critical" in header or "high" in header:
                counts = {}
                for sev in ("critical", "high"):
                    if sev in header and header.index(sev) < len(row):
                        with contextlib.suppress(ValueError):
                            counts[sev] = int(row[header.index(sev)])
                findings.append({"kind": "counts", "repo": repo, "counts": counts})
            elif "severity" in header and header.index("severity") < len(row):
                sev = row[header.index("severity")].lower()
                sev = {"kritik": "critical", "yüksek": "high"}.get(sev, sev)
                if sev in SEV_TR:
                    fi = header.index("finding") if "finding" in header else -1
                    detail = row[fi] if 0 <= fi < len(row) else s
                    findings.append({"kind": "detail", "repo": repo, "severity": sev, "id": detail})
            continue
        if s.startswith(("-", "*")):
            m = re.search(r"(?i)\b(critical|high|kritik|yüksek)\b", s)
            if m:
                sev = {"kritik": "critical", "yüksek": "high"}.get(m.group(1).lower(), m.group(1).lower())
                repos = re.findall(chr(96) + r"([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)" + chr(96), s)
                repo = repos[0].split("/")[-1] if repos else "COPUR"
                findings.append({"kind": "detail", "repo": repo, "severity": sev, "id": s})
    return findings


def file_counts(findings: list[dict]) -> dict[str, dict[str, int]]:
    return {f["repo"]: {s: int(f["counts"].get(s, 0)) for s in SEV_TR}
            for f in findings if f["kind"] == "counts"}


def read_new_report(cfg: dict, dep: dict) -> tuple[list[dict], bool]:
    """Read appended bytes. The scanner can also rewrite its whole snapshot; then diff entries."""
    path = Path(cfg["report"])
    with open(path, "rb") as f:
        data = f.read()
    end = data.rfind(b"\n") + 1
    data = data[:end]
    cursor = dep.get("file")
    first = cursor is None
    current = data.decode("utf-8", "replace").splitlines()
    findings: list[dict] = []
    if cursor is not None:
        off = int(cursor.get("offset", 0))
        if len(data) >= off and sha(data[:off]) == cursor.get("prefix"):
            appended = data[off:].decode("utf-8", "replace").splitlines()
            if appended:
                prior = data[:off].decode("utf-8", "replace").splitlines()
                context = next(([line] for line in reversed(prior) if is_header(line)), [])
                findings = parse_findings(context + appended)
        else:
            old = set(cursor.get("lines", []))
            selected = [line for line in current if is_header(line) or line not in old]
            findings = parse_findings(selected)
    dep["file"] = {
        "offset": len(data), "prefix": sha(data), "inode": path.stat().st_ino,
        "lines": [line for line in current if line.strip().startswith(("|", "-", "*"))],
    }
    return findings, first


class GitHub:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.token = cmd([cfg["gh_token"]], timeout=45).strip()
        if not self.token:
            raise RuntimeError("GitHub token unavailable")

    def pages(self, path: str, field: str | None = None):
        url = self.cfg["github_api"] + path
        while url:
            if urllib.parse.urlsplit(url).netloc != urllib.parse.urlsplit(self.cfg["github_api"]).netloc:
                raise RuntimeError("unexpected GitHub pagination host")
            req = urllib.request.Request(url, headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "vm-health-monitor",
            })
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                link = resp.headers.get("Link", "") or ""
            yield from (data[field] if field else data)
            m = re.search(r'<([^>]+)>\s*;\s*rel="next"', link)
            url = m.group(1) if m else ""


def fetch_live_dependabot(cfg: dict) -> tuple[dict, dict]:
    gh = GitHub(cfg)
    org = cfg["org"]
    repos = []
    for repo in gh.pages("/installation/repositories?per_page=100", "repositories"):
        owner = str((repo.get("owner") or {}).get("login") or "")
        if owner.lower() == org.lower() and not repo.get("archived"):
            repos.append(repo["name"])
    if not repos:
        raise RuntimeError("no organization repositories visible")

    def one(repo: str):
        try:
            counts = {"critical": 0, "high": 0}
            ids = {}
            path = (f"/repos/{urllib.parse.quote(org)}/{urllib.parse.quote(repo)}/dependabot/alerts"
                    "?state=open&severity=critical,high&per_page=100")
            for a in gh.pages(path):
                sev = str((a.get("security_vulnerability") or {}).get("severity")
                          or (a.get("security_advisory") or {}).get("severity") or "").lower()
                if sev in counts:
                    counts[sev] += 1
                    ids[str(a.get("number"))] = sev
            return repo, {"counts": counts, "ids": ids}, None
        except urllib.error.HTTPError as e:
            body = ""
            with contextlib.suppress(Exception):
                body = e.read(2000).decode("utf-8", "replace").lower()
            if e.code == 404 or (e.code == 403 and "disabled" in body):
                return repo, None, "disabled"
            return repo, None, f"http-{e.code}"
        except Exception as e:
            return repo, None, type(e).__name__

    live, errors = {}, {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for repo, data, err in ex.map(one, sorted(repos)):
            if err:
                errors[repo] = err
            else:
                live[repo] = data
    return live, errors


def check_dependabot(cfg: dict, state: dict, r: Report) -> None:
    dep = state.setdefault("dependabot", {})
    if not dep.get("initialized"):
        with contextlib.suppress(Exception):
            legacy = json.loads(Path(cfg["legacy_state"]).read_text(encoding="utf-8"))
            if legacy.get("dependabot_baseline_established"):
                migrated = {repo: {s: int(v.get(s, 0)) for s in SEV_TR}
                            for repo, v in (legacy.get("dependabot_counts") or {}).items()}
                dep["live"] = {repo: {"counts": v, "ids": None} for repo, v in migrated.items()}
                dep["file_counts"] = copy.deepcopy(migrated)
                dep["legacy"] = True
        dep["initialized"] = True

    file_ok = True
    file_first = False
    file_new: list[dict] = []
    current_file: dict = {}
    try:
        file_new, file_first = read_new_report(cfg, dep)
        current_file = file_counts(parse_findings(
            Path(cfg["report"]).read_text(encoding="utf-8").splitlines()))
    except Exception:
        file_ok = False
        r.add("check", "check:dependabot-file", "Dependabot tarama raporu okunamadı",
              recovery="Dependabot tarama raporu yeniden okunabiliyor")

    live_ok = True
    live: dict = {}
    errors: dict = {}
    try:
        live, errors = fetch_live_dependabot(cfg)
    except Exception:
        live_ok = False

    previous = copy.deepcopy(dep.get("live", {}))
    incidents = dep.setdefault("incidents", {})
    new_events: dict[str, str] = {}

    def event(repo: str, sev: str, text: str, prior: int, ids=()) -> None:
        key = f"dependabot:{repo}:{sev}"
        inc = incidents.setdefault(key, {"baseline": prior, "ids": []})
        inc["ids"] = sorted(set(inc["ids"]) | {str(i) for i in ids})
        inc["text"] = text
        new_events[key] = text

    if live_ok:
        first_live = "live" not in dep
        for repo, data in live.items():
            prev = previous.get(repo)
            if prev is None:
                prev = {"counts": dict(data["counts"]) if first_live else {"critical": 0, "high": 0},
                        "ids": dict(data["ids"]) if first_live else {}}
            if first_live:
                continue
            for sev in SEV_TR:
                cur = data["counts"][sev]
                old = int(prev["counts"].get(sev, 0))
                old_ids = prev.get("ids")
                fresh = [] if old_ids is None else [
                    i for i, s in data["ids"].items() if s == sev and old_ids.get(i) != sev]
                if cur > old or fresh:
                    text = (f"{repo} {SEV_TR[sev]} +{cur - old} (şimdi {cur})" if cur > old
                            else f"{repo} {len(fresh)} yeni {SEV_TR[sev]} Dependabot bulgusu (açık {cur})")
                    event(repo, sev, text, old, fresh)
        merged = dict(dep.get("live", {}))
        merged.update(live)
        dep["live"] = merged
        bad = [repo for repo, e in errors.items() if e != "disabled"]
        if bad:
            r.add("check", "check:dependabot-partial",
                  f"{len(bad)} depoda GitHub Dependabot verileri okunamadı",
                  recovery="GitHub Dependabot verileri yeniden okunabiliyor")
    else:
        r.add("check", "check:dependabot-live", "GitHub üzerinden canlı Dependabot kontrolü yapılamadı",
              recovery="GitHub üzerinden canlı Dependabot kontrolü yeniden çalışıyor")

    if file_ok:
        old_file = dep.get("file_counts", {})
        legacy_start = file_first and dep.get("legacy", False)
        if not file_first or legacy_start:
            candidates = current_file if legacy_start else file_counts(file_new)
            for repo, counts in candidates.items():
                for sev in SEV_TR:
                    cur = counts.get(sev, 0)
                    old = int(old_file.get(repo, {}).get(sev, 0))
                    key = f"dependabot:{repo}:{sev}"
                    if cur <= old or key in new_events:
                        continue
                    # A six-hour snapshot may lag behind the live API.
                    if live_ok and repo in live:
                        seen = int(previous.get(repo, {}).get("counts", {}).get(sev, 0))
                        if seen >= cur or key in incidents:
                            continue
                    event(repo, sev, f"{repo} tarama raporunda {SEV_TR[sev]} +{cur - old} (şimdi {cur})", old)
            for f in file_new:
                if f["kind"] == "detail" and f"dependabot:{f['repo']}:{f['severity']}" not in new_events:
                    repo, sev = f["repo"], f["severity"]
                    # Record detailed findings as an incident that clears when the report
                    # no longer contains that entry.
                    key = f"dependabot:{repo}:{sev}"
                    if key not in incidents:
                        event(repo, sev, f"{repo} tarama raporunda yeni {SEV_TR[sev]} Dependabot bulgusu",
                              int(live.get(repo, {}).get("counts", {}).get(sev, 0)))
                        incidents[key]["detail"] = f["id"]
                    else:
                        event(repo, sev, f"{repo} tarama raporunda yeni {SEV_TR[sev]} Dependabot bulgusu", 0)
        dep["file_counts"] = current_file
        dep.pop("legacy", None)

    for key, inc in list(incidents.items()):
        _, repo, sev = key.split(":", 2)
        recovery = f"{repo} {SEV_TR[sev]} Dependabot durumu düzeldi"
        if key in new_events:
            r.add("dependabot", key, new_events[key], repeat=True, recovery=recovery)
            continue
        if live_ok and repo in live:
            data = live[repo]
            count = data["counts"][sev]
            remaining = [i for i in inc.get("ids", []) if data["ids"].get(i) == sev]
            resolved = count <= int(inc["baseline"]) and not remaining
            if inc.get("detail"):
                raw = "\n".join(dep.get("file", {}).get("lines", []))
                detail = inc["detail"]
                resolved = file_ok and detail not in raw and detail not in raw.replace(chr(96), "")
            if count == 0:
                resolved = True
        elif live_ok and repo not in errors:
            resolved = True  # archived or removed
        else:
            resolved = False
            r.hold.add(key)
        if resolved:
            incidents.pop(key, None)
        else:
            r.add("dependabot", key, inc.get("text", f"{repo} Dependabot bulgusu"), recovery=recovery)
    r.checked.add("dependabot")

# --------------------------------------------------------------------------- Temporal
async def temporal_client(cfg: dict):
    from temporalio.client import Client
    return await asyncio.wait_for(
        Client.connect(cfg["temporal_target"], namespace=cfg["temporal_namespace"]), timeout=10)


def watchdog_temporal_health(cfg: dict) -> bool:
    """gRPC SERVING check; tolerate a broken orchestrator environment by using the UI API route."""
    probe = (
        "import asyncio,sys\n"
        "from temporalio.client import Client\n"
        "async def m():\n"
        " c=await asyncio.wait_for(Client.connect(sys.argv[1],namespace=sys.argv[2]),8)\n"
        " return await asyncio.wait_for(c.service_client.check_health(),8)\n"
        "sys.exit(0 if asyncio.run(m()) else 1)\n"
    )
    try:
        import temporalio.client  # noqa: F401
        python = sys.executable
    except ImportError:
        python = cfg["runtime_python"]
    try:
        cmd([python, "-I", "-c", probe, cfg["temporal_target"], cfg["temporal_namespace"]], timeout=22)
        return True
    except Exception:
        # The UI forwards namespace requests to the Temporal frontend. This fallback is
        # only for an unavailable Python runtime, never for a confirmed unhealthy server.
        if not Path(python).exists():
            try:
                url = cfg["temporal_ui"] + "/api/v1/namespaces/" + cfg["temporal_namespace"]
                with urllib.request.urlopen(url, timeout=8) as resp:
                    return resp.status == 200
            except Exception:
                return False
        return False


def sa(w: Any, name: str) -> str:
    v = (getattr(w, "search_attributes", None) or {}).get(name)
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    return "" if v is None else str(v)


def number(v: Any) -> int:
    if isinstance(v, (list, tuple, dict)):
        return len(v)
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def chief_activity(cfg: dict) -> dict[str, float]:
    latest: dict[str, float] = {}
    rows = sql(
        "select upper(family), extract(epoch from max(dispatched_at)) "
        "from agent_economics.routing_ledger l "
        "where status in ('dispatched','ok') "
        "and not exists (select 1 from agent_economics.ledger_exclusions x "
        "where x.source_table = 'routing_ledger' and x.row_id = l.id) group by upper(family)", "agent_economics")
    for fam, ts in rows:
        latest[fam] = timestamp(float(ts)) if ts else 0.0
    p = Path(cfg["runtime"]) / "var" / "vm_dispatch" / "idempotency.json"
    if cfg.get("vm_dispatch_state"):
        p = Path(cfg["vm_dispatch_state"])
    if p.exists():
        data = json.loads(p.read_text(encoding="utf-8"))
        for v in data.values():
            if not isinstance(v, dict):
                continue
            if str(v.get("status", "")).lower() not in ("ok", "done", "dispatched", "running", "completed"):
                continue
            if str(v.get("idempotent_replay", "")).lower() == "true":
                continue
            fam = str(v.get("family") or "").upper()
            ts = timestamp(v.get("timestamp_tsi") or v.get("dispatched_at"))
            if fam and ts > latest.get(fam, 0):
                latest[fam] = ts
    return latest


def kaneo_backlog() -> dict[str, int]:
    rows = sql(
        "select upper(p.slug), count(*) from task t join project p on p.id=t.project_id "
        "where t.status in ('to-do','planned') group by upper(p.slug)", "kaneo")
    projects = {p: int(n) for p, n in rows}
    out: dict[str, int] = {}
    for fam, ps in KANEO_PROJECTS.items():
        out[fam] = sum(projects.get(p, 0) for p in ps)
    cbdc = sql(
        "select count(*) from task t join project p on p.id=t.project_id "
        "where t.status in ('to-do','planned') and "
        "(upper(p.slug)='CBDC' or t.title ilike '%CBDC%')", "kaneo")
    if cbdc:
        out["CBDC"] = int(cbdc[0][0])
    # Architecture families analyze the backlog of their corresponding domain.
    plt = sql(
        "select count(*) from task t join project p on p.id=t.project_id "
        "where t.status in ('to-do','planned') and upper(p.slug)='PLT'", "kaneo")
    out["PLT-BA"] = int(plt[0][0]) if plt else 0
    bdat = sql(
        "select count(*) from task t join project p on p.id=t.project_id "
        "where t.status in ('to-do','planned') and "
        "(upper(p.slug) in ('BDAT','DEC','AGAP','DOM') or t.title ilike '%BDAT%')", "kaneo")
    out["BDAT-BA"] = int(bdat[0][0]) if bdat else 0
    return out


def approved_backlog(families: list[str], boards: dict[str, dict]) -> dict[str, bool]:
    """Read-only lookup of approved orders that the feed has not dispatched."""
    if not __package__:
        return {}
    from . import chief_feed as cf
    from . import config as config_mod
    e = config_mod.chief_feed_env()
    ledger = cf.DurableFeedLedger(e["ledger_path"])
    vm = (config_mod.cfg().get("vm_dispatch") or {})
    seen = set(ledger.seen_attempt_keys()) | set(ledger.skipped_unscored_attempt_keys())
    cards = set(ledger.seen_card_keys())
    if vm.get("state_file"):
        p = Path(os.path.expanduser(str(vm["state_file"])))
        if p.exists():
            store = json.loads(p.read_text(encoding="utf-8"))
            seen.update(str(k) for k in store)
            for v in store.values():
                if isinstance(v, dict) and v.get("card_key"):
                    cards.add(str(v["card_key"]).upper())
    out = {}
    for f in families:
        b = boards.get(f) or {}
        bc, ba = board_seen(b)
        nxt = cf.find_next_approved_order_for_family(
            f, orders_dir=e["orders_dir"], approvals_path=e["approvals_path"],
            hold_dir=e["hold_dir"], seen_attempt_keys=seen | ba, seen_card_keys=cards | bc)
        out[f] = nxt is not None
    return out


def board_seen(board: dict) -> tuple[set[str], set[str]]:
    cards: set[str] = set()
    attempts: set[str] = set()
    for field in ("vm_dispatches", "queued"):
        values = board.get(field) or []
        if not isinstance(values, list):
            continue
        for d in values:
            if isinstance(d, dict):
                if d.get("card_key"):
                    cards.add(str(d["card_key"]).upper())
                if d.get("attempt_key"):
                    attempts.add(str(d["attempt_key"]))
    return cards, attempts


async def collect_temporal(cfg: dict) -> dict:
    client = await temporal_client(cfg)
    if not await asyncio.wait_for(client.service_client.check_health(), 10):
        raise RuntimeError("Temporal not serving")
    schedules = {}
    async for s in await client.list_schedules():
        st = s.schedule.state
        recent = []
        for a in (s.info.recent_actions or []):
            ex = a.action
            if ex is not None and getattr(ex, "workflow_id", None):
                recent.append({"id": ex.workflow_id, "run": ex.first_execution_run_id,
                               "at": timestamp(a.started_at)})
        sp = s.schedule.spec
        intervals = [i.every.total_seconds() for i in (sp.intervals or [])] if sp else []
        schedules[s.id] = {
            "paused": bool(st.paused),
            "recent": recent,
            "next": bool(s.info.next_action_times),
            "interval": min(intervals) if intervals else 0,
        }
    return {"client": client, "schedules": schedules}


def feed_family(workflow_id: str) -> str:
    m = re.match(r".*/chief-feed/v\d+/(.+)-\d{4}-\d{2}-\d{2}T.*$", workflow_id)
    if m:
        return m.group(1).upper()
    m = re.match(r"chief-feed-(.+?)-\d{4}-\d{2}-\d{2}T.*$", workflow_id)
    return m.group(1).upper() if m else ""


async def collect_feeds(client: Any, families: list[str], state: dict, now: float) -> dict:
    since = dt.datetime.fromtimestamp(now - INTERVAL, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    produced = state.setdefault("feed_produced", {})
    stalled: dict[str, float] = {}
    errors: dict[str, bool] = {}
    latest_feed: dict[str, Any] = {}

    async for w in client.list_workflows(
            f"WorkflowType='ChiefFeedWorkflow' and StartTime > '{since}'"):
        fam = feed_family(w.id)
        if not fam:
            fam = str(getattr(w, "task_queue", "")).removeprefix("chief-").upper()
        branch = sa(w, "FeedBranch")
        card = sa(w, "FeedNextCard")
        at = timestamp(w.close_time or w.start_time)
        if branch == "dispatch" and card and card != "none":
            produced[fam] = max(float(produced.get(fam, 0)), at)
        if fam not in latest_feed or timestamp(w.start_time) > timestamp(latest_feed[fam].start_time):
            latest_feed[fam] = w

    async for w in client.list_workflows(
            f"WorkflowType='BaMvpIterationWorkflow' and StartTime > '{since}'"):
        if getattr(w.status, "name", "") != "COMPLETED":
            continue
        m = re.match(r"ba-mvp-(.+)-[0-9a-f]{8}$", w.id)
        if not m:
            continue
        fam = m.group(1).upper()
        at = timestamp(w.close_time)
        if at <= float(produced.get(fam, 0)):
            continue
        try:
            result = await asyncio.wait_for(client.get_workflow_handle(w.id, run_id=w.run_id).result(), 5)
        except Exception:
            continue
        if isinstance(result, dict) and result.get("status") == "submitted_to_gate_a":
            produced[fam] = max(float(produced.get(fam, 0)), at)

    async for w in client.list_workflows(
            "WorkflowType='ChiefFeedWorkflow' and ExecutionStatus='Running'"):
        fam = feed_family(w.id)
        if fam:
            age = now - timestamp(w.start_time)
            stalled[fam] = max(stalled.get(fam, 0), age)

    # The latest completed result tells whether specification work remains blocked.
    for fam, w in latest_feed.items():
        if getattr(w.status, "name", "") != "COMPLETED":
            continue
        branch = sa(w, "FeedBranch")
        if branch == "dispatch":
            continue
        try:
            result = await asyncio.wait_for(client.get_workflow_handle(w.id, run_id=w.run_id).result(), 5)
        except Exception:
            continue
        if not isinstance(result, dict):
            continue
        status = str(result.get("ba_status") or "")
        if status == "submitted_to_gate_a" or status == "cap_rework_submitted":
            produced[fam] = max(float(produced.get(fam, 0)), timestamp(w.close_time))
        if result.get("ba_error") or status in ("pending_ba_draft_exists", "ba_spec_id_unverified"):
            errors[fam] = True
    return {"produced": produced, "stalled": stalled, "errors": errors}


async def temporal_checks(cfg: dict, state: dict, r: Report, now: float) -> None:
    try:
        data = await collect_temporal(cfg)
    except Exception:
        r.add("temporal", "temporal", "Temporal sunucusu hizmet vermiyor",
              recovery="Temporal sunucusu yeniden hizmet veriyor")
        r.checked.add("temporal")
        return
    r.checked.add("temporal")
    client, schedules = data["client"], data["schedules"]
    families = list(FAMILIES)
    for sid in schedules:
        if sid.startswith("chief-feed-"):
            f = sid.removeprefix("chief-feed-").upper()
            if f not in families:
                families.append(f)

    expected = {f"chief-feed-{f.lower()}" for f in families}
    if state.get("last_main_run") or cfg.get("require_monitor_schedule"):
        expected.add(SCHEDULE_ID)
    for sid in sorted(expected - set(schedules)):
        r.add("schedules", "schedule-missing:" + sid, f"Temporal zamanlaması {sid} bulunamadı",
              recovery=f"Temporal zamanlaması {sid} yeniden mevcut")
    for sid, s in sorted(schedules.items()):
        if s["paused"]:
            r.add("schedules", "schedule-paused:" + sid, f"Temporal zamanlaması {sid} duraklatılmış",
                  recovery=f"Temporal zamanlaması {sid} yeniden etkin")
            continue
        recent = s["recent"]
        last = max((a["at"] for a in recent), default=0)
        interval = s["interval"]
        # Long-running overlaps can delay new starts; allow at least two hours.
        if recent and interval and now - last > max(INTERVAL, 3 * interval):
            r.add("schedules", "schedule-stale:" + sid,
                  f"Temporal zamanlaması {sid} {int((now - last) // 3600)} saattir çalışmıyor",
                  recovery=f"Temporal zamanlaması {sid} yeniden çalışıyor")
    r.checked.add("schedules")

    try:
        boards: dict[str, dict] = {}
        missing_chiefs: list[str] = []

        async def board(f: str):
            try:
                h = client.get_workflow_handle("chief-" + f)
                d = await asyncio.wait_for(h.describe(), 5)
                if getattr(d.status, "name", "") != "RUNNING":
                    missing_chiefs.append(f)
                    return f, {}
                b = await asyncio.wait_for(h.query("board"), 5)
                return f, b if isinstance(b, dict) else {}
            except Exception:
                missing_chiefs.append(f)
                return f, {}

        for f, b in await asyncio.gather(*(board(f) for f in families)):
            boards[f] = b

        feeds = await collect_feeds(client, families, state, now)
        activities = await asyncio.to_thread(chief_activity, cfg)
        backlog_errors = []
        try:
            kan = await asyncio.to_thread(kaneo_backlog)
        except Exception:
            kan = {}
            backlog_errors.append("kaneo")
        try:
            approved = await asyncio.to_thread(approved_backlog, families, boards)
        except Exception:
            approved = {}
            backlog_errors.append("approved")
        if len(backlog_errors) == 2:
            raise RuntimeError("backlog sources unavailable")

        observed = state.setdefault("idle_observed", {})
        for f in families:
            b = boards.get(f) or {}
            running = number(b.get("running"))
            queued = number(b.get("queued"))
            has_backlog = bool(queued or approved.get(f) or kan.get(f))
            chief_last = float(activities.get(f, 0))
            feed_last = float(feeds["produced"].get(f, 0))
            if not chief_last:
                chief_last = float(observed.setdefault(f, now))
                # Never-active families are measured from their existing workflow start below.
            stuck = float(feeds["stalled"].get(f, 0)) > INTERVAL
            chief_idle = not running and now - chief_last > INTERVAL
            if has_backlog and chief_idle:
                r.add("idle", "idle:chief:" + f,
                      f"{f} şefi bekleyen işler varken 2 saatten uzun süredir iş üretmiyor",
                      recovery=f"{f} şefi yeniden çalışıyor veya bekleyen işi kalmadı")
            # The feed intentionally waits while its chief is busy.
            feed_backlog = has_backlog or bool(feeds["errors"].get(f))
            feed_idle = now - feed_last > INTERVAL
            if feed_backlog and feed_idle and (chief_idle or stuck):
                r.add("idle", "idle:feed:" + f,
                      f"{f} iş beslemesi bekleyen işler varken 2 saatten uzun süredir iş üretmedi",
                      recovery=f"{f} iş beslemesi yeniden çalışıyor veya bekleyen işi kalmadı")
        r.checked.add("idle")
    except Exception:
        # Discard partial idle results? Preserve already detected ones and hold the rest.
        r.checked.discard("idle")
        r.add("check", "check:idle", "Ailelerin çalışma ve bekleme durumu kontrol edilemedi",
              recovery="Ailelerin çalışma durumu yeniden kontrol edilebiliyor")


# --------------------------------------------------------------------------- disk maintenance
def free_bytes(cfg: dict) -> int:
    s = os.statvfs(cfg["root"])
    return s.f_bavail * s.f_frsize


def docker_size(value: str) -> int:
    m = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)\s*", str(value))
    if not m:
        raise ValueError("unknown docker size")
    units = {"": 1, "b": 1, "kb": 1000, "mb": 1000 ** 2, "gb": 1000 ** 3, "tb": 1000 ** 4,
             "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3, "tib": 1024 ** 4}
    unit = m.group(2).lower()
    if unit not in units:
        raise ValueError("unknown docker size unit")
    return int(float(m.group(1)) * units[unit])


@contextlib.contextmanager
def cleanup_lock(cfg: dict):
    d = Path(cfg["state_dir"])
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(d / "disk-cleanup.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def den_idle(cfg: dict) -> str:
    name = cfg["den_runner"]
    p = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", name],
                       capture_output=True, text=True, timeout=10)
    if p.returncode:
        if "no such" in (p.stderr or "").lower():
            return "absent"
        return "unknown"
    status = p.stdout.strip()
    if status in ("exited", "created", "dead"):
        return "stopped"
    if status != "running":
        return "unknown"
    top = cmd(["docker", "top", name, "-eo", "pid,comm,args"], timeout=10)
    if not top.strip():
        return "unknown"
    if "Runner.Worker" in top or "Runner.Worker" in top.replace(" ", ""):
        return "busy"
    if "Runner.Listener" not in top:
        return "unknown"
    # Do not prune while inner containers or builds are using the daemon.
    inner = ["docker", "exec", name, "docker"]
    if cmd(inner + ["ps", "-q"], timeout=10).strip():
        return "busy"
    if re.search(r"\b(docker(?:-buildx)?\s+(?:build|buildx|compose|pull)|buildkitd?\s+build)\b", top):
        return "busy"
    return "idle"


def den_cache_bytes(cfg: dict) -> int:
    out = cmd(["docker", "exec", cfg["den_runner"], "docker", "system", "df",
               "--format", "{{json .}}"], timeout=30)
    total = 0
    seen = set()
    for line in out.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        kind = row.get("Type")
        seen.add(kind)
        if kind in ("Images", "Build Cache", "Containers"):
            total += docker_size(row.get("Size", ""))
    if not {"Images", "Build Cache"}.issubset(seen):
        raise RuntimeError("incomplete docker cache report")
    return total


def maintain_den_cache(cfg: dict, force: bool = False) -> dict:
    """Prune only unused images and build cache inside the isolated DEN CI daemon.
    Never remove containers, volumes, or host images with a tag."""
    status = den_idle(cfg)
    if status != "idle":
        result: dict[str, Any] = {"status": status}
        return result
    before = den_cache_bytes(cfg)
    limit = int(cfg["den_cache_max"])
    if before <= limit and not force:
        return {"status": "within-limit", "before": before, "after": before}
    inner = ["docker", "exec", cfg["den_runner"], "docker"]
    # Recheck immediately before pruning; a job may have started during measurement.
    if den_idle(cfg) != "idle":
        return {"status": "busy", "before": before}
    errors = []
    commands = [
        inner + ["builder", "prune", "--all", "--force"],
        inner + ["image", "prune", "--all", "--force"],
    ]
    for c in commands:
        if den_idle(cfg) != "idle":
            errors.append("runner became busy")
            break
        try:
            cmd(c, timeout=60)
        except Exception as exc:
            errors.append(type(exc).__name__)
    after = den_cache_bytes(cfg)
    return {"status": "over-limit" if after > limit else ("error" if errors else "pruned"),
            "before": before, "after": after, "errors": errors}


def process_names() -> set[str] | None:
    try:
        names: set[str] = set()
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            with contextlib.suppress(OSError):
                name = Path("/proc", entry, "comm").read_text().strip()
                names.add(name)
                raw = Path("/proc", entry, "cmdline").read_bytes().split(b"\0")[:4]
                args = [x.decode("utf-8", "replace") for x in raw if x]
                for i, arg in enumerate(args):
                    base = Path(arg).name
                    if re.fullmatch(r"pip[0-9.]*", base) or (base == "pip" ):
                        names.add("pip")
                    if arg == "-m" and i + 1 < len(args) and args[i + 1] == "pip":
                        names.add("pip")
                    if base in ("npm", "npx", "npm-cli.js", "npx-cli.js"):
                        names.add("npm")
                    if base in ("uv", "uvx"):
                        names.add("uv")
        return names
    except OSError:
        return None


def open_paths() -> list[str] | None:
    """Return current directories and open files; fail closed if the scan fails."""
    result: list[str] = []
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            for base in (f"/proc/{pid}/cwd",):
                with contextlib.suppress(OSError):
                    result.append(os.readlink(base))
            with contextlib.suppress(OSError):
                for fd in os.listdir(f"/proc/{pid}/fd"):
                    with contextlib.suppress(OSError):
                        result.append(os.readlink(f"/proc/{pid}/fd/{fd}"))
    except OSError:
        return None
    return result


PROTECTED_NAME = re.compile(r"backup|export|restore|temporal|kaneo", re.I)


def remove_cache_dir(path: Path, parent: Path, opened: list[str] | None) -> bool:
    if opened is None:
        return False
    try:
        if path.parent != parent or path.is_symlink() or not path.is_dir():
            return False
        resolved = path.resolve()
        if resolved != parent.resolve() / path.name or path.stat().st_uid != os.getuid():
            return False
        if PROTECTED_NAME.search(str(resolved)):
            return False
        st = path.stat()
        if os.path.ismount(path):
            return False
        for item in opened:
            if item == str(resolved) or item.startswith(str(resolved) + "/"):
                return False
        # Refuse trees containing protected data or another filesystem.
        for root, dirs, files in os.walk(path, followlinks=False):
            for name in dirs + files:
                child = Path(root) / name
                if PROTECTED_NAME.search(name):
                    return False
                if child.is_symlink():
                    continue
                if child.lstat().st_dev != st.st_dev:
                    return False
        shutil.rmtree(path)
        return True
    except OSError:
        return False


def old_tree(path: Path, cutoff: float) -> bool:
    try:
        if path.lstat().st_mtime >= cutoff:
            return False
        for root, dirs, files in os.walk(path, followlinks=False):
            for name in dirs + files:
                if (Path(root) / name).lstat().st_mtime >= cutoff:
                    return False
        return True
    except OSError:
        return False


def low_disk_cleanup(cfg: dict, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    before = free_bytes(cfg)
    minimum = int(cfg["disk_min"])
    result: dict[str, Any] = {"before": before, "after": before, "actions": [], "errors": []}
    if before >= minimum:
        return result

    def step(name: str, fn: Callable[[], Any]) -> None:
        if free_bytes(cfg) >= minimum:
            return
        try:
            fn()
            result["actions"].append(name)
        except Exception as exc:
            result["errors"].append(name + ":" + type(exc).__name__)

    def den() -> None:
        result["den"] = maintain_den_cache(cfg, force=True)

    step("den-ci-cache", den)
    step("host-build-cache", lambda: cmd(["docker", "builder", "prune", "--force",
                                           "--max-used-space", "500MB"], timeout=60))
    step("host-dangling-images", lambda: cmd(["docker", "image", "prune", "--force"], timeout=60))

    home = Path(cfg["home"])
    procs = process_names()
    opened = open_paths()
    caches = [
        (home / ".cache" / "pip", {"pip", "pip3"}),
        (home / ".cache" / "uv", {"uv", "uvx"}),
        (home / ".cache" / "go-build", {"go", "compile", "link"}),
        (home / ".npm" / "_cacache", {"npm"}),
    ]
    for path, users in caches:
        if procs is None or (procs & users):
            continue
        # A symlinked parent must not redirect cleanup outside the home directory.
        if path.parent.is_symlink():
            continue
        step("cache-" + path.name,
             lambda path=path: remove_cache_dir(path, path.parent, opened))


    # Rebuildable scanner database. The low-disk steps above only touch small caches,
    # so a large Trivy DB can keep free space under the threshold.
    trivy_db = home / ".cache" / "trivy" / "db"
    if (procs is not None and "trivy" not in procs and not trivy_db.parent.is_symlink()
            and trivy_db.is_dir() and not trivy_db.is_symlink()):
        step("cache-trivy-db", lambda: remove_cache_dir(trivy_db, trivy_db.parent, opened))

    temp = Path(cfg["temp_root"])
    user = pwd.getpwuid(os.getuid()).pw_name
    pytest_dir = temp / ("pytest-of-" + user)
    candidates: list[tuple[Path, Path]] = []
    with contextlib.suppress(OSError):
        for p in temp.iterdir():
            if re.fullmatch(r"trivy-[0-9]+", p.name):
                candidates.append((p, temp))
        if pytest_dir.is_dir() and not pytest_dir.is_symlink():
            for p in pytest_dir.iterdir():
                if re.fullmatch(r"pytest-[0-9]+", p.name):
                    candidates.append((p, pytest_dir))
    for p, parent in candidates:
        if free_bytes(cfg) >= minimum:
            break
        if p.name.startswith("trivy-") and (procs is None or "trivy" in procs):
            continue
        if old_tree(p, now - 6 * 3600):
            step("old-temporary-data", lambda p=p, parent=parent: remove_cache_dir(p, parent, opened))
    result["after"] = free_bytes(cfg)
    return result


def maintain_disk(cfg: dict, now: float, mode: str) -> dict:
    if not cfg.get("disk_cleanup_enabled", False):
        return {}
    result: dict[str, Any] = {}
    with cleanup_lock(cfg) as acquired:
        if not acquired:
            return {"status": "cleanup already running"}
        try:
            if free_bytes(cfg) < int(cfg["disk_min"]):
                result["low_disk"] = low_disk_cleanup(cfg, now)
                if "den" in result["low_disk"]:
                    result["den"] = result["low_disk"]["den"]
            if mode in ("watchdog", "den-cache") and "den" not in result:
                result["den"] = maintain_den_cache(cfg)
        except Exception as exc:
            result["error"] = type(exc).__name__
        d = Path(cfg["state_dir"])
        with locked(d / "deploy-windows.lock"):
            previous = load_state(d / "disk-maintenance.json")
            previous.update(result)
            previous["time"] = now
            if "error" not in result:
                previous.pop("error", None)
            save_state(d / "disk-maintenance.json", previous)
    return result


def report_den_cache(cfg: dict, r: Report) -> None:
    d = Path(cfg["state_dir"])
    try:
        data = load_state(d / "disk-maintenance.json").get("den", {})
    except Exception:
        return
    status = data.get("status")
    if status in ("over-limit", "error"):
        r.add("den-cache", "den-cache", "DEN CI çalıştırıcısının Docker önbelleği sınırın altına indirilemedi",
              recovery="DEN CI çalıştırıcısının Docker önbelleği yeniden sınırın altında")
        r.checked.add("den-cache")
    elif status in ("within-limit", "pruned", "absent"):
        r.checked.add("den-cache")


# --------------------------------------------------------------------------- runners
def collect_full(cfg: dict, state: dict, now: float) -> Report:
    r = Report()
    r.checked.add("check")

    def guarded(name: str, groups: tuple[str, ...], label: str, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception:
            for g in groups:
                r.checked.discard(g)
            r.add("check", "check:" + name, f"{label} kontrolü yapılamadı",
                  recovery=f"{label} kontrolü yeniden yapılabiliyor")

    guarded("units", ("units", "workers"), "Servis ve zamanlayıcı",
            lambda: check_units(cfg, state, r, now))

    containers = None

    def containers_check():
        nonlocal containers
        containers = docker_containers()
        check_containers(r, containers)

    guarded("containers", ("core-containers", "containers"), "Konteyner", containers_check)
    guarded("postgres", ("postgres",), "PostgreSQL", lambda: check_postgres(r))
    guarded("disk", ("disk",), "Disk", lambda: check_disk(cfg, r))
    state["_containers_current"] = containers
    try:
        guarded("journal", ("journal",), "Sistem günlüğü",
                lambda: check_journal(cfg, state, r, now))
    finally:
        state.pop("_containers_current", None)
    guarded("dependabot", ("dependabot",), "Dependabot",
            lambda: check_dependabot(cfg, state, r))
    guarded("temporal", ("temporal", "schedules", "idle"), "Temporal",
            lambda: asyncio.run(temporal_checks(cfg, state, r, now)))
    return r


DISPATCH_DONE_RE = re.compile(r"vm_dispatch completed: family=(\S+) card=(\S+) status=(\S+)")
DISPATCH_WINDOW_S = 15 * 60
DISPATCH_MIN_ATTEMPTS = 5
DISPATCH_FAILURE_RATIO = 0.5


def dispatch_outcomes(lines: list[str]) -> tuple[int, int]:
    """(attempts, failures) from vm_dispatch completion log lines."""
    attempts = failures = 0
    for line in lines:
        m = DISPATCH_DONE_RE.search(line)
        if not m:
            continue
        attempts += 1
        if m.group(3).strip().lower() not in ("ok", "done", "completed"):
            failures += 1
    return attempts, failures


def check_dispatch_failure_rate(cfg: dict, r: Report, now: float,
                               reader: Callable[[float, float], list[str]] | None = None) -> None:
    """Alert when more than half of the dispatch attempts in the last 15 minutes failed (at least 5 attempts)."""
    if reader is None:
        def reader(since: float, until: float) -> list[str]:
            return cmd(["journalctl", "--no-pager", "-o", "cat", "-u", "chief-orch*",
                        f"--since=@{since:.0f}", f"--until=@{until:.0f}"], timeout=60, check=False).splitlines()
    attempts, failures = dispatch_outcomes(reader(now - DISPATCH_WINDOW_S, now))
    r.checked.add("dispatch")
    if attempts >= DISPATCH_MIN_ATTEMPTS and failures / attempts > DISPATCH_FAILURE_RATIO:
        pct = round(100 * failures / attempts)
        r.add("dispatch", "dispatch:failure-rate",
              f"Son 15 dakikada {attempts} dispatch denemesinin {failures} tanesi başarısız (%{pct}); "
              "dispatch altyapısını (DNS, agy parametreleri, konuşma kimlikleri) kontrol edin",
              recovery="Dispatch başarısızlık oranı yeniden %50 veya altında")


def collect_watchdog(cfg: dict, state: dict, now: float) -> Report:
    r = Report()
    r.checked.add("watchdog-check")
    try:
        check_worker_units(cfg, r)
    except Exception:
        r.checked.discard("workers")
        r.add("watchdog-check", "check:watchdog-workers", "Bağımsız bekçi servisleri kontrol edemedi",
              recovery="Bağımsız bekçi servisleri yeniden kontrol edebiliyor")
    try:
        check_containers(r, docker_containers(), ("ah-temporal", "ah-postgres"))
    except Exception:
        r.checked.discard("core-containers")
        r.add("core-containers", "container:ah-temporal", "ah-temporal konteyneri kontrol edilemedi",
              recovery="ah-temporal konteyneri yeniden çalışıyor")
        r.add("core-containers", "container:ah-postgres", "ah-postgres konteyneri kontrol edilemedi",
              recovery="ah-postgres konteyneri yeniden çalışıyor")
    check_postgres(r)
    try:
        check_dispatch_failure_rate(cfg, r, now)
    except Exception:
        r.add("dispatch", "check:dispatch", "Dispatch başarısızlık oranı kontrol edilemedi",
              recovery="Dispatch başarısızlık oranı yeniden kontrol edilebiliyor")
    if watchdog_temporal_health(cfg):
        r.checked.add("temporal")
    else:
        r.add("temporal", "temporal", "Temporal sunucusu hizmet vermiyor",
              recovery="Temporal sunucusu yeniden hizmet veriyor")
        r.checked.add("temporal")

    last = float(state.get("last_main_run") or state.get("installed_at") or 0)
    if last:
        if now - last > INTERVAL + 3600:
            r.add("heartbeat", "monitor-stale", "İki saatlik ana izleme çalışması gecikti",
                  recovery="Ana izleme çalışması yeniden çalışıyor")
        r.checked.add("heartbeat")
    return r


MAIN_FIELDS = ("known_units", "journal_since", "journal_boundary", "docker_restarts",
               "dependabot", "feed_produced", "idle_observed")


def execute(cfg: dict, mode: str = "full", dry_run: bool = False,
            sender: Callable[[str], dict] | None = None, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    directory = Path(cfg["state_dir"])
    path = directory / "state.json"
    send = sender or (lambda text: send_telegram(cfg, text))

    if dry_run:
        state = copy.deepcopy(load_state(path))
        report = collect_watchdog(cfg, state, now) if mode == "watchdog" else collect_full(cfg, state, now)
        captured: list[str] = []

        def capture(text: str) -> dict:
            captured.append(sanitize(text, cfg))
            return {}

        result = notify(state, report, capture)
        return {"dry_run": True, "mode": mode, "issues": {
            k: sanitize(v["text"], cfg) for k, v in report.issues.items()},
            "would_send": captured, "active": result["active"]}

    run_lock = directory / f"{mode}.run.lock"
    with locked(run_lock):
        with locked(directory / "state.lock"):
            snapshot = load_state(path)
        work = copy.deepcopy(snapshot)
        maintenance = maintain_disk(cfg, now, mode)
        if mode == "watchdog":
            # Watchdog notification is short; serialize it completely with other deliveries.
            report = collect_watchdog(cfg, work, now)
        else:
            report = collect_full(cfg, work, now)
        with locked(directory / "state.lock"):
            latest = load_state(path)
            if mode != "watchdog":
                for field in MAIN_FIELDS:
                    if field in work:
                        latest[field] = work[field]
                latest["last_main_run"] = now
            if maintenance:
                report_den_cache(cfg, report)
                if mode == "watchdog" and ("low_disk" in maintenance or
                                           "disk" in latest.get("active", {})):
                    try:
                        check_disk(cfg, report)
                    except Exception:
                        report.checked.discard("disk")
            result = notify(latest, report, send)
            save_state(path, latest)
    output = {"mode": mode, **result}
    if maintenance:
        output["disk_maintenance"] = maintenance
    return output


def run_test(cfg: dict, phase: str, sender: Callable[[str], dict] | None = None) -> dict:
    directory = Path(cfg["state_dir"])
    with locked(directory / "test.lock"):
        path = directory / "test-state.json"
        state = load_state(path)
        report = Report()
        report.checked.add("test")
        if phase == "alert":
            report.add("test", "test:alert", "Bu yalnızca bir test bildirimidir; gerçek bir arıza yok",
                       recovery="Test bildirimi temizlendi; bağımsız izleme çalışıyor")
        elif phase != "recovery":
            raise ValueError("unknown test phase")
        result = notify(state, report, sender or (lambda text: send_telegram(cfg, text)), test=True)
        save_state(path, state)
    return {"mode": "test-" + phase, **result}


def running_agy() -> bool:
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            comm = Path("/proc", pid, "comm").read_text().strip()
            args = [a.decode("utf-8", "replace") for a in
                    Path("/proc", pid, "cmdline").read_bytes().split(b"\0") if a]
        except OSError:
            continue
        if comm.startswith("agy"):
            return True
        if len(args) >= 2 and Path(args[0]).name in ("bash", "sh") and Path(args[1]).name == "agy_dispatch.sh":
            return True
    return False


def restart_deploy(cfg: dict, units: list[str], dry_run: bool = False) -> dict:
    """Called by the deployment process while it holds the shared deployment lock."""
    validate_deploy_units(units)
    if dry_run:
        return {"mode": "restart-deploy", "dry_run": True, "units": units}
    if running_agy():
        raise RuntimeError("deployment refused: an agent session is running")
    revision = cmd(["git", "-C", cfg["runtime"], "rev-parse", "HEAD"], check=False).strip()
    ident = begin_deploy(cfg, units, revision)
    success = False
    try:
        p = subprocess.run(["sudo", "-n", "systemctl", "restart", *units],
                           capture_output=True, text=True, timeout=120)
        success = p.returncode == 0
        if success:
            for u in units:
                if cmd(["systemctl", "is-active", u], check=False).strip() != "active":
                    success = False
    finally:
        end_deploy(cfg, ident, success)
    if not success:
        raise RuntimeError("deployment restart failed")
    return {"mode": "restart-deploy", "deployment": ident, "revision": revision, "success": True}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Independent VM health monitoring")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--watchdog", action="store_true")
    g.add_argument("--test-alert", action="store_true")
    g.add_argument("--test-recovery", action="store_true")
    g.add_argument("--den-cache", action="store_true", help="enforce the DEN CI Docker cache limit")
    g.add_argument("--restart-deploy", nargs="+", metavar="UNIT",
                   help="restart orchestrator services and record a planned deployment")
    p.add_argument("--dry-run", action="store_true", help="print findings without sending or saving")
    p.add_argument("--config", help="optional JSON settings file")
    args = p.parse_args(argv)
    cfg = defaults()
    config_path = args.config
    if not config_path:
        adjacent = Path(__file__).resolve().parent / "config.json"
        if not __package__ and adjacent.exists():
            config_path = str(adjacent)
    if config_path:
        cfg.update(json.loads(Path(config_path).read_text(encoding="utf-8")))
    if (args.test_alert or args.test_recovery) and args.dry_run:
        p.error("test notifications cannot be combined with --dry-run")
    if args.restart_deploy:
        result = restart_deploy(cfg, args.restart_deploy, args.dry_run)
    elif args.den_cache:
        result = {"mode": "den-cache"} if args.dry_run else {
            "mode": "den-cache", "disk_maintenance": maintain_disk(cfg, time.time(), "den-cache")}
    elif args.test_alert or args.test_recovery:
        result = run_test(cfg, "alert" if args.test_alert else "recovery")
    else:
        result = execute(cfg, "watchdog" if args.watchdog else "full", args.dry_run)
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result.get("delivery_failed") else 0


if __name__ == "__main__":
    sys.exit(main())
