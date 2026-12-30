"""RED-first unit, memory-bound, and contract tests for PLT-792 (UC-PLT-792 / parent PLT-749).

Covers:
  - Gherkin specification traceability and scenario coverage.
  - FP1: Temporal server memory & history-cache bounds validation across production (`compose.yml`),
    acceptance (`compose.acceptance.yml`), and dynamic config (`config/dynamicconfig/development-sql.yaml`),
    plus documentation presence.
  - FP2: Bounded-memory streaming reads, appends, and hash-chain verification for `IntakeStore` and
    `kaneo_assign`, verified with `tracemalloc` on a multi-megabyte log, plus empty files,
    partial final lines, and tamper detection.
  - Zero Redis and single-loader hygiene.
"""
from __future__ import annotations

import ast
import hashlib
import json
import pathlib
import tracemalloc

from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "features" / "plt_792_temporal_memory_audit_streaming.feature"
DOC_PATH = ROOT / "docs" / "temporal-memory-bounds.md"


def test_plt_792_feature_file_parses_with_traceability():
    assert FEATURE.is_file(), f"missing Gherkin spec: {FEATURE}"
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    feat = doc["feature"]
    tags = {t["name"] for t in feat.get("tags") or []}
    for tag in ("@PLT-792", "@UC-PLT-792", "@PLT-FS-792", "@PLT-F-792"):
        assert tag in tags, f"missing tag {tag}"
    scenarios = [ch["scenario"]["name"] for ch in feat["children"] if ch.get("scenario")]
    assert "Temporal server memory bounds are valid" in scenarios
    assert "Audit log reader stays within memory bound" in scenarios
    assert "Audit hash chain remains verifiable" in scenarios


def test_plt_792_repo_temporal_memory_bounds_and_docs_are_valid():
    from orchestrator import temporal_memory_audit as TMA

    assert DOC_PATH.is_file(), f"missing Temporal memory bounds doc: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    for token in (
        "GOMEMLIMIT",
        "mem_limit",
        "NUM_HISTORY_SHARDS",
        "history.cacheInitialSize",
        "history.cacheMaxSize",
        "history.cacheTTL",
        "history.eventsCacheInitialSize",
        "history.eventsCacheMaxSize",
        "history.eventsCacheTTL",
    ):
        assert token in doc_text, f"doc missing bound {token}"

    res = TMA.validate_all_temporal_deployments(ROOT)
    assert res["ok"] is True, f"unexpected Temporal memory bound violations: {res['violations']}"
    assert res["deployments"]["production"]["ok"] is True
    assert res["deployments"]["acceptance"]["ok"] is True
    assert res["dynamic_config"]["ok"] is True


