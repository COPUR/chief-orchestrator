"""Red-first TDD tests for ORCH-36 ([DM-SOV 2/14]): Four-eyes approval + signed, hashed export manifest.

Trace: ORCH-36 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-36
Gherkin: features/backlog/orch_36.feature
"""

from __future__ import annotations

import json
import pathlib
import pytest

from orchestrator import config as cfg_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_36.feature"
SIGNING_KEY = b"local-only-export-manifest-hmac-key-v1"


def _write_sample_export(export_dir: pathlib.Path) -> None:
    export_dir.mkdir(parents=True, exist_ok=True)
    (export_dir / "train_sft.jsonl").write_text('{"id":"r1","decision":"approve"}\n', encoding="utf-8")
    (export_dir / "sub" / "meta.json").parent.mkdir(parents=True, exist_ok=True)
    (export_dir / "sub" / "meta.json").write_text('{"rows":1}\n', encoding="utf-8")


def test_orch_36_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_36.feature missing"
    doc = Parser().parse(FEATURE_PATH.read_text(encoding="utf-8"))
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-36", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-36"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 5


def test_single_loader_config_defaults_and_fail_closed_validation(tmp_path):
    import yaml

    cfg = cfg_mod.load(None, env={})
    em = cfg["export_manifest"]
    assert em["enabled"] is True
    assert em["require_second_approver"] is False
    assert em["key_version"] == "v1"
    assert em["manifest_filename"] == "export-manifest.signed.json"
    assert em["io_budget"]["max_network_calls"] == 0

    bad_cfg = tmp_path / "bad.yaml"
    bad_cfg.write_text(yaml.safe_dump({"export_manifest": {"io_budget": {"max_network_calls": 1}}}), encoding="utf-8")
    with pytest.raises(cfg_mod.ConfigError, match="max_network_calls"):
        cfg_mod.load(path=bad_cfg, env={})

    bad_bool = tmp_path / "bad2.yaml"
    bad_bool.write_text(yaml.safe_dump({"export_manifest": {"require_second_approver": "yes"}}), encoding="utf-8")
    with pytest.raises(cfg_mod.ConfigError, match="require_second_approver"):
        cfg_mod.load(path=bad_bool, env={})


def test_owner_and_optional_four_eyes_approval_signs_logs_and_authorizes_idempotently(tmp_path):
    from orchestrator.decision_llm import export_manifest as EM

    cfg = cfg_mod.load(None, env={})
    cfg["export_manifest"]["audit_log"] = str(tmp_path / "audit.jsonl")
    export_dir = tmp_path / "bundle"
    _write_sample_export(export_dir)

    manifest = EM.build_export_manifest(
        cfg,
        export_dir=export_dir,
        actor={"user": "orch-worker", "role": "orchestrator"},
        export_id="exp-001",
    )
    assert manifest["export_id"] == "exp-001"
    assert len(manifest["files"]) == 2

    signed = EM.approve_and_sign_manifest(
        cfg,
        manifest=manifest,
        owner_actor={"user": "owner-lead", "role": "lead"},
        second_approver_actor={"user": "peer-lead", "role": "lead"},
        signing_key=SIGNING_KEY,
        export_dir=export_dir,
    )
    assert signed["four_eyes"] is True
    assert signed["signature"]
    assert SIGNING_KEY.decode("utf-8") not in json.dumps(signed)

    first = EM.verify_and_gate_upload(
        cfg,
        export_dir=export_dir,
        actor={"user": "trainer-bot", "role": "trainer"},
        signing_key=SIGNING_KEY,
    )
    assert first["upload_allowed"] is True
    assert first["four_eyes"] is True
    assert first["idempotent_replay"] is False
    assert first["io_usage"]["network_calls"] == 0

    second = EM.verify_and_gate_upload(
        cfg,
        export_dir=export_dir,
        actor={"user": "trainer-bot", "role": "trainer"},
        signing_key=SIGNING_KEY,
    )
    assert second["upload_allowed"] is True
    assert second["idempotent_replay"] is True
    assert second["manifest_sha256"] == first["manifest_sha256"]

    events = EM.read_and_verify_audit_chain(cfg["export_manifest"]["audit_log"])
    auth_events = [e for e in events if e["event"] == "upload_authorized"]
    assert len(auth_events) == 1
    assert any(e["event"] == "manifest_signed_and_approved" for e in events)
    assert SIGNING_KEY.decode("utf-8") not in pathlib.Path(cfg["export_manifest"]["audit_log"]).read_text(encoding="utf-8")


