"""TDD unit + no-egress + AST import guard tests for PLT-166 / UC-PLT-63 / PLT-FS-14 / PLT-F96 (synthetic fixtures only)."""
from __future__ import annotations

import ast
import hashlib
import json
import pathlib
import socket
import stat

import pytest

from orchestrator import masking_audit as MA

ROOT = pathlib.Path(__file__).resolve().parents[2]
FORBIDDEN_IMPORTS = frozenset({
    "socket", "http", "urllib", "requests", "httpx", "aiohttp", "grpc",
    "google", "openai", "anthropic", "temporalio", "boto3", "paramiko",
})


def test_static_ast_no_http_socket_rpc_or_llm_imports():
    src = (ROOT / "src" / "orchestrator" / "masking_audit.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not (imported & FORBIDDEN_IMPORTS), f"forbidden imports found: {imported & FORBIDDEN_IMPORTS}"


def test_mandatory_no_egress_and_zero_canary_raw_strings(tmp_path, monkeypatch, capsys, caplog):
    # Block all network socket connects
    connect_attempts = []

    class BlockedSocket:
        def __init__(self, *a, **kw):
            pass
        def connect(self, *a, **kw):
            connect_attempts.append(a)
            raise AssertionError("network egress attempted!")

    monkeypatch.setattr(socket, "socket", BlockedSocket)

    raw_dir = tmp_path / "raw"
    masked_dir = tmp_path / "masked"
    audit_dir = tmp_path / "audit"
    raw_dir.mkdir()
    masked_dir.mkdir()

    canary_plate = "CANARY-RAW-PLATE-34ABC991"
    canary_card = "CANARY-RAW-CARD-4111222233334444"
    canary_phone = "CANARY-RAW-PHONE-5551234567"
    canary_leak = "canary.leak.person9981@example.test"

    (raw_dir / "a.log").write_text(
        f"plate={canary_plate} 34ABC991\n"
        f"card={canary_card} 4111-2222-3333-4444\n"
        f"phone={canary_phone} +905551234567\n"
        f"normal line ok\n",
        encoding="utf-8",
    )
    (masked_dir / "a.log").write_text(
        "plate=<PLATE> <PLATE>\n"
        "card=<CARD> <CARD>\n"
        "phone=<PHONE> <PHONE>\n"
        "normal line ok\n",
        encoding="utf-8",
    )
    # Second raw-only file (unpaired) + MANIFEST.json in masked_dir (ignored)
    (raw_dir / "raw_only.log").write_text(f"secret {canary_leak}\n", encoding="utf-8")
    (masked_dir / "MANIFEST.json").write_text('{"masker_version":"colab-mask-0.1"}\n', encoding="utf-8")

    eval_file = tmp_path / "eval_locked_v2.jsonl"
    eval_file.write_text('{"id":"e1"}\n', encoding="utf-8")
    eval_sha = hashlib.sha256(eval_file.read_bytes()).hexdigest()

    with caplog.at_level("INFO"):
        res = MA.run_masking_audit(
            raw_dir=raw_dir,
            masked_dir=masked_dir,
            audit_dir=audit_dir,
            eval_path=eval_file,
            expected_eval_sha=eval_sha,
            seed=42,
            sample_size=200,
            gitleaks_fn=lambda p: 0,
        )

    assert connect_attempts == []
    assert res["paired_files"] == 1
    assert res["unpaired_raw_files"] == 1
    assert res["triple_gate"]["ok"] is True
    assert res["locked_eval_verified"] is True
    assert stat.S_IMODE(audit_dir.stat().st_mode) == 0o700

    audit_json_text = (audit_dir / "audit.json").read_text(encoding="utf-8")
    captured = capsys.readouterr()
    combined = audit_json_text + captured.out + captured.err + caplog.text
    for canary in (canary_plate, canary_card, canary_phone, canary_leak):
        assert canary not in combined


def test_locked_eval_mismatch_and_triple_gate_and_quarantine(tmp_path):
    raw_dir = tmp_path / "raw"
    masked_dir = tmp_path / "masked"
    audit_dir = tmp_path / "audit"
    raw_dir.mkdir()
    masked_dir.mkdir()
    (raw_dir / "x.log").write_text("email=alice@example.com\n", encoding="utf-8")
    (masked_dir / "x.log").write_text("email=alice@example.com\n", encoding="utf-8")

    eval_file = tmp_path / "eval.jsonl"
    eval_file.write_text('{"id":"e1"}\n', encoding="utf-8")
    eval_sha = hashlib.sha256(eval_file.read_bytes()).hexdigest()

    # Mismatched eval SHA aborts fail-closed
    with pytest.raises(MA.LockedEvalMismatchError):
        MA.run_masking_audit(
            raw_dir=raw_dir, masked_dir=masked_dir, audit_dir=audit_dir,
            eval_path=eval_file, expected_eval_sha="0" * 64, gitleaks_fn=lambda p: 0,
        )

    # Real PII leak -> recommendation == "quarantine"
    res = MA.run_masking_audit(
        raw_dir=raw_dir, masked_dir=masked_dir, audit_dir=audit_dir,
        eval_path=eval_file, expected_eval_sha=eval_sha, gitleaks_fn=lambda p: 0,
    )
    assert res["real_pii_leak_count"] >= 1
    assert res["recommendation"] == "quarantine"

    # Triple gate fails closed on gitleaks hit
    with pytest.raises(MA.TripleGateError):
        MA.run_masking_audit(
            raw_dir=raw_dir, masked_dir=masked_dir, audit_dir=tmp_path / "audit2",
            eval_path=eval_file, expected_eval_sha=eval_sha, gitleaks_fn=lambda p: 1,
        )


def test_portability_no_mac_dependencies():
    text = (ROOT / "src" / "orchestrator" / "masking_audit.py").read_text(encoding="utf-8")
    for forbidden in ("limactl", "/Users/", "keychain"):
        assert forbidden not in text
