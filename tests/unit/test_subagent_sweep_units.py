"""ORCH-51: Sub-agent transcript sweep, 0-leak episode extraction, and economy-signals Temporal activities."""
from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
import sys

import pytest

SRC = pathlib.Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from orchestrator import config as cfg_mod  # noqa: E402
from orchestrator.subagent_sweep import (  # noqa: E402
    FileTranscriptSourceAdapter,
    advise_nudge_with_economy,
    economy_signals_activity,
    subagent_sweep_activity,
)


def _setup_antigravity_fixture(tmp_path: pathlib.Path, *, locked_eval: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    db = tmp_path / "summaries.db"
    brain = tmp_path / "brain"
    brain.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    try:
        con.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, parent_conversation_id TEXT, title TEXT, summary TEXT, updated_at TEXT)"
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
            ("parent-plt", None, "PLT Coordinator ORCH-51", "Active chief", "2026-12-17T10:00:00+00:00"),
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
            ("sub-1", "parent-plt", "Subagent Test", "running", "2026-12-17T09:00:00+00:00"),
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
            ("sub-retired", "retired-den-1", "DEN Chief News Fix", "idle", "2026-12-17T10:00:00+00:00"),
        )
        con.commit()
    finally:
        con.close()

    for cid in ("parent-plt", "sub-1", "sub-retired"):
        log_dir = brain / cid / ".system_generated" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)

    p1 = brain / "sub-1" / ".system_generated" / "logs" / "transcript.jsonl"
    p1.write_text(
        "\n".join([
            json.dumps({"ts": "2026-12-17T09:01:00+00:00", "role": "user", "text": f"Check user@secret.internal host internal.corp.local token ghp_{'Z'*36}"}),
            json.dumps({"ts": "2026-12-17T09:02:00+00:00", "role": "tool", "error": "git push failed: HTTP 403 Bad credentials"}),
            json.dumps({"ts": "2026-12-17T09:03:00+00:00", "role": "tool", "error": "same tool err"}),
            json.dumps({"ts": "2026-12-17T09:04:00+00:00", "role": "tool", "error": "same tool err"}),
            json.dumps({"ts": "2026-12-17T09:05:00+00:00", "role": "tool", "error": "same tool err"}),
            json.dumps({"ts": "2026-12-17T09:06:00+00:00", "role": "assistant", "text": "RESOURCE_EXHAUSTED 429 quota exceeded; DECISION NEEDED: awaiting Lead decision; please confirm"}),
        ]) + "\n",
        encoding="utf-8",
    )
    pr = brain / "sub-retired" / ".system_generated" / "logs" / "transcript.jsonl"
    pr.write_text(
        json.dumps({"ts": "2026-12-17T10:01:00+00:00", "role": "assistant", "decision_asked": "Merge PR #8?", "decision_made": "wait_ci", "outcome": "passed"}) + "\n",
        encoding="utf-8",
    )
    (brain / "parent-plt" / ".system_generated" / "logs" / "transcript.jsonl").write_text(
        json.dumps({"ts": "2026-12-17T10:00:00+00:00", "role": "assistant", "decision_asked": "Route ORCH-51", "decision_made": "tdd_first", "outcome": "green"}) + "\n",
        encoding="utf-8",
    )
    locked_eval.parent.mkdir(parents=True, exist_ok=True)
    locked_eval.write_bytes(b'{"eval":"locked"}\n')
    return db, brain


def test_subagent_sweep_config_defaults_and_rbac(tmp_path):
    cfg = cfg_mod.load(None, env={})
    sw = cfg["subagent_sweep"]
    assert sw["enabled"] is False
    assert sw["stall_minutes"] >= 30
    assert sw["repeated_error_threshold"] == 3
    with pytest.raises(PermissionError):
        subagent_sweep_activity(cfg, actor={"user": "x", "role": "viewer"}, source=FileTranscriptSourceAdapter(tmp_path / "m.db", tmp_path / "b"))


