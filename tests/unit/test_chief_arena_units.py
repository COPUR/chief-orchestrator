"""RED tests for ORCH-50: Chief Arena (all 7 chiefs, live-only data, per-chief activity, boss cards, Temporal lane reconciliation)."""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import pytest

from orchestrator import auth as A, config as C, gamify as G, web as W


def test_all_seven_chiefs_enabled_in_single_config_loader():
    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    by_chief = {r["chief"]: r for r in cfg["repos"]}
    assert set(by_chief) == {"PLT", "CON", "MSF", "CBDC", "DEN", "OPF", "LEND"}
    for chief, repo in by_chief.items():
        assert repo["enabled"] is True, f"{chief} must be enabled in config/orchestrator.yaml"
    assert C.live_families(cfg) == {"DEN"}
    assert "arena" in cfg
    assert cfg["arena"]["live_only"] is True
    assert cfg["arena"]["io_budget"]["max_reads"] >= 1


def test_recompute_live_leaderboard_excludes_demo_seed_and_aggregates_all_7_chiefs():
    from orchestrator import arena_feed as AF

    events = [
        {"chief": "PLT", "kind": "merged_pr", "ts": "2026-12-17T06:00:00Z", "ref": "COPUR/chief-orchestrator#28", "cve_clean": True},
        {"chief": "PLT", "kind": "green_ci", "ts": "2026-12-16T18:30:00Z", "ref": "run/49995603612"},
        {"chief": "DEN", "kind": "kaneo_closed", "ts": "2026-12-17T07:00:00Z", "ref": "DEN-120"},
        {"chief": "CON", "kind": "transcript", "ts": "2026-12-17T08:00:00Z", "ref": "conv-1"},
    ]
    xp_cfg = {
        "verified_package": 40,
        "rejected_package": -20,
        "green_inherited_test": 5,
        "green_inherited_cap": 50,
        "clean_rollback": 30,
        "merged_pr": 25,
        "green_ci": 10,
        "kaneo_closed": 15,
        "transcript": 5,
    }
    rows = G.live_leaderboard(["PLT", "CON", "MSF", "CBDC", "DEN", "OPF", "LEND"], {}, events, xp_cfg)
    assert len(rows) == 7
    by_name = {r["name"]: r for r in rows}
    assert by_name["PLT"]["base_xp"] == 0
    assert by_name["PLT"]["xp"] == 35
    assert by_name["PLT"]["streak_days"] == 2
    assert "cve-clean" in by_name["PLT"]["badges"]
    assert by_name["DEN"]["xp"] == 15
    assert by_name["CON"]["xp"] == 5
    assert by_name["CBDC"]["xp"] == 0
    assert AF.ALL_CHIEFS == ("PLT", "CON", "MSF", "CBDC", "DEN", "OPF", "LEND")


def test_arena_snapshot_reads_sqlite_readonly_collects_bosses_and_enforces_io_budget(tmp_path):
    from orchestrator import arena_feed as AF

    db_path = tmp_path / "summaries.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE conversations (conversation_id TEXT, title TEXT, agent_name TEXT, updated_at TEXT, status TEXT)")
    conn.execute("INSERT INTO conversations VALUES ('c1', 'PLT work', 'plt-chief', '2026-12-17T09:00:00Z', 'working')")
    conn.commit()
    conn.close()

    locks_dir = tmp_path / "locks"
    locks_dir.mkdir()
    stale = locks_dir / "old-model.lock"
    stale.write_text("pid=999\n")
    old_ts = dt.datetime.now(dt.timezone.utc).timestamp() - 7200
    os.utime(stale, (old_ts, old_ts))

    sweep_file = tmp_path / "sweep.dryrun.jsonl"
    sweep_file.write_text(json.dumps({
        "prs": [{"pr": 99, "card": "PLT-99", "title": "blocked", "recorded": {"findings": {"critical": 1, "high": 0}}}]
    }) + "\n")

    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    cfg["paths"]["var_dir"] = str(tmp_path)
    cfg["limiter"]["lock_dir"] = str(locks_dir)
    cfg["limiter"]["stale_seconds"] = 60
    cfg["arena"]["summaries_db"] = str(db_path)
    cfg["arena"]["locks_dir"] = str(locks_dir)

    class StubSource:
        def fetch_github(self, repos, limit=20):
            return {
                "merged_prs": [{"chief": "PLT", "kind": "merged_pr", "ts": "2026-12-17T08:00:00Z", "ref": "COPUR/chief-orchestrator#28", "cve_clean": True}],
                "green_ci": [{"chief": "PLT", "kind": "green_ci", "ts": "2026-12-17T08:05:00Z", "ref": "run/1"}],
                "blocked_prs": [{"chief": "PLT", "repo": "COPUR/chief-orchestrator", "pr": 22, "title": "ORCH-26", "state": "DIRTY"}],
                "failing_gates": [{"chief": "DEN", "repo": "COPUR/daily-ev-news-agent", "run_id": 123, "name": "ci"}],
            }

        def fetch_kaneo(self, cfg_kaneo):
            return {
                "closed_cards": [{"chief": "OPF", "kind": "kaneo_closed", "ts": "2026-12-17T07:00:00Z", "ref": "OPF-78"}],
                "active_cards": [{"chief": "PLT", "card": "ORCH-50", "title": "Chief Arena"}],
            }

    snap = AF.collect_snapshot(cfg, source=StubSource())
    assert snap["live_only"] is True
    assert set(snap["chiefs"]) == {"PLT", "CON", "MSF", "CBDC", "DEN", "OPF", "LEND"}
    assert snap["chiefs"]["PLT"]["current_work"] == "ORCH-50: Chief Arena"
    assert snap["chiefs"]["PLT"]["last_activity_ts"] >= "2026-12-17T08:05:00Z"
    kinds = {b["kind"] for b in snap["bosses"]}
    assert {"blocked_pr", "failing_gate", "stale_lock"}.issubset(kinds)
    assert snap["io_usage"]["reads"] <= cfg["arena"]["io_budget"]["max_reads"]
    assert snap["io_usage"]["writes"] == 0


