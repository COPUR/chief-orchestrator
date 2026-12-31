"""Red-first TDD tests for ORCH-38 ([DM-SOV 4/14]): Isolated rented runtime, approved region, owner-only access.

Trace: ORCH-38 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-38
Gherkin: features/backlog/orch_38.feature
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import subprocess
import sys

import pytest
import yaml

from orchestrator import config as cfg_mod
from orchestrator.decision_llm import activities, masking, store, training

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_38.feature"
CHECK_SCRIPT = ROOT / "bin" / "check-runtime-sovereignty.py"


def _compliant_snapshot(
    *,
    project_id: str = "dm-sov-dedicated-prod",
    dedicated: bool = True,
    region: str = "eu-west-1",
    sharing: str = "owner_only",
    principals: list[dict[str, str]] | None = None,
    mfa_verified: bool = True,
    auth_method: str = "oauth2_mfa",
    public_access: bool = False,
) -> dict:
    return {
        "project_id": project_id,
        "dedicated": dedicated,
        "region": region,
        "sharing": sharing,
        "principals": principals if principals is not None else [{"id": "owner-principal", "role": "owner"}],
        "mfa_verified": mfa_verified,
        "auth_method": auth_method,
        "public_access": public_access,
    }


def _make_verified_dataset(tmp_path: pathlib.Path) -> dict:
    rec = store.make_record(
        record_id="dec-2026-12-31-000038",
        recorded_at="2026-12-31T12:00:00+00:00",
        decision_type="card_readiness",
        subject={"card_ref": "ORCH-38", "pr_ref": "COPUR/chief-orchestrator#38", "head_sha": "abc0038", "chief": "PLT"},
        inputs={"facts": {"ci": "green"}, "card_summary": "Sovereignty check", "rules_in_force": ["dm-sov-4"], "retrieved_precedents": []},
        advice={},
        decision={"taken": "ready", "taken_by": "rules", "taken_at": "2026-12-31T12:01:00+00:00"},
        rationale="Runtime verified",
    )
    masked, _ = masking.mask_record(rec)
    return masking.export_masked_dataset([masked], tmp_path / "exports")


def test_orch_38_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_38.feature missing"
    doc = Parser().parse(FEATURE_PATH.read_text(encoding="utf-8"))
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-38", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-38"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 5


def test_single_loader_runtime_sovereignty_policy_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    rs = cfg["runtime_sovereignty"]
    assert rs["enabled"] is True
    assert rs["require_dedicated_runtime"] is True
    assert rs["dedicated_project_id"] == "dm-sov-dedicated-prod"
    assert "eu-west-1" in rs["approved_regions"]
    assert rs["required_sharing"] == "owner_only"
    assert rs["allowed_owner_principals"] == ["owner-principal"]
    assert rs["require_mfa"] is True
    assert set(rs["allowed_auth_methods"]) >= {"oauth2_mfa", "hardware_key_mfa", "oidc_pkce_mfa"}
    assert rs["max_principals"] == 1
    assert rs["io_budget"]["max_network_calls"] == 0

    # Env overrides through single loader
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_RUNTIME_SOV_APPROVED_REGIONS": "eu-central-1, me-central-1",
            "CHIEF_RUNTIME_SOV_PROJECT_ID": "dm-sov-eu-01",
            "CHIEF_RUNTIME_SOV_OWNER_PRINCIPALS": "owner-svc-01",
        },
    )
    assert cfg_env["runtime_sovereignty"]["approved_regions"] == ["eu-central-1", "me-central-1"]
    assert cfg_env["runtime_sovereignty"]["dedicated_project_id"] == "dm-sov-eu-01"
    assert cfg_env["runtime_sovereignty"]["allowed_owner_principals"] == ["owner-svc-01"]

    # Invalid policy overrides fail closed in config.load
    invalid_patches = [
        ({"runtime_sovereignty": {"approved_regions": []}}, "approved_regions"),
        ({"runtime_sovereignty": {"required_sharing": "team_shared"}}, "required_sharing"),
        ({"runtime_sovereignty": {"require_mfa": False}}, "require_mfa"),
        ({"runtime_sovereignty": {"require_dedicated_runtime": False}}, "require_dedicated_runtime"),
        ({"runtime_sovereignty": {"max_principals": 2}}, "max_principals"),
        ({"runtime_sovereignty": {"allowed_auth_methods": ["basic_password"]}}, "allowed_auth_methods"),
        ({"runtime_sovereignty": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_compliant_isolated_runtime_passes_and_replays_idempotently_with_hash_chain(tmp_path):
    from orchestrator.decision_llm import runtime_sovereignty as RS

    cfg = cfg_mod.load(None, env={})
    cfg["runtime_sovereignty"]["audit_log"] = str(tmp_path / "runtime-sov-audit.jsonl")
    snap = _compliant_snapshot()

    first = RS.verify_and_gate_runtime(
        cfg,
        runtime_snapshot=snap,
        actor={"user": "owner-lead", "role": "lead"},
        run_id="run-sov-001",
    )
    assert first["allowed"] is True
    assert first["run_id"] == "run-sov-001"
    assert first["region"] == "eu-west-1"
    assert first["sharing"] == "owner_only"
    assert first["mfa_verified"] is True
    assert first["idempotent_replay"] is False
    assert first["io_usage"]["network_calls"] == 0

    # Idempotent replay with identical run_id + snapshot digest does not duplicate authorization audit records
    second = RS.verify_and_gate_runtime(
        cfg,
        runtime_snapshot=snap,
        actor={"user": "trainer-1", "role": "trainer"},
        run_id="run-sov-001",
    )
    assert second["allowed"] is True
    assert second["idempotent_replay"] is True
    assert second["attestation_sha256"] == first["attestation_sha256"]

    events = RS.read_and_verify_audit_chain(cfg["runtime_sovereignty"]["audit_log"])
    authorized = [e for e in events if e["event"] == "runtime_authorized"]
    assert len(authorized) == 1
    assert authorized[0]["run_id"] == "run-sov-001"


def test_violations_for_region_sharing_mfa_auth_and_isolation_block_run_fail_closed(tmp_path):
    from orchestrator.decision_llm import runtime_sovereignty as RS

    cfg = cfg_mod.load(None, env={})
    cfg["runtime_sovereignty"]["audit_log"] = str(tmp_path / "runtime-sov-audit.jsonl")
    lead = {"user": "owner-lead", "role": "lead"}

    cases = [
        (_compliant_snapshot(region="us-east-1"), "region_unapproved"),
        (_compliant_snapshot(sharing="org_wide"), "sharing_not_owner_only"),
        (_compliant_snapshot(public_access=True), "public_access_enabled"),
        (
            _compliant_snapshot(
                principals=[
                    {"id": "owner-principal", "role": "owner"},
                    {"id": "guest-principal", "role": "viewer"},
                ]
            ),
            "extra_principals_present",
        ),
        (
            _compliant_snapshot(principals=[{"id": "rogue-principal", "role": "owner"}]),
            "unauthorized_principal",
        ),
        (
            _compliant_snapshot(principals=[{"id": "owner-principal", "role": "editor"}]),
            "principal_role_not_least_privilege_owner",
        ),
        (_compliant_snapshot(mfa_verified=False), "mfa_not_verified"),
        (_compliant_snapshot(auth_method="password_only"), "weak_auth_method"),
        (_compliant_snapshot(dedicated=False), "runtime_not_dedicated"),
        (_compliant_snapshot(project_id="shared-sandbox-project"), "project_mismatch"),
    ]

    for idx, (bad_snap, expected_code) in enumerate(cases):
        with pytest.raises(RS.RuntimeAccessBlockedError) as exc_info:
            RS.verify_and_gate_runtime(
                cfg,
                runtime_snapshot=bad_snap,
                actor=lead,
                run_id=f"run-bad-{idx}",
            )
        assert exc_info.value.reason_code == expected_code

    events = RS.read_and_verify_audit_chain(cfg["runtime_sovereignty"]["audit_log"])
    blocked_codes = {e["reason_code"] for e in events if e["event"] == "runtime_blocked"}
    assert blocked_codes == {code for _, code in cases}
    assert not any(e["event"] == "runtime_authorized" for e in events)


def test_training_gate_and_check_cli_script_block_run_on_sovereignty_failure(tmp_path):
    from orchestrator.decision_llm import runtime_sovereignty as RS

    assert CHECK_SCRIPT.is_file(), "bin/check-runtime-sovereignty.py missing"

    cfg_file = tmp_path / "orch.yaml"
    audit_path = tmp_path / "cli-audit.jsonl"
    snap_ok_path = tmp_path / "attestation-ok.json"
    snap_bad_path = tmp_path / "attestation-bad.json"
    snap_ok_path.write_text(json.dumps(_compliant_snapshot()), encoding="utf-8")
    snap_bad_path.write_text(
        json.dumps(_compliant_snapshot(region="ap-south-1", sharing="link_anyone", mfa_verified=False)),
        encoding="utf-8",
    )

    cfg_file.write_text(
        yaml.safe_dump(
            {
                "repos": [{"slug": "den", "chief": "DEN", "repo": "COPUR/daily-ev-news-agent", "enabled": True, "test_runner": "manifest"}],
                "runtime_sovereignty": {
                    "audit_log": str(audit_path),
                    "attestation_file": str(snap_ok_path),
                },
            }
        ),
        encoding="utf-8",
    )

    env = {"PYTHONPATH": str(ROOT / "src")}

    # Direct in-process run_cli coverage for success, blocked (rc=2), and RBAC/policy error (rc=3)
    rc_direct_ok, rep_direct_ok = RS.run_cli(
        [
            "--config",
            str(cfg_file),
            "--snapshot",
            str(snap_ok_path),
            "--run-id",
            "direct-ok",
            "--actor-user",
            "owner-lead",
            "--actor-role",
            "lead",
        ],
        env={},
    )
    assert rc_direct_ok == 0 and rep_direct_ok["allowed"] is True

    rc_direct_bad, rep_direct_bad = RS.run_cli(
        [
            "--config",
            str(cfg_file),
            "--snapshot",
            str(snap_bad_path),
            "--run-id",
            "direct-bad",
            "--actor-user",
            "owner-lead",
            "--actor-role",
            "lead",
        ],
        env={},
    )
    assert rc_direct_bad == 2 and rep_direct_bad["reason_code"] == "region_unapproved"

    rc_direct_rbac, rep_direct_rbac = RS.run_cli(
        [
            "--config",
            str(cfg_file),
            "--snapshot",
            str(snap_ok_path),
            "--run-id",
            "direct-rbac",
            "--actor-user",
            "viewer-1",
            "--actor-role",
            "viewer",
        ],
        env={},
    )
    assert rc_direct_rbac == 3 and rep_direct_rbac["reason_code"] == "policy_or_rbac_error"

    # 1. CLI passes with exit 0 on compliant snapshot
    proc_ok = subprocess.run(
        [
            sys.executable,
            str(CHECK_SCRIPT),
            "--config",
            str(cfg_file),
            "--snapshot",
            str(snap_ok_path),
            "--run-id",
            "cli-run-ok",
            "--actor-user",
            "owner-lead",
            "--actor-role",
            "lead",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr + proc_ok.stdout
    payload_ok = json.loads(proc_ok.stdout)
    assert payload_ok["allowed"] is True
    assert payload_ok["region"] == "eu-west-1"

    # 2. CLI blocks with exit non-zero on non-compliant snapshot
    proc_bad = subprocess.run(
        [
            sys.executable,
            str(CHECK_SCRIPT),
            "--config",
            str(cfg_file),
            "--snapshot",
            str(snap_bad_path),
            "--run-id",
            "cli-run-bad",
            "--actor-user",
            "owner-lead",
            "--actor-role",
            "lead",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc_bad.returncode == 2
    payload_bad = json.loads(proc_bad.stdout)
    assert payload_bad["allowed"] is False
    assert payload_bad["reason_code"] == "region_unapproved"

    # 3. Rented training execution is blocked before starting any session when runtime sovereignty fails
    cfg = cfg_mod.load(path=cfg_file, env={})
    cfg["runtime_sovereignty"]["enforce_on_training"] = True
    cfg["runtime_sovereignty"]["attestation_file"] = str(snap_bad_path)
    ds = _make_verified_dataset(tmp_path)
    job = training.TrainingJob(
        run_id="train-sov-blocked",
        dataset_path=ds["jsonl_path"],
        manifest_path=ds["manifest_path"],
        base_model="Qwen3.5-9B",
        estimated_units=8.0,
    )
    fake_adapter = training.FakeTrainingAdapter(cfg["training"])
    with pytest.raises(RS.RuntimeAccessBlockedError) as exc_train:
        activities.run_training_activity(
            cfg,
            actor={"user": "trainer-1", "role": "trainer"},
            job=job,
            adapter=fake_adapter,
        )
    assert exc_train.value.reason_code == "region_unapproved"
    assert fake_adapter.runs == {}
    assert fake_adapter.stopped_sessions == []

    # And succeeds cleanly once compliant runtime snapshot is configured
    cfg["runtime_sovereignty"]["attestation_file"] = str(snap_ok_path)
    res_train = activities.run_training_activity(
        cfg,
        actor={"user": "trainer-1", "role": "trainer"},
        job=job,
        adapter=fake_adapter,
    )
    assert res_train.status == "succeeded"


def test_rbac_io_budget_missing_snapshot_and_audit_tamper_detection(tmp_path):
    from orchestrator.decision_llm import runtime_sovereignty as RS

    cfg = cfg_mod.load(None, env={})
    audit_path = tmp_path / "sec-audit.jsonl"
    cfg["runtime_sovereignty"]["audit_log"] = str(audit_path)
    snap = _compliant_snapshot()

    # Unprivileged viewer / release-manager / anonymous denied
    for bad_actor in (None, {"user": "v", "role": "viewer"}, {"user": "rm", "role": "release-manager"}):
        with pytest.raises(PermissionError):
            RS.verify_and_gate_runtime(cfg, runtime_snapshot=snap, actor=bad_actor, run_id="run-rbac")

    # Missing or corrupt attestation snapshot file fails closed
    cfg["runtime_sovereignty"]["attestation_file"] = str(tmp_path / "does-not-exist.json")
    with pytest.raises(RS.RuntimeAccessBlockedError) as exc_missing:
        RS.verify_and_gate_runtime(
            cfg,
            runtime_snapshot=None,
            actor={"user": "orch-1", "role": "orchestrator"},
            run_id="run-missing",
        )
    assert exc_missing.value.reason_code == "attestation_missing"

    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_text("{not-json", encoding="utf-8")
    cfg["runtime_sovereignty"]["attestation_file"] = str(corrupt_path)
    with pytest.raises(RS.RuntimeAccessBlockedError) as exc_corrupt:
        RS.verify_and_gate_runtime(
            cfg,
            runtime_snapshot=None,
            actor={"user": "orch-1", "role": "orchestrator"},
            run_id="run-corrupt",
        )
    assert exc_corrupt.value.reason_code == "attestation_corrupt"

    list_json_path = tmp_path / "list.json"
    list_json_path.write_text("[1, 2, 3]", encoding="utf-8")
    cfg["runtime_sovereignty"]["attestation_file"] = str(list_json_path)
    with pytest.raises(RS.RuntimeAccessBlockedError) as exc_list:
        RS.verify_and_gate_runtime(
            cfg,
            runtime_snapshot=None,
            actor={"user": "orch-1", "role": "orchestrator"},
            run_id="run-list",
        )
    assert exc_list.value.reason_code == "attestation_corrupt"

    # Disabled policy, empty principals, and malformed principal entry also fail closed
    cfg_dis = cfg_mod.load(None, env={})
    cfg_dis["runtime_sovereignty"]["audit_log"] = str(tmp_path / "dis-audit.jsonl")
    cfg_dis["runtime_sovereignty"]["enabled"] = False
    with pytest.raises(RS.RuntimeAccessBlockedError) as exc_dis:
        RS.verify_and_gate_runtime(
            cfg_dis,
            runtime_snapshot=snap,
            actor={"user": "owner-lead", "role": "lead"},
            run_id="run-dis",
        )
    assert exc_dis.value.reason_code == "policy_disabled"

    cfg_dis["runtime_sovereignty"]["enabled"] = True
    for bad_princ in ([], ["not-a-dict"]):
        with pytest.raises(RS.RuntimeAccessBlockedError) as exc_princ:
            RS.verify_and_gate_runtime(
                cfg_dis,
                runtime_snapshot=_compliant_snapshot(principals=bad_princ),  # type: ignore[arg-type]
                actor={"user": "owner-lead", "role": "lead"},
                run_id="run-bad-princ",
            )
        assert exc_princ.value.reason_code == "unauthorized_principal"

    # I/O budget overrun fails closed
    cfg["runtime_sovereignty"]["io_budget"]["max_writes"] = 0
    with pytest.raises(RS.RuntimeAccessBlockedError) as exc_budget:
        RS.verify_and_gate_runtime(
            cfg,
            runtime_snapshot=snap,
            actor={"user": "owner-lead", "role": "lead"},
            run_id="run-budget",
        )
    assert exc_budget.value.reason_code == "io_budget_exceeded"

    # Audit chain tamper detection fails closed
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["reason_code"] = "forged"
    lines[0] = json.dumps(tampered, sort_keys=True)
    audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(RS.RuntimeSovereigntyError, match="audit chain broken"):
        RS.read_and_verify_audit_chain(audit_path)