def test_incremental_sweep_flag_rules_parent_mapping_deduped_episodes_and_zero_leak(tmp_path):
    cfg = cfg_mod.load(None, env={})
    locked_eval = tmp_path / "locked_eval.jsonl"
    db, brain = _setup_antigravity_fixture(tmp_path, locked_eval=locked_eval)
    locked_sha_before = hashlib.sha256(locked_eval.read_bytes()).hexdigest()

    cfg["decision_llm"]["eval"]["set_file"] = str(locked_eval)
    sw = cfg["subagent_sweep"]
    sw["state_file"] = str(tmp_path / "sweep_state.json")
    sw["dataset_dir"] = str(tmp_path / "dataset")
    sw["economy_file"] = str(tmp_path / "economy.json")

    src = FileTranscriptSourceAdapter(db, brain)
    res1 = subagent_sweep_activity(
        cfg,
        actor={"user": "plt", "role": "orchestrator"},
        source=src,
        now_ts=1797505000.0,  # >30m after 09:06
        open_cards_by_chief={"PLT": ["ORCH-51"]},
    )
    flags = set(res1["flags_by_conv"]["sub-1"])
    assert {"quota_429", "auth_401_403", "repeated_tool_error", "decision_needed", "waiting_on_input", "stall_30m"} <= flags
    assert res1["parent_chief_map"]["sub-1"] == "PLT"
    assert res1["parent_chief_map"]["sub-retired"] == "DEN"
    assert res1["arena_alerts"] and res1["escalations"]
    assert res1["leak_count"] == 0

    ds_files = list((tmp_path / "dataset").glob("*.jsonl"))
    assert len(ds_files) == 1
    raw_ds = ds_files[0].read_text(encoding="utf-8")
    assert "user@secret.internal" not in raw_ds and "ghp_" not in raw_ds and "internal.corp.local" not in raw_ds
    episodes = [json.loads(l) for l in raw_ds.splitlines() if l.strip()]
    assert len(episodes) == 2

    # Locked eval never mutated or written to
    assert hashlib.sha256(locked_eval.read_bytes()).hexdigest() == locked_sha_before

    # Second run without new lines reads 0 bytes/adds 0 duplicate episodes
    res2 = subagent_sweep_activity(
        cfg,
        actor={"user": "plt", "role": "orchestrator"},
        source=src,
        now_ts=1797505100.0,
        open_cards_by_chief={"PLT": ["ORCH-51"]},
    )
    assert res2["new_lines_read"] == 0
    assert res2["episodes_added"] == 0


def test_economy_signals_activity_and_nudge_decision_reasons(tmp_path):
    cfg = cfg_mod.load(None, env={})
    locked_eval = tmp_path / "locked_eval.jsonl"
    db, brain = _setup_antigravity_fixture(tmp_path, locked_eval=locked_eval)
    cfg["subagent_sweep"]["state_file"] = str(tmp_path / "sweep_state.json")
    cfg["subagent_sweep"]["dataset_dir"] = str(tmp_path / "dataset")
    cfg["subagent_sweep"]["economy_file"] = str(tmp_path / "economy.json")

    sig = economy_signals_activity(
        cfg,
        actor={"user": "plt", "role": "orchestrator"},
        source=FileTranscriptSourceAdapter(db, brain),
        computer_metrics={"load1": 22.0, "swap_used_gb": 11.0, "freeable_gib": 7.5, "slot_busy": True},
        ci_metrics={"PLT": {"reruns": 3, "push_churn": 5, "red_loops": 2, "actions_minutes": 18}},
    )
    assert sig["per_chief"]["PLT"]["agent_economy"]["looping_subagents"] >= 1
    assert sig["computer_economy"]["heavy_work_allowed"] is False

    dec = advise_nudge_with_economy(cfg, chief="PLT", economy=sig, wants_heavy=True)
    assert dec["action"] == "defer_and_skip_nudge"
    assert "computer_loaded" in dec["reasons"] and "agent_looping" in dec["reasons"]
