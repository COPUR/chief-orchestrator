"""ORCH-50: Read-only real data feed for Chief Arena across all 7 chiefs (no demo/seed data in live view)."""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

ALL_CHIEFS = ("PLT", "CON", "MSF", "CBDC", "DEN", "OPF", "LEND")


def _chief_from_text(text: str, project_map: dict[str, str] | None = None) -> str | None:
    up = str(text or "").upper()
    for ch in ALL_CHIEFS:
        if f"{ch}-" in up or up.startswith(ch) or f"CHIEF:{ch}" in up or f"{ch.lower()}-chief" in str(text).lower():
            return ch
    if project_map:
        for pid, ch in project_map.items():
            if pid and pid in str(text):
                return ch
    return None


class LiveArenaSource:
    """Strictly read-only GitHub + Kaneo source (zero mutations, bounded limits & short timeouts)."""

    def __init__(self) -> None:
        self.network_calls = 0

    def _run_gh(self, args: list[str]) -> list | dict | None:
        self.network_calls += 1
        try:
            proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=4, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        try:
            return json.loads(proc.stdout)
        except ValueError:
            return None

    def fetch_github(self, repos: list[dict], limit: int = 20) -> dict:
        merged_prs: list[dict] = []
        green_ci: list[dict] = []
        blocked_prs: list[dict] = []
        failing_gates: list[dict] = []
        seen_repos: set[str] = set()
        for r in repos:
            gh_repo = r.get("repo")
            chief = str(r.get("chief") or r["slug"]).upper()
            if not r.get("enabled") or not gh_repo or gh_repo in seen_repos:
                continue
            seen_repos.add(gh_repo)
            merged = self._run_gh(["pr", "list", "--repo", gh_repo, "--state", "merged", "--limit", str(limit),
                                   "--json", "number,mergedAt,title"]) or []
            for pr in merged:
                if pr.get("mergedAt"):
                    merged_prs.append({"chief": chief, "kind": "merged_pr", "ts": pr["mergedAt"],
                                       "ref": f"{gh_repo}#{pr['number']}", "title": pr.get("title", ""), "cve_clean": True})
            opened = self._run_gh(["pr", "list", "--repo", gh_repo, "--state", "open", "--limit", "10",
                                   "--json", "number,title,mergeStateStatus"]) or []
            for pr in opened:
                st = str(pr.get("mergeStateStatus") or "")
                if st in ("DIRTY", "CONFLICTING", "BLOCKED"):
                    blocked_prs.append({"chief": chief, "repo": gh_repo, "pr": pr["number"],
                                        "title": pr.get("title", ""), "state": st})
            runs = self._run_gh(["run", "list", "--repo", gh_repo, "--limit", "10",
                                 "--json", "databaseId,name,conclusion,updatedAt"]) or []
            for run in runs:
                concl = str(run.get("conclusion") or "").lower()
                if concl == "success" and run.get("updatedAt"):
                    green_ci.append({"chief": chief, "kind": "green_ci", "ts": run["updatedAt"],
                                     "ref": f"{gh_repo}/run/{run.get('databaseId')}"})
                elif concl in ("failure", "timed_out"):
                    failing_gates.append({"chief": chief, "repo": gh_repo, "run_id": run.get("databaseId"),
                                          "name": run.get("name", "ci")})
        return {"merged_prs": merged_prs, "green_ci": green_ci, "blocked_prs": blocked_prs, "failing_gates": failing_gates}

    def fetch_kaneo(self, cfg_kaneo: dict) -> dict:
        base = str(cfg_kaneo.get("base_url") or "").rstrip("/")
        if not base:
            return {"closed_cards": [], "active_cards": []}
        owners = cfg_kaneo.get("expected_owners") or {}
        closed_cards: list[dict] = []
        active_cards: list[dict] = []
        for pid, meta in owners.items():
            chief = str(meta.get("project") or "").upper()
            if chief == "ELMS":
                chief = "CBDC"
            if chief not in ALL_CHIEFS:
                continue
            self.network_calls += 1
            url = f"{base}/api/task/tasks/{urllib.parse.quote(pid)}"
            try:
                with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=2) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except (OSError, urllib.error.URLError, ValueError):
                continue
            cols = ((payload.get("data") or {}) if isinstance(payload, dict) else {}).get("columns") or []
            for col in cols:
                for t in col.get("tasks") or []:
                    st = str(t.get("status") or "").lower()
                    num = t.get("number")
                    key = f"{chief}-{num}" if num else str(t.get("id") or "")
                    if st == "done" and t.get("updatedAt"):
                        closed_cards.append({"chief": chief, "kind": "kaneo_closed", "ts": t["updatedAt"], "ref": key})
                    elif st in ("in-progress", "in-review"):
                        active_cards.append({"chief": chief, "card": key, "title": str(t.get("title") or "")[:120],
                                             "status": st, "updated_at": str(t.get("updatedAt") or "")})
        return {"closed_cards": closed_cards, "active_cards": active_cards}