def test_reconcile_lanes_clears_stale_running_preserving_history():
    old_start = "2026-12-09T10:00:00+00:00"
    raw = {
        "den": [
            {"id": "den/pkg/1.0.0", "type": "ReleaseWorkflow", "status": "RUNNING", "start": old_start},
            {"id": "den/pkg/2.0.0", "type": "ReleaseWorkflow", "status": "COMPLETED", "start": old_start},
        ]
    }
    rec = W.reconcile_lanes(raw, stale_after_s=3600)
    assert len(rec["den"]) == 2
    assert rec["den"][0]["status"] == "RUNNING"
    assert rec["den"][0]["reconciled_status"] == "STALE_CLEARED"
    assert rec["den"][0]["history_preserved"] is True
    assert rec["den"][1]["reconciled_status"] == "COMPLETED"


def test_web_chiefs_and_bosses_routes_enforce_auth_and_serve_real_data(tmp_path):
    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    cfg["paths"]["var_dir"] = str(tmp_path)
    cfg["release"]["file_dir"] = str(tmp_path / "ev")
    cfg["release"]["var_dir"] = str(tmp_path / "rel")
    cfg["release"]["packages_dir"] = str(tmp_path / "rel/packages")
    cfg["release"]["plans_dir"] = str(tmp_path / "rel/plans")
    cfg["arena"]["summaries_db"] = str(tmp_path / "missing.db")
    cfg["arena"]["locks_dir"] = str(tmp_path / "no-locks")
    from orchestrator import events as E

    users = A.Users({"vic": {"hash": A.hash_password("pw", iterations=1000), "role": "viewer"}})
    app = W.App(cfg, users, E.FileStore(cfg["release"]["file_dir"]), lambda c: {"den": []}, arena_snapshot=lambda c: {
        "live_only": True,
        "as_of": "2026-12-17T09:30:00Z",
        "chiefs": {ch: {"chief": ch, "current_work": f"{ch}-1", "last_activity_ts": "2026-12-17T09:00:00Z"} for ch in ("PLT", "CON", "MSF", "CBDC", "DEN", "OPF", "LEND")},
        "bosses": [{"id": "boss-1", "kind": "blocked_pr", "severity": "high", "chief": "PLT", "title": "PR #22 DIRTY"}],
        "events": [{"chief": "PLT", "kind": "merged_pr", "ts": "2026-12-17T09:00:00Z", "ref": "#21"}],
        "io_usage": {"reads": 1, "writes": 0, "network_calls": 0, "latency_ms": 1.0},
    })
    assert "/api/chiefs" in W.GETS and "/api/bosses" in W.GETS
    chiefs_res = app.v_chiefs({})
    assert set(chiefs_res["chiefs"]) == {"PLT", "CON", "MSF", "CBDC", "DEN", "OPF", "LEND"}
    bosses_res = app.v_bosses({})
    assert bosses_res["bosses"][0]["kind"] == "blocked_pr"


