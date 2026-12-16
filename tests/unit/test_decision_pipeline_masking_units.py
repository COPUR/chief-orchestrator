"""RED unit & journey tests for ORCH-23: Decision pipeline 4/8 (Colab masking pipeline with 0-leak gate)."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest

from orchestrator import auth as A, config as C
from orchestrator.decision_llm import colab_masker as CM, eval_harness


def test_colab_masking_config_and_rbac():
    c = C.load(env={})
    cm = c["decision_pipeline"]["colab_masking"]
    assert cm["runtime"] == "colab_cpu"
    assert cm["audit_sample_rate_high_risk"] > cm["audit_sample_rate_default"]
    assert tuple(cm["high_risk_areas"]) == ("implementation", "data")
    assert cm["io_budget"]["max_reads"] >= 1
    assert A.can("orchestrator", "pipeline.mask") is True
    assert A.can("viewer", "pipeline.mask") is False


def test_export_excludes_secret_files_and_colab_runtime_refuses_mac_host(tmp_path):
    c = C.load(env={})
    src_dir = tmp_path / "source"
    src_dir.mkdir()
    # Secret files that MUST be excluded by selection (never read/packed)
    (src_dir / "GEMINI.md").write_text("secret prompt")
    (src_dir / ".env").write_text("DB_PASS=supersecret")
    (src_dir / ".env.production").write_text("TOKEN=secret")
    (src_dir / "server.pem").write_text("-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----")
    (src_dir / "deploy.key").write_text("private")
    (src_dir / "chief.tokens.env").write_text("TOK=123")
    (src_dir / "conversations.jsonl").write_text(
        json.dumps({"id": "c1", "area_tags": ["implementation"], "text": "Connect postgres://admin:pass123@db.internal:5432/prod"}) + "\n"
    )

    out_dir = tmp_path / "export"
    c["decision_pipeline"]["colab_masking"]["export_dir"] = str(out_dir)

    with pytest.raises(PermissionError):
        CM.pack_export(c, src_dir, actor={"user": "viewer-1", "role": "viewer"})

    packed = CM.pack_export(c, src_dir, actor={"user": "lead-1", "role": "lead"})
    assert packed["included_files"] == ["conversations.jsonl"]
    assert packed["excluded_by_type"]["env_file"] >= 3
    assert packed["excluded_by_type"]["gemini_md"] == 1
    assert packed["excluded_by_type"]["key_material"] >= 2
    assert packed["export_file"].endswith(".jsonl.gz")

    # Masking MUST refuse to run on Mac/darwin local host
    mac_cfg = C.load(env={})
    mac_cfg["decision_pipeline"]["colab_masking"]["runtime"] = "mac_local"
    with pytest.raises(CM.MacMaskingForbiddenError):
        CM.run_colab_masking(mac_cfg, packed["export_file"], actor={"user": "orch-1", "role": "orchestrator"})


def test_colab_masking_0_leak_gate_weighted_audit_and_leak_block(tmp_path, monkeypatch):
    c = C.load(env={})
    c["decision_pipeline"]["colab_masking"]["export_dir"] = str(tmp_path / "out")

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not use os.walk/glob/rglob")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    root = pathlib.Path(__file__).resolve().parents[2]
    fx_path = root / "regression" / "decision-mask-leak-fixture.jsonl"
    sha_path = root / "regression" / "decision-mask-leak-fixture.jsonl.sha256"
    fx_rows = eval_harness.load_locked_eval(fx_path, sha_path)
    assert hashlib.sha256(fx_path.read_bytes()).hexdigest() == sha_path.read_text().split()[0]

    # Recall of leak scanner before masking must be 100% across seeded fixture types
    pre_scan = CM.scan_records(fx_rows)
    assert pre_scan["recall_types"] >= {"iban", "national_id", "vin", "plate", "conn_str", "token", "email", "phone", "path"}
    assert CM.scanner_recall(fx_rows) == 1.0

    # Write packed export fixture and run Colab masking
    pkg = tmp_path / "packed.jsonl.gz"
    records = fx_rows + [
        {"id": f"imp-{i}", "area_tags": ["implementation"], "secret_type": "none", "text": f"Implement endpoint {i}"}
        for i in range(10)
    ] + [
        {"id": f"biz-{i}", "area_tags": ["business"], "secret_type": "none", "text": f"Business note {i}"}
        for i in range(10)
    ]
    with gzip.open(pkg, "wt", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")

    t0 = time.perf_counter()
    res = CM.run_colab_masking(c, pkg, actor={"user": "orch-1", "role": "orchestrator"})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    budget = c["decision_pipeline"]["colab_masking"]["io_budget"]
    assert res["io_metrics"]["reads"] <= budget["max_reads"]
    assert res["io_metrics"]["writes"] <= budget["max_writes"]
    assert res["io_metrics"]["network_calls"] <= budget["max_network_calls"]
    assert elapsed_ms <= budget["max_latency_ms"]

    # 0 leaks after masking -> dataset marked trainable with SHA-256 and executed strictly on colab runtime
    assert res["trainable"] is True
    assert res["training_blocked"] is False
    assert res["metrics"]["post_mask_leaks"] == 0
    assert res["metrics"]["mac_masking_jobs"] == 0
    assert len(res["manifest"]["sha256"]) == 64

    # Extra audit sampling weight on implementation/data vs business
    audit = res["audit_sample"]
    assert audit["rates_by_area"]["implementation"] > audit["rates_by_area"]["business"]
    assert audit["rates_by_area"]["data"] > audit["rates_by_area"]["business"]

    # Any leak on rescan blocks training and posts leak report WITHOUT secret values
    raw_secret = "AE070331234567890123456"
    bad_pkg = tmp_path / "bad_masked.jsonl.gz"
    with gzip.open(bad_pkg, "wt", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": "leak-1", "area_tags": ["data"], "text": f"Leaked IBAN {raw_secret}"}) + "\n")

    blocked = CM.verify_zero_leak_gate(c, bad_pkg, actor={"user": "orch-1", "role": "orchestrator"})
    assert blocked["trainable"] is False
    assert blocked["training_blocked"] is True
    assert blocked["leak_report"]["total_leaks"] >= 1
    assert blocked["leak_report"]["by_area"]["data"] >= 1
    assert raw_secret not in json.dumps(blocked["leak_report"])