def test_refuses_without_manifest_wrong_key_or_missing_four_eyes_co_approver(tmp_path):
    from orchestrator.decision_llm import export_manifest as EM

    cfg = cfg_mod.load(None, env={})
    cfg["export_manifest"]["audit_log"] = str(tmp_path / "audit.jsonl")
    export_dir = tmp_path / "unapproved"
    _write_sample_export(export_dir)

    # 1. Missing signed manifest refuses upload
    with pytest.raises(EM.ExportUploadRefusedError) as exc_missing:
        EM.verify_and_gate_upload(
            cfg,
            export_dir=export_dir,
            actor={"user": "trainer-bot", "role": "trainer"},
            signing_key=SIGNING_KEY,
        )
    assert exc_missing.value.reason_code == "manifest_missing"

    # 2. Four-eyes required: rejects single approver and rejects identical primary == secondary user
    cfg["export_manifest"]["require_second_approver"] = True
    manifest = EM.build_export_manifest(
        cfg,
        export_dir=export_dir,
        actor={"user": "orch-worker", "role": "orchestrator"},
        export_id="exp-4eyes",
    )
    with pytest.raises(EM.ExportUploadRefusedError) as exc_no_second:
        EM.approve_and_sign_manifest(
            cfg,
            manifest=manifest,
            owner_actor={"user": "owner-lead", "role": "lead"},
            signing_key=SIGNING_KEY,
            export_dir=export_dir,
        )
    assert exc_no_second.value.reason_code == "second_approver_missing"

    with pytest.raises(EM.ExportUploadRefusedError) as exc_same:
        EM.approve_and_sign_manifest(
            cfg,
            manifest=manifest,
            owner_actor={"user": "owner-lead", "role": "lead"},
            second_approver_actor={"user": "owner-lead", "role": "lead"},
            signing_key=SIGNING_KEY,
            export_dir=export_dir,
        )
    assert exc_same.value.reason_code == "four_eyes_same_actor"

    # 3. Valid signature with key A fails verification with wrong key B
    EM.approve_and_sign_manifest(
        cfg,
        manifest=manifest,
        owner_actor={"user": "owner-lead", "role": "lead"},
        second_approver_actor={"user": "peer-lead", "role": "lead"},
        signing_key=SIGNING_KEY,
        export_dir=export_dir,
    )
    with pytest.raises(EM.ExportUploadRefusedError) as exc_sig:
        EM.verify_and_gate_upload(
            cfg,
            export_dir=export_dir,
            actor={"user": "trainer-bot", "role": "trainer"},
            signing_key=b"wrong-hmac-signing-key-material-000",
        )
    assert exc_sig.value.reason_code == "signature_invalid"


