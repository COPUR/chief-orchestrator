"""Red-first TDD unit and Temporal journey tests for ORCH-84 (linked to ORCH-82 & ORCH-81):
Gemini task intake in the Linux VM: Gemini drafts Kaneo cards, short ORDERS v2 files,
and 7-segment business-readable Temporal workflow IDs from the BA mapping chain;
EL validates and approves; Orchestrator dispatches via ORCH-82 routed VM dispatch.

Trace: ORCH-84 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-84 / UC-PLT-01 / PLT-FS-01 / PLT-F01
Gherkin: features/backlog/orch_84.feature
"""

from __future__ import annotations

import ast
import asyncio
import copy
import hashlib
import json
import pathlib
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import auth, config as cfg_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_84.feature"


def _sample_ba_chain(**overrides) -> dict:
    base = {
        "family": "PLT",
        "repository": "COPUR/EV_PNC_simulator",
        "card_key": "PLT-95",
        "title": "Containerized OCPI tariff replay check",
        "scope": "Verify OCPI 2.2.1 tariff snapshot replay inside CI container without live hub calls.",
        "use_case_id": "UC-PLT-36",
        "feature_set_id": "PLT-FS-06",
        "feature_id": "PLT-F44",
        "gherkin_path": "features/plt/44_ocpi_tariff_replay.feature",
        "use_case_slug": "ocpi-cpo-simulator",
        "feature_set_slug": "evpnc-platform-infra",
        "mvp_slug": "mvp-1",
        "feature_slug": "ocpi-tariff-replay",
        "version_slug": "v01",
        "activity_slug": "run-tariff-check",
        "band": "S2",
        "capability_tier": "medium",
        "effort": "medium",
        "cosmic_cfp": 8,
        "story_points": 3,
    }
    base.update(overrides)
    return base


def _make_isolated_cfg(tmp_path: pathlib.Path, *, intake_enabled: bool, vm_enabled: bool) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    secret_file = tmp_path / "kaneo.env"
    test_cred = "-".join(("dummy", "kaneo", "cred", "two"))
    secret_file.write_text(f"KANEO_API_KEY={test_cred}\n", encoding="utf-8")
    hold_dir = tmp_path / "holds"
    hold_dir.mkdir(parents=True, exist_ok=True)

    cfg = cfg_mod.load(
        None,
        env={
            "CHIEF_VM_TASK_INTAKE_ENABLED": "true" if intake_enabled else "false",
            "CHIEF_VM_TASK_INTAKE_DRAFTS_DIR": str(tmp_path / "drafts"),
            "CHIEF_VM_TASK_INTAKE_ORDERS_DIR": str(tmp_path / "orders"),
            "CHIEF_VM_TASK_INTAKE_AUDIT_LOG": str(tmp_path / "intake-audit.jsonl"),
            "CHIEF_VM_DISPATCH_RECEIPTS_DIR": str(tmp_path / "receipts"),
            "CHIEF_VM_DISPATCH_AUDIT_LOG": str(tmp_path / "vm-dispatch-audit.jsonl"),
        },
    )
    cfg = copy.deepcopy(cfg)
    cfg["vm_dispatch"]["enabled"] = vm_enabled
    cfg["vm_dispatch"]["hold_dir"] = str(hold_dir)
    cfg["vm_dispatch"]["state_file"] = str(tmp_path / "idempotency.json")
    cfg["vm_dispatch"]["result_dir"] = str(tmp_path / "results")
    cfg["vm_dispatch"]["kaneo_secret_file"] = str(secret_file)
    return cfg


def _write_agy_result(tmp_path: pathlib.Path, filename: str, payload: dict) -> pathlib.Path:
    out_dir = tmp_path / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / filename
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def test_orch_84_gherkin_feature_parses_with_ba_traceability_chain():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_84.feature missing"
    raw_text = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw_text)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@ORCH-84",
        "@UC-ORCH-BACKLOG",
        "@ORCH-FS-BACKLOG",
        "@ORCH-F-84",
        "@UC-PLT-01",
        "@PLT-FS-01",
        "@PLT-F01",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw_text
    assert "handles that input" not in raw_text