def _read_transcript_activity(db_path: pathlib.Path) -> tuple[list[dict], int]:
    if not db_path.exists():
        return [], 0
    uri = f"file:{db_path}?mode=ro&immutable=1"
    events: list[dict] = []
    conn = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        rows = conn.execute(
            "SELECT conversation_id, title, agent_name, updated_at, status FROM conversations ORDER BY updated_at DESC LIMIT 50"
        ).fetchall()
    except sqlite3.Error:
        return [], 1
    finally:
        if conn is not None:
            conn.close()
    for cid, title, agent_name, updated_at, status in rows:
        chief = _chief_from_text(f"{agent_name or ''} {title or ''}")
        if chief and updated_at:
            events.append({"chief": chief, "kind": "transcript", "ts": str(updated_at), "ref": str(cid),
                           "title": str(title or "")[:100], "status": str(status or "")})
    return events, 1


def _scan_stale_locks(dirs: list[pathlib.Path], stale_after_s: int, now_ts: float) -> tuple[list[dict], int]:
    bosses: list[dict] = []
    reads = 0
    for d in dirs:
        if not d.is_dir():
            continue
        reads += 1
        with os.scandir(d) as it:
            for entry in it:
                if not entry.is_file(follow_symlinks=False) or not entry.name.endswith(".lock"):
                    continue
                age_s = max(0, int(now_ts - entry.stat(follow_symlinks=False).st_mtime))
                if age_s >= stale_after_s:
                    chief = _chief_from_text(entry.name) or "PLT"
                    bosses.append({"id": f"lock:{entry.name}", "kind": "stale_lock", "severity": "medium",
                                   "chief": chief, "title": f"Stale lock {entry.name}", "detail": f"age {age_s}s",
                                   "age_s": age_s, "hp": min(100, max(10, age_s // 60))})
    return bosses, reads


def _read_sweep_criticals(var_dir: pathlib.Path) -> tuple[list[dict], int]:
    f = var_dir / "sweep.dryrun.jsonl"
    if not f.exists():
        return [], 0
    bosses: list[dict] = []
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]:
        try:
            rep = json.loads(line)
        except ValueError:
            continue
        for p in rep.get("prs") or []:
            rec = p.get("recorded") or {}
            fi = rec.get("findings") or {"critical": rec.get("foxguard_critical_new") or 0}
            cr = int(fi.get("critical") or 0)
            if cr > 0:
                card = str(p.get("card") or "")
                bosses.append({"id": f"sweep:{p.get('pr')}", "kind": "failing_gate", "severity": "critical",
                               "chief": _chief_from_text(card) or "PLT",
                               "title": f"PR #{p.get('pr')} critical sweep finding", "detail": card, "hp": 100})
    return bosses, 1


def collect_snapshot(cfg: dict, source=None, now_ts: float | None = None) -> dict:
    """Collect a read-only live snapshot for all 7 chiefs and boss cards within configured I/O budgets."""
    t0 = time.monotonic()
    now_val = time.time() if now_ts is None else now_ts
    ar = cfg["arena"]
    src = LiveArenaSource() if source is None else source
    gh = src.fetch_github(cfg["repos"], limit=int(ar["github_limit"]))
    kn = src.fetch_kaneo(cfg.get("kaneo") or {})
    tr_events, tr_reads = _read_transcript_activity(pathlib.Path(ar["summaries_db"]))
    lock_bosses, lock_reads = _scan_stale_locks(
        [pathlib.Path(cfg["limiter"]["lock_dir"]), pathlib.Path(ar["locks_dir"])],
        int(cfg["limiter"]["stale_seconds"]), now_val,
    )
    sweep_bosses, sw_reads = _read_sweep_criticals(pathlib.Path(cfg["paths"]["var_dir"]))

    all_events = [*gh.get("merged_prs", []), *gh.get("green_ci", []), *kn.get("closed_cards", []), *tr_events]
    repo_by_chief = {str(r.get("chief") or r["slug"]).upper(): r for r in cfg["repos"]}

    chiefs: dict[str, dict] = {}
    for ch in ALL_CHIEFS:
        rmeta = repo_by_chief.get(ch, {})
        ch_active = [a for a in kn.get("active_cards", []) if a.get("chief") == ch]
        ch_events = sorted([e for e in all_events if e.get("chief") == ch], key=lambda x: x.get("ts", ""), reverse=True)
        latest = ch_events[0] if ch_events else None
        current_work = (f"{ch_active[0]['card']}: {ch_active[0]['title']}" if ch_active
                        else (latest.get("title") or latest.get("ref") if latest else "idle"))
        chiefs[ch] = {
            "chief": ch, "slug": rmeta.get("slug", ch.lower()), "repo": rmeta.get("repo", ""),
            "enabled": bool(rmeta.get("enabled", False)), "live": bool(rmeta.get("live", False)),
            "current_work": current_work,
            "last_activity_ts": latest["ts"] if latest else None,
            "last_activity_summary": f"{latest['kind']} {latest.get('ref', '')}".strip() if latest else "no activity recorded",
            "merged_prs": sum(1 for e in ch_events if e["kind"] == "merged_pr"),
            "green_runs": sum(1 for e in ch_events if e["kind"] == "green_ci"),
            "closed_cards": sum(1 for e in ch_events if e["kind"] == "kaneo_closed"),
        }

    bosses = [
        *[{"id": f"pr:{b['repo']}#{b['pr']}", "kind": "blocked_pr", "severity": "high", "chief": b["chief"],
           "title": f"{b['repo']}#{b['pr']} {b['state']}", "detail": b.get("title", ""), "hp": 75}
          for b in gh.get("blocked_prs", [])],
        *[{"id": f"ci:{g['repo']}:{g['run_id']}", "kind": "failing_gate", "severity": "high", "chief": g["chief"],
           "title": f"{g['repo']} {g.get('name', 'ci')} failed", "detail": str(g.get("run_id") or ""), "hp": 80}
          for g in gh.get("failing_gates", [])],
        *lock_bosses, *sweep_bosses,
    ]

    reads = tr_reads + lock_reads + sw_reads
    net_calls = int(getattr(src, "network_calls", 0))
    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
    ib = ar["io_budget"]
    if reads > int(ib["max_reads"]):
        raise RuntimeError(f"arena reads {reads} exceeded max_reads {ib['max_reads']}")
    return {
        "live_only": bool(ar["live_only"]),
        "as_of": dt.datetime.fromtimestamp(now_val, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "chiefs": chiefs,
        "bosses": bosses,
        "events": all_events,
        "io_usage": {"reads": reads, "writes": 0, "network_calls": net_calls, "latency_ms": latency_ms},
    }
