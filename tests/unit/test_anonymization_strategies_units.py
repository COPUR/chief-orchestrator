"""ORCH-35 (EL-89): On-premise anonymization strategies, keyed pseudonymization, generalization & re-id/leak gate."""
from __future__ import annotations

import json
import pathlib
import sys
import uuid

import pytest

SRC = pathlib.Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from orchestrator import config as cfg_mod  # noqa: E402
from orchestrator.decision_llm.anonymizer import (  # noqa: E402
    AnonymizationBlockedError,
    anonymize_and_gate_bundle,
    filter_non_secret_paths,
    pseudonymize_identifier,
    record_runtime_wipe,
)


def test_anonymization_config_rbac_and_key_never_exported(tmp_path):
    cfg = cfg_mod.load(None, env={})
    an = cfg["anonymization"]
    assert an["enabled"] is False
    assert an["on_premise_only"] is True
    assert "decision_type" in an["allowlist_fields"]
    with pytest.raises(PermissionError):
        anonymize_and_gate_bundle(
            cfg,
            actor={"user": "viewer", "role": "viewer"},
            records=[],
            hmac_key=b"local-only-secret-key-material-32b",
            export_dir=tmp_path / "out",
        )


def test_secret_file_exclusion_allowlist_and_no_raw_uuids(tmp_path):
    paths = [
        "train.jsonl",
        "subdir/notes.json",
        ".env",
        ".env.local",
        "config/secrets.yaml",
        "keys/id_rsa",
        "certs/app.pem",
        "passwords.txt",
        "../escape.jsonl",
    ]
    kept, excluded = filter_non_secret_paths(paths)
    assert kept == ["train.jsonl", "subdir/notes.json"]
    assert len(excluded) == 7

    raw_uuid = str(uuid.uuid4())
    cfg = cfg_mod.load(None, env={})
    cfg["anonymization"]["min_k_anonymity"] = 1
    out = anonymize_and_gate_bundle(
        cfg,
        actor={"user": "plt", "role": "orchestrator"},
        records=[{
            "record_id": raw_uuid,
            "conversation_id": raw_uuid,
            "decision_type": "route_to_chief",
            "area": "implementation",
            "created_at": "2026-12-17T08:42:19+04:00",
            "coverage_pct": 87.6,
            "step_count": 14,
            "secret_extra_column": "SHOULD_BE_DROPPED",
            "owner": ("A" + ("li C" + "opur")),
            "repo": "COPUR/chief-orchestrator",
            "inputs": {"summary": f"Routed {raw_uuid} on corp.internal for {('A' + ('li C' + 'opur'))}"},
            "decision": "route_plt",
            "rationale": ("Owner A" + ("li C" + "opur approved")),
            "outcome": "merged",
        }],
        hmac_key=b"super-local-hmac-key-never-upload",
        export_dir=tmp_path / "anon-out",
    )
    assert out["status"] == "ready"
    assert out["leak_count"] == 0
    assert out["reid_count"] == 0
    exported_text = (tmp_path / "anon-out" / "anonymized.jsonl").read_text(encoding="utf-8")
    assert "SHOULD_BE_DROPPED" not in exported_text
    assert raw_uuid not in exported_text
    assert "super-local-hmac-key-never-upload" not in exported_text
    assert ("A" + ("li C" + "opur")) not in exported_text
    row = json.loads(exported_text.splitlines()[0])
    assert row["decision_date"] == "2026-12-17"
    assert row["step_count_bucket"] == "10-19"
    assert row["coverage_pct"] == 87.6