def test_plt_792_temporal_validator_reports_missing_and_inconsistent_bounds(tmp_path):
    from orchestrator import temporal_memory_audit as TMA

    # 1. Dynamic config with missing keys, inverted initial > max, unknown cache key, bad TTL
    bad_dyn = tmp_path / "bad-dyn.yaml"
    bad_dyn.write_text(
        "\n".join(
            [
                "history.cacheInitialSize:",
                "  - value: 128",
                "history.cacheMaxSize:",
                "  - value: 64",
                "history.cacheTTL:",
                "  - value: 'not-a-duration'",
                "history.unknownCacheLimit:",
                "  - value: 10",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    dyn_res = TMA.validate_dynamic_config(bad_dyn)
    assert dyn_res["ok"] is False
    joined = " | ".join(dyn_res["violations"])
    assert "cacheInitialSize" in joined
    assert "history.eventsCacheMaxSize" in joined
    assert "unknownCacheLimit" in joined
    assert "cacheTTL" in joined

    # 2. Compose with GOMEMLIMIT >= mem_limit and missing dynamic config mount
    bad_compose = tmp_path / "compose.bad.yml"
    bad_compose.write_text(
        "\n".join(
            [
                "services:",
                "  temporal:",
                "    image: temporalio/server:1.32.2",
                "    mem_limit: 256m",
                "    environment:",
                "      GOMEMLIMIT: 300MiB",
                "      NUM_HISTORY_SHARDS: '4'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    comp_res = TMA.validate_compose_temporal_bounds(
        bad_compose,
        service_name="temporal",
        dynamic_config_path=bad_dyn,
    )
    assert comp_res["ok"] is False
    c_joined = " | ".join(comp_res["violations"])
    assert "GOMEMLIMIT" in c_joined
    assert "DYNAMIC_CONFIG_FILE_PATH" in c_joined

    # 3. Missing service and missing files fail closed
    missing_svc = TMA.validate_compose_temporal_bounds(bad_compose, service_name="nonexistent")
    assert missing_svc["ok"] is False
    assert TMA.validate_dynamic_config(tmp_path / "missing.yaml")["ok"] is False

    # 4. Unit parsers cover edge cases
    assert TMA.parse_mem_bytes("448m") == 448 * 1024 * 1024
    assert TMA.parse_mem_bytes("350MiB") == 350 * 1024 * 1024
    assert TMA.parse_mem_bytes("1GiB") == 1024 * 1024 * 1024
    assert TMA.parse_mem_bytes("bad") is None
    assert TMA.parse_duration_seconds("15m") == 900.0
    assert TMA.parse_duration_seconds("1h") == 3600.0
    assert TMA.parse_duration_seconds("bad") is None


def test_plt_792_large_audit_log_streams_with_bounded_memory(tmp_path):
    from orchestrator.intake import store as S

    st = S.IntakeStore(tmp_path)
    audit_file = tmp_path / "audit.jsonl"

    # Build a ~6 MiB valid hash-chained intake audit log without keeping lines in memory after write
    pad = "x" * 1024
    prev = "0" * 64
    with audit_file.open("w", encoding="utf-8") as fh:
        for i in range(5500):
            rec = {"ts": "2026-12-30T12:00:00+00:00", "event": "bulk", "seq": i, "pad": pad, "prev": prev}
            rec["hash"] = hashlib.sha256(
                (prev + json.dumps({k: v for k, v in rec.items() if k != "hash"}, sort_keys=True)).encode()
            ).hexdigest()
            prev = rec["hash"]
            fh.write(json.dumps(rec, sort_keys=True) + "\n")

    file_size = audit_file.stat().st_size
    assert file_size >= 5 * 1024 * 1024, f"expected >= 5 MiB test file, got {file_size}"

    # Verify streaming verification, recent read, and append each stay well below file size in RAM
    tracemalloc.start()
    try:
        assert st.verify_audit() is True
        recent = st.recent_audit(limit=5)
        appended = st.audit("after_bulk", note="bounded")
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(recent) == 5
    assert [r["seq"] for r in recent] == [5495, 5496, 5497, 5498, 5499]
    assert appended["prev"] == prev
    assert st.verify_audit() is True
    assert peak_bytes < file_size * 0.25, (
        f"streaming audit operations used too much memory: peak={peak_bytes}B vs file={file_size}B"
    )


def test_plt_792_intake_and_kaneo_audit_chain_edge_cases_and_tamper(tmp_path):
    from orchestrator import kaneo_assign as KA
    from orchestrator.intake import store as S

    # Empty and missing files verify cleanly
    intake_dir = tmp_path / "intake"
    st = S.IntakeStore(intake_dir)
    assert st.verify_audit() is True
    assert st.recent_audit(limit=10) == []

    intake_dir.mkdir(parents=True, exist_ok=True)
    (intake_dir / "audit.jsonl").write_text("", encoding="utf-8")
    assert st.verify_audit() is True
    assert st.recent_audit(limit=10) == []

    # Append, verify, tamper, and partial final line on IntakeStore
    r1 = st.audit("created", id="wi-1")
    r2 = st.audit("updated", id="wi-1")
    assert r2["prev"] == r1["hash"]
    assert st.verify_audit() is True
    assert [r["event"] for r in st.recent_audit(limit=2)] == ["created", "updated"]

    # Partial/truncated final line is detected as invalid chain (not crash)
    audit_path = intake_dir / "audit.jsonl"
    original = audit_path.read_text(encoding="utf-8")
    audit_path.write_text(original + '{"ts":"2026-12-30","event":"cut', encoding="utf-8")
    assert st.verify_audit() is False

    # Tampered middle record is detected
    lines = original.splitlines()
    tampered = json.loads(lines[0])
    tampered["event"] = "tampered"
    lines[0] = json.dumps(tampered, sort_keys=True)
    audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert st.verify_audit() is False

    # Kaneo audit chain: missing, empty, append, recent, partial line, tamper
    kaneo_log = tmp_path / "kaneo-audit.jsonl"
    assert KA.verify_audit_chain(kaneo_log) is True
    assert KA.recent_audit(kaneo_log, limit=5) == []

    kaneo_log.write_text("", encoding="utf-8")
    assert KA.verify_audit_chain(kaneo_log) is True

    k1 = KA.append_audit(kaneo_log, {"card": "PLT-792", "result": "planned"})
    k2 = KA.append_audit(kaneo_log, {"card": "PLT-792", "result": "assigned"})
    assert k2["prev_hash"] == k1["hash"]
    assert KA.verify_audit_chain(kaneo_log) is True
    assert [r["result"] for r in KA.recent_audit(kaneo_log, limit=2)] == ["planned", "assigned"]

    k_orig = kaneo_log.read_text(encoding="utf-8")
    kaneo_log.write_text(k_orig + '{"partial": ', encoding="utf-8")
    assert KA.verify_audit_chain(kaneo_log) is False

    k_lines = k_orig.splitlines()
    k_bad = json.loads(k_lines[0])
    k_bad["result"] = "forged"
    k_lines[0] = json.dumps(k_bad, sort_keys=True)
    kaneo_log.write_text("\n".join(k_lines) + "\n", encoding="utf-8")
    assert KA.verify_audit_chain(kaneo_log) is False


def test_plt_792_zero_redis_and_single_loader_hygiene():
    src = (ROOT / "src" / "orchestrator" / "temporal_memory_audit.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "redis" not in alias.name.lower()
        elif isinstance(node, ast.ImportFrom):
            assert "redis" not in (node.module or "").lower()
    assert "os.environ.get(" not in src and "os.getenv(" not in src and "os.environ[" not in src
