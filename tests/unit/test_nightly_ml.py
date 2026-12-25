"""TDD unit + executable Gherkin tests for PLT-165 / UC-PLT-62 / PLT-FS-13 / PLT-F95 (100% mocked, 0 Colab units)."""
from __future__ import annotations

import hashlib
import json
import pathlib
from unittest.mock import MagicMock

import pytest

from orchestrator import nightly_ml as NML

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_next_run_data_dir_never_overwrites(tmp_path):
    (tmp_path / "run4data").mkdir()
    nxt = NML.next_run_data_dir(tmp_path)
    assert nxt.name == "run5data"
    assert not nxt.exists()


def test_triple_leak_gate_counts_only_and_catches_sk_pattern(tmp_path):
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "train.jsonl").write_text('{"prompt":"hello","response":"world"}\n', encoding="utf-8")
    r_ok = NML.run_triple_leak_gate(clean, gitleaks_fn=lambda d: 0)
    assert r_ok["ok"] is True and r_ok["total_hits"] == 0

    dirty = tmp_path / "dirty"
    dirty.mkdir()
    secret = "sk" + "-proj-1234567890abcdefghijklmnop"
    (dirty / "train.jsonl").write_text(f'{{"prompt":"key={secret}"}}\n', encoding="utf-8")
    r_bad = NML.run_triple_leak_gate(dirty, gitleaks_fn=lambda d: 0)
    assert r_bad["ok"] is False and r_bad["total_hits"] >= 1
    assert secret not in json.dumps(r_bad)


def test_locked_eval_sha256_and_zero_overlap(tmp_path):
    ev = tmp_path / "eval_locked_v2.jsonl"
    ev.write_text('{"id":"e1","source_hash":"h1","prompt":"Exact eval prompt here"}\n', encoding="utf-8")
    actual_sha = hashlib.sha256(ev.read_bytes()).hexdigest()
    assert NML.verify_locked_eval_v2(ev, expected_sha=actual_sha) is True
    assert NML.verify_locked_eval_v2(ev, expected_sha="0" * 64) is False

    eval_rows = [{"id": "e1", "source_hash": "h1", "prompt": "Exact eval prompt here"}]
    assert NML.check_zero_overlap([{"id": "t1", "source_hash": "h2", "prompt": "Different training prompt"}], eval_rows) == 0
    assert NML.check_zero_overlap([{"id": "e1", "source_hash": "h9", "prompt": "Other"}], eval_rows) >= 1
    assert NML.check_zero_overlap([{"id": "t2", "source_hash": "h9", "prompt": "exact eval prompt here"}], eval_rows) >= 1


def test_strict_advisory_keep_or_revert():
    kept = {"balanced_accuracy": 0.80, "macro_f1": 0.78, "change_request_recall": 0.75, "areas": {"payments": {"n": 12, "score": 0.82}, "tiny": {"n": 3, "score": 0.90}}}
    better = {"balanced_accuracy": 0.82, "macro_f1": 0.80, "change_request_recall": 0.77, "areas": {"payments": {"n": 12, "score": 0.82}, "tiny": {"n": 3, "score": 0.80}}}
    assert NML.evaluate_keep_or_revert(better, kept)["decision"] == "KEEP"

    # Area with n>=5 drops by 0.01 -> strict REVERT!
    drop = {**better, "areas": {"payments": {"n": 12, "score": 0.81}, "tiny": {"n": 3, "score": 0.90}}}
    r_drop = NML.evaluate_keep_or_revert(drop, kept)
    assert r_drop["decision"] == "REVERT"
    assert "payments" in r_drop["regressed_areas"]


def test_nightly_pipeline_budget_guard_teardown_on_failure_and_happy_path(tmp_path):
    # Insufficient balance -> aborts before create_runtime
    adapter_low = MagicMock()
    adapter_low.get_units.return_value = 5.0
    res_low = NML.run_nightly_pipeline(adapter=adapter_low, unit_budget=10.0, dry_run_drive=True)
    assert res_low["status"] == "aborted_unit_budget"
    adapter_low.create_runtime.assert_not_called()

    # Training failure -> delete_runtime ALWAYS called + list_runtimes confirms 0
    adapter_fail = MagicMock()
    adapter_fail.get_units.side_effect = [100.0, 98.5]
    adapter_fail.create_runtime.return_value = "rt-123"
    adapter_fail.run_stage.side_effect = RuntimeError("OOM in SFT")
    adapter_fail.list_runtimes.return_value = []
    res_fail = NML.run_nightly_pipeline(adapter=adapter_fail, unit_budget=10.0, dry_run_drive=True)
    assert res_fail["status"] == "failed"
    adapter_fail.delete_runtime.assert_called_once_with("rt-123")
    assert res_fail["remaining_runtimes"] == 0

    # Happy path + Turkish Telegram summary <= 600 chars
    adapter_ok = MagicMock()
    adapter_ok.get_units.side_effect = [100.0, 96.0]
    adapter_ok.create_runtime.return_value = "rt-456"
    adapter_ok.run_stage.return_value = {"ok": True}
    adapter_ok.list_runtimes.return_value = []
    tg = []
    res_ok = NML.run_nightly_pipeline(
        adapter=adapter_ok,
        unit_budget=10.0,
        dry_run_drive=True,
        telegram_sender=tg.append,
    )
    assert res_ok["status"] == "completed"
    assert res_ok["drive_upload"] == "dry_run_ok"
    adapter_ok.delete_runtime.assert_called_once_with("rt-456")
    assert len(tg) == 1 and len(tg[0]) <= 600


def test_systemd_units_mcp_endpoint_and_portability():
    assert NML.ColabMcpAdapter.ENDPOINT == "https://colaboratory.googleapis.com/mcp"
    timer = (ROOT / "deploy" / "vm" / "nightly-ml" / "nightly-ml-training.timer").read_text(encoding="utf-8")
    assert "01:00:00 Europe/Istanbul" in timer
    assert "Persistent=false" in timer

    for rel in ("src/orchestrator/nightly_ml.py", "deploy/vm/nightly-ml/nightly.sh"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        for forbidden in ("limactl", "/Users/", "keychain"):
            assert forbidden not in text, f"{rel} contains forbidden {forbidden!r}"