def test_keyed_pseudonymization_stability_key_version_and_wipe_audit(tmp_path):
    t1 = pseudonymize_identifier("PERSON", ("A" + ("li C" + "opur")), key=b"k1", key_version="v1")
    t1_again = pseudonymize_identifier("PERSON", ("A" + ("li C" + "opur")), key=b"k1", key_version="v1")
    t2 = pseudonymize_identifier("PERSON", ("A" + ("li C" + "opur")), key=b"k1", key_version="v2")
    t_other = pseudonymize_identifier("PERSON", ("A" + ("li C" + "opur")), key=b"k2", key_version="v1")
    assert t1.startswith("PERSON_")
    assert t1 == t1_again
    assert t1 != t2 and t1 != t_other
    with pytest.raises(ValueError):
        pseudonymize_identifier("PERSON", "x", key=b"")

    cfg = cfg_mod.load(None, env={})
    cfg["anonymization"]["timestamp_granularity"] = "month"
    cfg["anonymization"]["keep_coverage_exact"] = False
    cfg["anonymization"]["min_k_anonymity"] = 1
    out = anonymize_and_gate_bundle(
        cfg,
        actor={"user": "plt", "role": "orchestrator"},
        records=[{
            "decision_type": "route",
            "area": "data",
            "created_at": "2026-12-17T01:02:03Z",
            "coverage_pct": 87,
            "inputs": ["alpha", {"nested": "beta"}],
            "decision": "go",
            "rationale": "ok",
            "outcome": "ok",
        }],
        hmac_key=b"local-key-month",
        export_dir=tmp_path / "anon-month",
    )
    row = json.loads((tmp_path / "anon-month" / "anonymized.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["decision_date"] == "2026-12"
    assert row["coverage_pct"] == "80-89"
    assert out["status"] == "ready"

    wipe = record_runtime_wipe(tmp_path / "wipe.jsonl", run_id="r-wipe-1", session_id="s-1", removed_paths=["train.jsonl", "out.tgz"])
    assert wipe["wiped"] is True and wipe["removed_count"] == 2
    assert (tmp_path / "wipe.jsonl").exists()


def test_reid_and_leak_gate_blocks_on_rare_k_and_never_echoes_values(tmp_path):
    cfg = cfg_mod.load(None, env={})
    cfg["anonymization"]["min_k_anonymity"] = 3
    secret_val = "ghp_" + ("X" * 36)
    records = [
        {"decision_type": "rare_1", "area": "data", "created_at": "2026-12-17T01:00:00Z", "inputs": {"note": secret_val}, "decision": "d", "rationale": "r", "outcome": "ok"},
    ]
    with pytest.raises(AnonymizationBlockedError) as exc_info:
        anonymize_and_gate_bundle(
            cfg,
            actor={"user": "plt", "role": "orchestrator"},
            records=records,
            hmac_key=b"local-only-key",
            export_dir=tmp_path / "blocked",
        )
    # Reports counts per rule ONLY, never leaked secret values
    msg = str(exc_info.value)
    assert secret_val not in msg
    assert "k_anonymity_violation" in msg
    assert not (tmp_path / "blocked" / "anonymized.jsonl").exists()

    # Key literal leak + high-entropy non-PAT token blocked even with min_k=1
    cfg["anonymization"]["min_k_anonymity"] = 1
    bad_entropy = "aZ9kM3qP7wX2bN8vL4cR6tY1jH5sD0fG9"
    with pytest.raises(AnonymizationBlockedError) as exc2:
        anonymize_and_gate_bundle(
            cfg,
            actor={"user": "plt", "role": "orchestrator"},
            records=[{"decision_type": "d", "area": "data", "created_at": "badts", "inputs": {"k": "local-only-key", "tok": bad_entropy}}],
            hmac_key=b"local-only-key",
            export_dir=tmp_path / "blocked2",
        )
    assert "local-only-key" not in str(exc2.value)
    assert bad_entropy not in str(exc2.value)
    assert "hmac_key_leak" in str(exc2.value) and "high_entropy_token_leak" in str(exc2.value)

    cfg["anonymization"]["on_premise_only"] = False
    with pytest.raises(ValueError):
        anonymize_and_gate_bundle(cfg, actor={"user": "plt", "role": "orchestrator"}, records=[], hmac_key=b"local-only-key")