def test_single_loader_vm_task_intake_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    vti = cfg["vm_task_intake"]
    assert vti["enabled"] is False, "vm_task_intake must default to False"
    assert vti["require_el_approval"] is True
    assert vti["gemini_cli_path"] == "/opt/agent-host/bin/agy"
    assert vti["drafts_dir"].endswith("var/vm_task_intake/drafts")
    assert vti["orders_dir"].endswith("var/vm_task_intake/orders")
    assert vti["audit_log"].endswith("var/vm_task_intake/audit.jsonl")
    assert vti["approval_wait_timeout_s"] == 3600
    assert vti["io_budget"]["max_network_calls"] == 0

    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_VM_TASK_INTAKE_ENABLED": "true",
            "CHIEF_VM_TASK_INTAKE_DRAFTS_DIR": str(tmp_path / "d"),
            "CHIEF_VM_TASK_INTAKE_ORDERS_DIR": str(tmp_path / "o"),
            "CHIEF_VM_TASK_INTAKE_AUDIT_LOG": str(tmp_path / "a.jsonl"),
        },
    )
    assert cfg_env["vm_task_intake"]["enabled"] is True
    assert cfg_env["vm_task_intake"]["drafts_dir"] == str(tmp_path / "d")
    assert cfg_env["vm_task_intake"]["orders_dir"] == str(tmp_path / "o")
    assert cfg_env["vm_task_intake"]["audit_log"] == str(tmp_path / "a.jsonl")

    with pytest.raises(cfg_mod.ConfigError, match="CHIEF_VM_TASK_INTAKE_ENABLED"):
        cfg_mod.load(None, env={"CHIEF_VM_TASK_INTAKE_ENABLED": "maybe"})

    invalid_patches = [
        ({"vm_task_intake": {"enabled": "yes"}}, "vm_task_intake.enabled"),
        ({"vm_task_intake": {"require_el_approval": False}}, "require_el_approval"),
        ({"vm_task_intake": {"gemini_cli_path": "limactl shell agent-host"}}, "gemini_cli_path"),
        ({"vm_task_intake": {"drafts_dir": ""}}, "drafts_dir"),
        ({"vm_task_intake": {"orders_dir": "  "}}, "orders_dir"),
        ({"vm_task_intake": {"audit_log": ""}}, "audit_log"),
        ({"vm_task_intake": {"approval_wait_timeout_s": 0}}, "approval_wait_timeout_s"),
        ({"vm_task_intake": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"vm_task_intake": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_temporal_journey_gemini_drafts_el_approves_via_signal_and_orchestrator_dispatches_via_orch82(tmp_path):
    from orchestrator import vm_task_intake as VTI

    cfg = _make_isolated_cfg(tmp_path, intake_enabled=True, vm_enabled=True)
    secret_val = "-".join(("dummy", "kaneo", "cred", "two"))

    result_file = _write_agy_result(
        tmp_path,
        "PLT-95-ok.json",
        {
            "family": "PLT",
            "order": str(tmp_path / "orders" / "backlog-plt-plt_95.md"),
            "exit_code": 0,
            "conversation_id": "conv-plt-95",
            "status": "ok",
            "result": {"summary": f"dispatched cleanly; secret={secret_val}"},
        },
    )

    gemini_calls: list[dict] = []
    created_cards: list[dict] = []
    dispatch_cmds: list[list[str]] = []
    kaneo_comments: list[str] = []

    def fake_gemini_drafter(ba_input: dict) -> dict:
        gemini_calls.append(dict(ba_input))
        return {
            "summary": f"Drafted card for {ba_input['card_key']} (cred={secret_val})",
            "acceptance_bullets": [
                "Verify tariff replay against pinned contract",
                "Fail closed on invalid tariff timestamp",
            ],
        }

    def fake_kaneo_card_creator(card_payload: dict) -> dict:
        created_cards.append(dict(card_payload))
        return {"task_id": "task-plt-95-kaneo", "ok": True}

    def fake_dispatch_runner(cmd, *, timeout):
        dispatch_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout=str(result_file) + "\n", stderr="")

    def fake_kaneo_poster(base_url, api_key, card_or_task, comment_text):
        assert api_key == secret_val
        kaneo_comments.append(comment_text)
        return {"ok": True}

    VTI.set_vm_task_intake_hooks(
        gemini_drafter=fake_gemini_drafter,
        kaneo_card_creator=fake_kaneo_card_creator,
        dispatch_runner=fake_dispatch_runner,
        kaneo_poster=fake_kaneo_poster,
        verified_namespaces={"fam-plt", "orch", "fam-den"},
    )
    try:
        drafter_actor = {"user": "gemini-vm-drafter", "role": "orchestrator"}
        el_actor = {"user": "el-validator", "role": "lead"}

        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                tq = f"orch84-test-{uuid.uuid4().hex[:8]}"
                wf_id = "/plt/ocpi-cpo-simulator/evpnc-platform-infra/mvp-1/ocpi-tariff-replay/v01/run-tariff-check"
                with ThreadPoolExecutor(max_workers=2) as pool:
                    async with Worker(
                        env.client,
                        task_queue=tq,
                        workflows=[VTI.VmGeminiTaskIntakeWorkflow],
                        activities=[
                            VTI.draft_vm_task_intake_activity,
                            VTI.validate_vm_task_intake_activity,
                            VTI.dispatch_approved_vm_task_intake_activity,
                        ],
                        activity_executor=pool,
                    ):
                        handle = await env.client.start_workflow(
                            VTI.VmGeminiTaskIntakeWorkflow.run,
                            {
                                "cfg": cfg,
                                "ba_chain": _sample_ba_chain(),
                                "attempt_key": "try1",
                                "drafter_actor": drafter_actor,
                                "dispatch_actor": drafter_actor,
                            },
                            id=wf_id,
                            task_queue=tq,
                        )
                        # Poll query until draft stage reaches awaiting_el_decision
                        for _ in range(30):
                            st = await handle.query(VTI.VmGeminiTaskIntakeWorkflow.intake_status)
                            if st["stage"] == "awaiting_el_decision":
                                break
                            await asyncio.sleep(0.02)
                        assert st["draft_id"] != ""
                        assert st["approved"] is False
                        # Before EL approval, zero order files exist in orders_dir
                        assert not list((tmp_path / "orders").glob("*.md"))

                        await handle.signal(
                            VTI.VmGeminiTaskIntakeWorkflow.el_decision,
                            {
                                "decision": "approve",
                                "notes": "BA mapping chain and readable workflow ID verified by EL",
                                "actor": el_actor,
                            },
                        )
                        return await handle.result()

        out = asyncio.run(_run())
        assert out["status"] == "DISPATCHED"
        assert out["approved"] is True
        assert out["target_namespace"] == "fam-plt"
        assert out["task_queue"] == "chief-plt"
        assert out["workflow_id"] == "/plt/ocpi-cpo-simulator/evpnc-platform-infra/mvp-1/ocpi-tariff-replay/v01/run-tariff-check"
        assert out["kaneo_task_id"] == "task-plt-95-kaneo"
        assert out["dispatch_receipt_id"] != ""

        order_md = pathlib.Path(out["order_path"])
        card_md = pathlib.Path(out["card_spec_path"])
        assert order_md.is_file()
        assert card_md.is_file()
        order_txt = order_md.read_text(encoding="utf-8")
        assert "ORDERS v2" in order_txt
        assert "Card: PLT-95" in order_txt
        assert "UseCaseId: UC-PLT-36" in order_txt
        assert secret_val not in order_txt
        assert secret_val not in card_md.read_text(encoding="utf-8")
        assert secret_val not in json.dumps(out)
        assert secret_val not in json.dumps(created_cards)

        assert len(gemini_calls) == 1
        assert len(created_cards) == 1
        assert dispatch_cmds == [["/opt/agent-host/bin/agy_dispatch.sh", "PLT", str(order_md)]]

        stored = VTI.read_vm_task_intake_draft(
            cfg["vm_task_intake"],
            draft_id=out["draft_id"],
            actor={"user": "trainer-1", "role": "trainer"},
        )
        assert stored["status"] == "DISPATCHED"
        chain = VTI.verify_vm_task_intake_audit_chain(cfg["vm_task_intake"], actor=el_actor)
        assert chain["valid"] is True
        assert chain["entries"] == 3
    finally:
        VTI.clear_vm_task_intake_hooks()


def test_feature_flag_off_el_rejection_unapproved_dispatch_block_and_idempotent_stages(tmp_path):
    from orchestrator import vm_task_intake as VTI

    drafter = {"user": "gemini-vm", "role": "orchestrator"}
    el = {"user": "el-reviewer", "role": "lead"}

    # 1. Default-off flag fails closed before drafting
    cfg_off = _make_isolated_cfg(tmp_path / "off", intake_enabled=False, vm_enabled=False)
    with pytest.raises(VTI.VmTaskIntakeError) as exc_off:
        VTI.draft_vm_task_intake(
            cfg_off,
            ba_chain=_sample_ba_chain(),
            attempt_key="off1",
            verified_namespaces={"fam-plt"},
            actor=drafter,
        )
    assert exc_off.value.code == "intake_disabled"

    # 2. Unapproved draft cannot be dispatched
    cfg_on = _make_isolated_cfg(tmp_path / "on", intake_enabled=True, vm_enabled=False)
    d1 = VTI.draft_vm_task_intake(
        cfg_on,
        ba_chain=_sample_ba_chain(),
        attempt_key="idem1",
        verified_namespaces={"fam-plt"},
        actor=drafter,
    )
    assert d1["status"] == "DRAFT_PENDING_EL_VALIDATION"
    assert d1["idempotent_replay"] is False

    # Idempotent re-draft with same attempt_key
    d1_replay = VTI.draft_vm_task_intake(
        cfg_on,
        ba_chain=_sample_ba_chain(),
        attempt_key="idem1",
        verified_namespaces={"fam-plt"},
        actor=drafter,
    )
    assert d1_replay["idempotent_replay"] is True
    assert d1_replay["draft_id"] == d1["draft_id"]

    with pytest.raises(VTI.VmTaskIntakeError) as exc_unapp:
        VTI.dispatch_approved_vm_task_intake(
            cfg_on,
            draft_id=d1["draft_id"],
            verified_namespaces={"fam-plt"},
            actor=drafter,
        )
    assert exc_unapp.value.code == "unapproved_draft_dispatch_forbidden"

    # 3. EL rejection records REJECTED_BY_EL, writes zero order files, and blocks dispatch
    d_rej = VTI.draft_vm_task_intake(
        cfg_on,
        ba_chain=_sample_ba_chain(card_key="PLT-96"),
        attempt_key="rej1",
        verified_namespaces={"fam-plt"},
        actor=drafter,
    )
    rej_out = VTI.validate_vm_task_intake(
        cfg_on,
        draft_id=d_rej["draft_id"],
        decision="reject",
        notes="Scope needs splitting before intake",
        actor=el,
    )
    assert rej_out["status"] == "REJECTED_BY_EL"
    assert not list((tmp_path / "on" / "orders").glob("*.md"))
    with pytest.raises(VTI.VmTaskIntakeError) as exc_rej:
        VTI.dispatch_approved_vm_task_intake(
            cfg_on,
            draft_id=d_rej["draft_id"],
            verified_namespaces={"fam-plt"},
            actor=drafter,
        )
    assert exc_rej.value.code == "unapproved_draft_dispatch_forbidden"

    # 4. Approval + dry-run dispatch (vm_dispatch.enabled=False) + idempotent replays
    app1 = VTI.validate_vm_task_intake(
        cfg_on,
        draft_id=d1["draft_id"],
        decision="approve",
        notes="Approved by EL",
        actor=el,
    )
    app2 = VTI.validate_vm_task_intake(
        cfg_on,
        draft_id=d1["draft_id"],
        decision="approve",
        notes="Approved by EL",
        actor=el,
    )
    assert app1["idempotent_replay"] is False
    assert app2["idempotent_replay"] is True

    disp1 = VTI.dispatch_approved_vm_task_intake(
        cfg_on,
        draft_id=d1["draft_id"],
        verified_namespaces={"fam-plt"},
        actor=drafter,
    )
    disp2 = VTI.dispatch_approved_vm_task_intake(
        cfg_on,
        draft_id=d1["draft_id"],
        verified_namespaces={"fam-plt"},
        actor=drafter,
    )
    assert disp1["mode"] == "legacy_dry_run"
    assert disp1["idempotent_replay"] is False
    assert disp2["idempotent_replay"] is True


def test_separation_of_duties_rbac_forbidden_directives_tamper_detection_io_budget_and_hygiene(tmp_path):
    from orchestrator import namespace_migration as NM
    from orchestrator import vm_task_intake as VTI

    cfg = _make_isolated_cfg(tmp_path, intake_enabled=True, vm_enabled=False)
    orch_actor = {"user": "gemini-vm", "role": "orchestrator"}
    lead_same = {"user": "same-person", "role": "lead"}
    lead_other = {"user": "distinct-el", "role": "lead"}
    viewer = {"user": "auditor", "role": "viewer"}

    # RBAC matrix: only lead can validate; orchestrator & lead can draft & dispatch; trainer can read
    assert auth.can("orchestrator", "vm.intake.draft") is True
    assert auth.can("orchestrator", "vm.intake.validate") is False
    assert auth.can("orchestrator", "vm.intake.dispatch") is True
    assert auth.can("lead", "vm.intake.draft") is True
    assert auth.can("lead", "vm.intake.validate") is True
    assert auth.can("lead", "vm.intake.dispatch") is True
    assert auth.can("trainer", "vm.intake.read") is True
    assert auth.can("viewer", "vm.intake.draft") is False

    with pytest.raises(PermissionError):
        VTI.draft_vm_task_intake(
            cfg,
            ba_chain=_sample_ba_chain(),
            attempt_key="v1",
            verified_namespaces={"fam-plt"},
            actor=viewer,
        )

    # Self-approval forbidden even if drafter had lead role
    d_same = VTI.draft_vm_task_intake(
        cfg,
        ba_chain=_sample_ba_chain(card_key="PLT-97"),
        attempt_key="same1",
        verified_namespaces={"fam-plt"},
        actor=lead_same,
    )
    with pytest.raises(PermissionError):
        VTI.validate_vm_task_intake(
            cfg,
            draft_id=d_same["draft_id"],
            decision="approve",
            notes="orchestrator trying to approve",
            actor=orch_actor,
        )
    with pytest.raises(VTI.VmTaskIntakeError) as exc_self:
        VTI.validate_vm_task_intake(
            cfg,
            draft_id=d_same["draft_id"],
            decision="approve",
            notes="same user trying to self-approve",
            actor=lead_same,
        )
    assert exc_self.value.code == "self_approval_forbidden"

    # Forbidden governance bypass directives (auto_approve / auto_merge / auto_deploy) rejected fail-closed
    for bad_flag in ("auto_approve", "auto_merge", "auto_deploy"):
        with pytest.raises(VTI.VmTaskIntakeError) as exc_gov:
            VTI.draft_vm_task_intake(
                cfg,
                ba_chain=_sample_ba_chain(**{bad_flag: True}),
                attempt_key=f"gov-{bad_flag}",
                verified_namespaces={"fam-plt"},
                actor=orch_actor,
            )
        assert exc_gov.value.code == "forbidden_governance_directive"

    # Card key inside workflow slug fails closed via ORCH-81 readable workflow ID enforcement
    with pytest.raises(NM.NamespaceMigrationError) as exc_wf:
        VTI.draft_vm_task_intake(
            cfg,
            ba_chain=_sample_ba_chain(feature_slug="plt-97"),
            attempt_key="badwf1",
            verified_namespaces={"fam-plt"},
            actor=orch_actor,
        )
    assert exc_wf.value.code == "invalid_readable_workflow_id"

    # Tamper detection on stored draft and audit chain
    VTI.validate_vm_task_intake(
        cfg,
        draft_id=d_same["draft_id"],
        decision="approve",
        notes="distinct EL approved",
        actor=lead_other,
    )
    draft_path = tmp_path / "drafts" / f"{d_same['draft_id']}.json"
    tampered = json.loads(draft_path.read_text(encoding="utf-8"))
    tampered["status"] = "TAMPERED"
    draft_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(VTI.VmTaskIntakeError) as exc_tamp:
        VTI.read_vm_task_intake_draft(cfg["vm_task_intake"], draft_id=d_same["draft_id"], actor=lead_other)
    assert exc_tamp.value.code == "draft_tampered"

    aud_path = tmp_path / "intake-audit.jsonl"
    aud_path.write_text(aud_path.read_text(encoding="utf-8").replace("PLT", "DEN", 1), encoding="utf-8")
    with pytest.raises(VTI.VmTaskIntakeError) as exc_aud:
        VTI.verify_vm_task_intake_audit_chain(cfg["vm_task_intake"], actor=lead_other)
    assert exc_aud.value.code == "audit_chain_tampered"

    # I/O budget fail-closed
    tight = copy.deepcopy(cfg)
    tight["vm_task_intake"]["io_budget"]["max_writes"] = 0
    with pytest.raises(VTI.VmTaskIntakeError) as exc_io:
        VTI.draft_vm_task_intake(
            tight,
            ba_chain=_sample_ba_chain(card_key="PLT-98"),
            attempt_key="budget1",
            verified_namespaces={"fam-plt"},
            actor=orch_actor,
        )
    assert exc_io.value.code == "io_budget_exceeded"

    # Static hygiene & Linux VM portability check
    mod_src = (ROOT / "src" / "orchestrator" / "vm_task_intake.py").read_text(encoding="utf-8")
    tree = ast.parse(mod_src)
    assert "os.environ" not in mod_src
    for bad_tok in ("limactl", "/Users/", "keychain", "osascript"):
        assert bad_tok not in mod_src
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in {"requests", "httpx", "urllib", "socket"}
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in {"requests", "httpx", "urllib", "socket"}