def test_tamper_detection_fails_upload_on_modified_deleted_injected_or_forged_manifest(tmp_path):
    from orchestrator.decision_llm import export_manifest as EM

    cfg = cfg_mod.load(None, env={})
    cfg["export_manifest"]["audit_log"] = str(tmp_path / "audit.jsonl")
    export_dir = tmp_path / "tamper-bundle"
    _write_sample_export(export_dir)

    manifest = EM.build_export_manifest(
        cfg,
        export_dir=export_dir,
        actor={"user": "orch-worker", "role": "orchestrator"},
        export_id="exp-tamper",
    )
    EM.approve_and_sign_manifest(
        cfg,
        manifest=manifest,
        owner_actor={"user": "owner-lead", "role": "lead"},
        signing_key=SIGNING_KEY,
        export_dir=export_dir,
    )

    # 1. Modify bytes of a listed file -> file_hash_tampered
    orig_bytes = (export_dir / "train_sft.jsonl").read_bytes()
    (export_dir / "train_sft.jsonl").write_text('{"id":"r1","decision":"TAMPERED"}\n', encoding="utf-8")
    with pytest.raises(EM.ExportUploadRefusedError) as exc_mod:
        EM.verify_and_gate_upload(
            cfg,
            export_dir=export_dir,
            actor={"user": "trainer-bot", "role": "trainer"},
            signing_key=SIGNING_KEY,
        )
    assert exc_mod.value.reason_code == "file_hash_tampered"
    (export_dir / "train_sft.jsonl").write_bytes(orig_bytes)

    # 2. Inject unlisted extra file -> unlisted_file_detected
    extra = export_dir / "sneaky.jsonl"
    extra.write_text('{"sneaky":true}\n', encoding="utf-8")
    with pytest.raises(EM.ExportUploadRefusedError) as exc_unlisted:
        EM.verify_and_gate_upload(
            cfg,
            export_dir=export_dir,
            actor={"user": "trainer-bot", "role": "trainer"},
            signing_key=SIGNING_KEY,
        )
    assert exc_unlisted.value.reason_code == "unlisted_file_detected"
    extra.unlink()

    # 3. Delete listed file -> listed_file_missing
    (export_dir / "sub" / "meta.json").unlink()
    with pytest.raises(EM.ExportUploadRefusedError) as exc_del:
        EM.verify_and_gate_upload(
            cfg,
            export_dir=export_dir,
            actor={"user": "trainer-bot", "role": "trainer"},
            signing_key=SIGNING_KEY,
        )
    assert exc_del.value.reason_code == "listed_file_missing"

    events = EM.read_and_verify_audit_chain(cfg["export_manifest"]["audit_log"])
    refusals = [e for e in events if e["event"] == "upload_refused"]
    assert {r["reason_code"] for r in refusals} >= {
        "file_hash_tampered",
        "unlisted_file_detected",
        "listed_file_missing",
    }


def test_rbac_secret_file_rejection_weak_key_and_io_budget_enforcement(tmp_path):
    from orchestrator.decision_llm import export_manifest as EM

    cfg = cfg_mod.load(None, env={})
    cfg["export_manifest"]["audit_log"] = str(tmp_path / "audit.jsonl")
    export_dir = tmp_path / "sec-bundle"
    _write_sample_export(export_dir)

    # Viewer and anonymous actors denied across build, approve, and upload
    with pytest.raises(PermissionError):
        EM.build_export_manifest(cfg, export_dir=export_dir, actor={"user": "v", "role": "viewer"})

    manifest = EM.build_export_manifest(
        cfg,
        export_dir=export_dir,
        actor={"user": "orch-worker", "role": "orchestrator"},
    )
    with pytest.raises(PermissionError):
        EM.approve_and_sign_manifest(
            cfg,
            manifest=manifest,
            owner_actor={"user": "orch-worker", "role": "orchestrator"},
            signing_key=SIGNING_KEY,
        )
    with pytest.raises(ValueError, match="signing_key"):
        EM.approve_and_sign_manifest(
            cfg,
            manifest=manifest,
            owner_actor={"user": "owner-lead", "role": "lead"},
            signing_key=b"short",
        )

    EM.approve_and_sign_manifest(
        cfg,
        manifest=manifest,
        owner_actor={"user": "owner-lead", "role": "lead"},
        signing_key=SIGNING_KEY,
        export_dir=export_dir,
    )
    with pytest.raises(PermissionError):
        EM.verify_and_gate_upload(
            cfg,
            export_dir=export_dir,
            actor={"user": "rm", "role": "release-manager"},
            signing_key=SIGNING_KEY,
        )

    # I/O budget exceeded fails closed
    cfg["export_manifest"]["io_budget"]["max_reads"] = 1
    with pytest.raises(EM.ExportUploadRefusedError) as exc_budget:
        EM.verify_and_gate_upload(
            cfg,
            export_dir=export_dir,
            actor={"user": "trainer-bot", "role": "trainer"},
            signing_key=SIGNING_KEY,
        )
    assert exc_budget.value.reason_code == "io_budget_exceeded"

    # Secret-looking file inside export_dir rejected during build_export_manifest
    secret_dir = tmp_path / "dirty-bundle"
    _write_sample_export(secret_dir)
    (secret_dir / ".env.production").write_text("TOKEN=abc\n", encoding="utf-8")
    cfg["export_manifest"]["io_budget"]["max_reads"] = 32
    with pytest.raises(EM.ExportUploadRefusedError) as exc_sec:
        EM.build_export_manifest(
            cfg,
            export_dir=secret_dir,
            actor={"user": "orch-worker", "role": "orchestrator"},
        )
    assert exc_sec.value.reason_code == "secret_file_in_export"