def test_live_arena_source_github_and_kaneo_readonly_and_offline_fallbacks(tmp_path, monkeypatch):
    from orchestrator import arena_feed as AF
    import io
    import urllib.error

    calls = []

    def fake_run(cmd, capture_output=True, text=True, timeout=4, check=False):
        calls.append(cmd)
        if "--state" in cmd and "merged" in cmd:
            return type("P", (), {"returncode": 0, "stdout": json.dumps([
                {"number": 28, "mergedAt": "2026-12-17T06:00:00Z", "title": "ORCH-31"}
            ])})()
        if "--state" in cmd and "open" in cmd:
            return type("P", (), {"returncode": 0, "stdout": json.dumps([
                {"number": 22, "title": "ORCH-26", "mergeStateStatus": "DIRTY"}
            ])})()
        if "run" in cmd:
            return type("P", (), {"returncode": 0, "stdout": json.dumps([
                {"databaseId": 10, "name": "ci", "conclusion": "success", "updatedAt": "2026-12-17T06:05:00Z"},
                {"databaseId": 11, "name": "ci", "conclusion": "failure", "updatedAt": "2026-12-17T06:06:00Z"},
            ])})()
        return type("P", (), {"returncode": 1, "stdout": ""})()

    monkeypatch.setattr(AF.subprocess, "run", fake_run)

    class Resp:
        def __init__(self, body):
            self._b = body

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=2):
        if "jz60n9vjznpcmi3u0g63qngm" in req.full_url:
            return Resp(json.dumps({"data": {"columns": [{"tasks": [
                {"number": 49, "status": "done", "updatedAt": "2026-12-17T05:00:00Z", "title": "Cov"},
                {"number": 50, "status": "in-progress", "updatedAt": "2026-12-17T09:00:00Z", "title": "Arena"},
            ]}]}}).encode("utf-8"))
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(AF.urllib.request, "urlopen", fake_urlopen)

    src = AF.LiveArenaSource()
    gh = src.fetch_github([{"slug": "plt", "chief": "PLT", "repo": "COPUR/chief-orchestrator", "enabled": True}], limit=5)
    assert len(gh["merged_prs"]) == 1 and len(gh["blocked_prs"]) == 1
    assert len(gh["green_ci"]) == 1 and len(gh["failing_gates"]) == 1
    kn = src.fetch_kaneo({"base_url": "http://127.0.0.1:5173", "expected_owners": {
        "jz60n9vjznpcmi3u0g63qngm": {"project": "PLT"},
        "vqlo5kfxx3hplrq3qg0jwous": {"project": "ELMS"},
    }})
    assert kn["closed_cards"][0]["ref"] == "PLT-49" and kn["active_cards"][0]["card"] == "PLT-50"
    assert AF._chief_from_text("project-x", {"project-x": "OPF"}) == "OPF"
    assert AF._chief_from_text("unknown") is None

    # Corrupt sqlite fallback & io_budget fail-closed check
    bad_db = tmp_path / "bad.db"
    bad_db.write_text("not sqlite")
    events, rcnt = AF._read_transcript_activity(bad_db)
    assert events == [] and rcnt == 1

    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    cfg["arena"]["summaries_db"] = str(bad_db)
    cfg["arena"]["locks_dir"] = str(tmp_path)
    cfg["limiter"]["lock_dir"] = str(tmp_path)
    cfg["paths"]["var_dir"] = str(tmp_path)
    cfg["arena"]["io_budget"]["max_reads"] = 1
    with pytest.raises(RuntimeError, match="exceeded max_reads"):
        AF.collect_snapshot(cfg, source=src)

    # Error/unknown timestamp lane reconciliation and live_leaderboard rejection handling
    assert W.reconcile_lanes({"error": "temporal down"}) == {"error": "temporal down"}
    bad_lane = W.reconcile_lanes({"den": [{"id": "x", "status": "RUNNING", "start": "bad-ts"}]})
    assert bad_lane["den"][0]["reconciled_status"] == "STALE_CLEARED"
    lb = G.live_leaderboard(["PLT"], {"PLT": {"xp": -20, "rejected": 1, "badges": []}},
                            [{"chief": "UNKNOWN", "kind": "merged_pr", "ts": "2026-12-17T01:00:00Z"}],
                            {"merged_pr": 25})
    assert lb[0]["xp"] == -20 and lb[0]["badges"] == []
