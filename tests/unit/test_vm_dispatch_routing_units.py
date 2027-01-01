"""Red-first TDD unit and Temporal journey tests for ORCH-82 (linked to ORCH-81):
Orchestrator Linux VM chief order dispatch step via /opt/agent-host/bin/agy_dispatch.sh
wired to per-family Temporal namespace routing, business-readable workflow IDs,
default-off flag, hold/stop markers, Kaneo + Temporal recording, idempotent retries,
and secret redaction.

Trace: ORCH-82 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-82 / UC-PLT-01 / PLT-FS-01 / PLT-F01
Gherkin: features/backlog/orch_82.feature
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

from orchestrator import auth, config as cfg_mod, vm_dispatch

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_82.feature"


def _make_isolated_cfg(tmp_path: pathlib.Path, *, vm_enabled: bool) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    secret_file = tmp_path / "kaneo.env"
    test_cred = "-".join(("dummy", "kaneo", "cred", "one"))
    secret_file.write_text(f"KANEO_API_KEY={test_cred}\n", encoding="utf-8")
    hold_dir = tmp_path / "holds"
    hold_dir.mkdir(parents=True, exist_ok=True)

    cfg = cfg_mod.load(
        None,
        env={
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


def test_orch_82_gherkin_feature_parses_with_ba_traceability_chain():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_82.feature missing"
    raw_text = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw_text)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@ORCH-82",
        "@UC-ORCH-BACKLOG",
        "@ORCH-FS-BACKLOG",
        "@ORCH-F-82",
        "@UC-PLT-01",
        "@PLT-FS-01",
        "@PLT-F01",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw_text
    assert "handles that input" not in raw_text


def test_single_loader_vm_dispatch_routing_defaults_env_family_parity_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    assert cfg["vm_dispatch"]["enabled"] is False, "vm_dispatch must stay default off"
    fams = set(cfg["vm_dispatch"]["families"])
    assert {"ORCH", "PLT", "DEN", "SMD", "XBF", "PLT-BA", "BDAT-BA"} <= fams

    vdr = cfg["vm_dispatch_routing"]
    assert vdr["enabled"] is True
    assert vdr["use_case_slug"] == "vm-chief-dispatch"
    assert vdr["feature_set_slug"] == "linux-agent-host"
    assert vdr["mvp_slug"] == "mvp-1"
    assert vdr["feature_slug"] == "agy-order-dispatch"
    assert vdr["version_slug"] == "v01"
    assert vdr["receipts_dir"].endswith("var/vm_dispatch/receipts")
    assert vdr["audit_log"].endswith("var/vm_dispatch/routing-audit.jsonl")
    assert vdr["io_budget"]["max_network_calls"] == 0

    custom_rec = tmp_path / "rec"
    custom_aud = tmp_path / "aud.jsonl"
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_VM_DISPATCH_RECEIPTS_DIR": str(custom_rec),
            "CHIEF_VM_DISPATCH_AUDIT_LOG": str(custom_aud),
        },
    )
    assert cfg_env["vm_dispatch_routing"]["receipts_dir"] == str(custom_rec)
    assert cfg_env["vm_dispatch_routing"]["audit_log"] == str(custom_aud)

    invalid_patches = [
        ({"vm_dispatch_routing": {"enabled": False}}, "vm_dispatch_routing.enabled"),
        ({"vm_dispatch_routing": {"use_case_slug": "BAD_UPPER"}}, "use_case_slug"),
        ({"vm_dispatch_routing": {"mvp_slug": "v1"}}, "mvp_slug"),
        ({"vm_dispatch_routing": {"version_slug": "1.0"}}, "version_slug"),
        ({"vm_dispatch_routing": {"receipts_dir": ""}}, "receipts_dir"),
        ({"vm_dispatch_routing": {"audit_log": "  "}}, "audit_log"),
        ({"vm_dispatch_routing": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"vm_dispatch_routing": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_temporal_journey_dispatches_via_agy_dispatch_in_family_namespace_records_kaneo_and_masks_secrets(tmp_path):
    from orchestrator import vm_dispatch_routing as VDR

    cfg = _make_isolated_cfg(tmp_path, vm_enabled=True)
    secret_val = "-".join(("dummy", "kaneo", "cred", "one"))
    order_file = tmp_path / "backlog-plt-sample.md"
    order_file.write_text("Card: PLT-99\nCapabilityTier: medium\n", encoding="utf-8")

    result_file = _write_agy_result(
        tmp_path,
        "PLT-ok.json",
        {
            "family": "PLT",
            "order": str(order_file),
            "exit_code": 0,
            "conversation_id": "conv-plt-82",
            "status": "ok",
            "result": {"summary": f"completed cleanly; token={secret_val}"},
        },
    )

    executed_cmds: list[list[str]] = []
    kaneo_comments: list[str] = []

    def fake_runner(cmd, *, timeout):
        executed_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout=str(result_file) + "\n", stderr="")

    def fake_kaneo_poster(base_url, api_key, card_or_task, comment_text):
        assert api_key == secret_val
        kaneo_comments.append(comment_text)
        return {"ok": True}

    wf_id = VDR.build_vm_dispatch_workflow_id(cfg["vm_dispatch_routing"], family="PLT")
    assert wf_id == "/plt/vm-chief-dispatch/linux-agent-host/mvp-1/agy-order-dispatch/v01/execute-order"

    VDR.set_vm_dispatch_routing_hooks(
        runner=fake_runner,
        kaneo_poster=fake_kaneo_poster,
        verified_namespaces={"fam-plt", "orch", "fam-den"},
    )
    try:
        actor = {"user": "chief-plt", "role": "orchestrator"}

        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                tq = f"orch82-test-{uuid.uuid4().hex[:8]}"
                with ThreadPoolExecutor(max_workers=2) as pool:
                    async with Worker(
                        env.client,
                        task_queue=tq,
                        workflows=[VDR.VmChiefOrderDispatchWorkflow],
                        activities=[VDR.execute_routed_vm_dispatch_activity],
                        activity_executor=pool,
                    ):
                        return await env.client.execute_workflow(
                            VDR.VmChiefOrderDispatchWorkflow.run,
                            {
                                "cfg": cfg,
                                "family": "PLT",
                                "order_path": str(order_file),
                                "card_key": "ORCH-82",
                                "attempt_key": "try1",
                                "conversation_id": "conv-plt-82",
                                "workflow_id": wf_id,
                                "actor": actor,
                            },
                            id=wf_id,
                            task_queue=tq,
                        )

        res = asyncio.run(_run())
        assert res["status"] == "ok"
        assert res["target_namespace"] == "fam-plt"
        assert res["task_queue"] == "chief-plt"
        assert res["workflow_id"] == wf_id
        assert res["conversation_id"] == "conv-plt-82"
        assert res["kaneo_recorded"] is True
        assert res["idempotent_replay"] is False
        assert executed_cmds == [["/opt/agent-host/bin/agy_dispatch.sh", "PLT", str(order_file), "conv-plt-82"]]
        assert len(kaneo_comments) == 1
        assert secret_val not in kaneo_comments[0]
        assert secret_val not in json.dumps(res)

        receipt = VDR.read_dispatch_receipt(
            cfg["vm_dispatch_routing"],
            receipt_id=res["receipt_id"],
            actor={"user": "trainer-1", "role": "trainer"},
        )
        assert receipt["receipt_sha256"] == res["receipt_sha256"]
        assert secret_val not in json.dumps(receipt)

        chain = VDR.verify_audit_chain(cfg["vm_dispatch_routing"], actor=actor)
        assert chain["valid"] is True
        assert chain["entries"] == 1
    finally:
        VDR.clear_vm_dispatch_routing_hooks()


def test_feature_flag_off_nonzero_exit_non_ok_status_hold_markers_and_idempotent_retry(tmp_path):
    from orchestrator import vm_dispatch_routing as VDR

    actor = {"user": "eng-lead", "role": "lead"}

    # 1. Default flag off -> legacy_dry_run, runner NOT invoked
    cfg_off = _make_isolated_cfg(tmp_path / "off", vm_enabled=False)
    wf_id = VDR.build_vm_dispatch_workflow_id(cfg_off["vm_dispatch_routing"], family="DEN")
    called = []
    dry = VDR.execute_routed_vm_dispatch(
        cfg_off,
        family="DEN",
        order_path="orders/den-dry.md",
        card_key="ORCH-82",
        attempt_key="dry1",
        workflow_id=wf_id,
        verified_namespaces={"fam-den"},
        runner=lambda *a, **kw: called.append(1),
        actor=actor,
    )
    assert dry["mode"] == "legacy_dry_run"
    assert dry["target_namespace"] == "fam-den"
    assert called == []

    # 2. Enabled flag: active hold marker blocks dispatch fail-closed
    cfg_on = _make_isolated_cfg(tmp_path / "on", vm_enabled=True)
    hold_file = pathlib.Path(cfg_on["vm_dispatch"]["hold_dir"]) / "DEN.stop"
    hold_file.write_text("stopped by owner\n", encoding="utf-8")
    with pytest.raises(vm_dispatch.HoldBlockedError):
        VDR.execute_routed_vm_dispatch(
            cfg_on,
            family="DEN",
            order_path="orders/den-held.md",
            card_key="ORCH-82",
            attempt_key="held1",
            workflow_id=wf_id,
            verified_namespaces={"fam-den"},
            runner=lambda *a, **kw: called.append(1),
            actor=actor,
        )
    hold_file.unlink()

    # 3. status != "ok" (even with rc == 0) fails closed as VmDispatchFailure and posts failure to Kaneo
    bad_status_file = _write_agy_result(
        tmp_path / "on",
        "DEN-badstatus.json",
        {
            "family": "DEN",
            "order": "orders/den-bad.md",
            "exit_code": 0,
            "conversation_id": "conv-bad",
            "status": "error",
            "result": {"detail": "status_not_ok"},
        },
    )
    fail_comments: list[str] = []
    with pytest.raises(vm_dispatch.VmDispatchFailure):
        VDR.execute_routed_vm_dispatch(
            cfg_on,
            family="DEN",
            order_path="orders/den-bad.md",
            card_key="ORCH-82",
            attempt_key="bad1",
            workflow_id=wf_id,
            verified_namespaces={"fam-den"},
            runner=lambda cmd, *, timeout: subprocess.CompletedProcess(cmd, 0, stdout=str(bad_status_file) + "\n", stderr=""),
            kaneo_poster=lambda u, k, c, txt: (fail_comments.append(txt), {"ok": True})[1],
            actor=actor,
        )
    assert len(fail_comments) == 1
    assert "failed" in fail_comments[0]

    # 4. Idempotent retry with same attempt_key runs agy_dispatch.sh only once
    ok_file = _write_agy_result(
        tmp_path / "on",
        "DEN-idem.json",
        {
            "family": "DEN",
            "order": "orders/den-idem.md",
            "exit_code": 0,
            "conversation_id": "conv-idem-82",
            "status": "ok",
            "result": {"done": True},
        },
    )
    run_count = {"n": 0}

    def counting_runner(cmd, *, timeout):
        run_count["n"] += 1
        return subprocess.CompletedProcess(cmd, 0, stdout=str(ok_file) + "\n", stderr="")

    first = VDR.execute_routed_vm_dispatch(
        cfg_on,
        family="DEN",
        order_path="orders/den-idem.md",
        card_key="ORCH-82",
        attempt_key="idem1",
        workflow_id=wf_id,
        verified_namespaces={"fam-den"},
        runner=counting_runner,
        kaneo_poster=lambda *a, **kw: {"ok": True},
        actor=actor,
    )
    second = VDR.execute_routed_vm_dispatch(
        cfg_on,
        family="DEN",
        order_path="orders/den-idem.md",
        card_key="ORCH-82",
        attempt_key="idem1",
        workflow_id=wf_id,
        verified_namespaces={"fam-den"},
        runner=counting_runner,
        kaneo_poster=lambda *a, **kw: {"ok": True},
        actor=actor,
    )
    assert run_count["n"] == 1
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert second["conversation_id"] == "conv-idem-82"


def test_rbac_orch81_agentops_archive_guard_tamper_detection_io_budget_and_hygiene(tmp_path):
    from orchestrator import namespace_migration as NM
    from orchestrator import vm_dispatch_routing as VDR

    cfg = _make_isolated_cfg(tmp_path, vm_enabled=True)
    lead = {"user": "eng-lead", "role": "lead"}
    viewer = {"user": "auditor", "role": "viewer"}

    assert auth.can("lead", "vm.dispatch.execute") is True
    assert auth.can("lead", "vm.dispatch.read") is True
    assert auth.can("orchestrator", "vm.dispatch.execute") is True
    assert auth.can("trainer", "vm.dispatch.read") is True
    assert auth.can("viewer", "vm.dispatch.execute") is False

    wf_id = VDR.build_vm_dispatch_workflow_id(cfg["vm_dispatch_routing"], family="ORCH")
    assert wf_id == "/orch/vm-chief-dispatch/linux-agent-host/mvp-1/agy-order-dispatch/v01/execute-order"

    with pytest.raises(PermissionError):
        VDR.execute_routed_vm_dispatch(
            cfg,
            family="ORCH",
            order_path="orders/o.md",
            card_key="ORCH-82",
            attempt_key="rbac1",
            workflow_id=wf_id,
            verified_namespaces={"orch"},
            actor=viewer,
        )

    # Non-readable workflow ID containing card key fails closed via ORCH-81 link
    with pytest.raises(NM.NamespaceMigrationError) as exc:
        VDR.execute_routed_vm_dispatch(
            cfg,
            family="ORCH",
            order_path="orders/o.md",
            card_key="ORCH-82",
            attempt_key="badwf",
            workflow_id="/orch/vm-chief-dispatch/linux-agent-host/mvp-1/orch-82/v01/execute-order",
            verified_namespaces={"orch"},
            actor=lead,
        )
    assert exc.value.code == "invalid_readable_workflow_id"

    ok_file = _write_agy_result(
        tmp_path,
        "ORCH-ok.json",
        {
            "family": "ORCH",
            "order": "orders/o.md",
            "exit_code": 0,
            "conversation_id": "conv-orch-1",
            "status": "ok",
            "result": {"ok": True},
        },
    )
    res = VDR.execute_routed_vm_dispatch(
        cfg,
        family="ORCH",
        order_path="orders/o.md",
        card_key="ORCH-82",
        attempt_key="clean1",
        workflow_id=wf_id,
        verified_namespaces={"orch"},
        runner=lambda cmd, *, timeout: subprocess.CompletedProcess(cmd, 0, stdout=str(ok_file) + "\n", stderr=""),
        kaneo_poster=lambda *a, **kw: {"ok": True},
        actor=lead,
    )
    assert res["target_namespace"] == "orch"

    # Tamper detection on receipt and audit chain
    rec_path = tmp_path / "receipts" / f"{res['receipt_id']}.json"
    tampered = json.loads(rec_path.read_text(encoding="utf-8"))
    tampered["target_namespace"] = "agentops"
    rec_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(VDR.VmDispatchRoutingError) as exc:
        VDR.read_dispatch_receipt(cfg["vm_dispatch_routing"], receipt_id=res["receipt_id"], actor=lead)
    assert exc.value.code == "receipt_tampered"

    aud_path = tmp_path / "vm-dispatch-audit.jsonl"
    aud_path.write_text(aud_path.read_text(encoding="utf-8").replace("orch", "tampered", 1), encoding="utf-8")
    with pytest.raises(VDR.VmDispatchRoutingError) as exc:
        VDR.verify_audit_chain(cfg["vm_dispatch_routing"], actor=lead)
    assert exc.value.code == "audit_chain_tampered"

    # I/O budget fail-closed
    tight_cfg = copy.deepcopy(cfg)
    tight_cfg["vm_dispatch_routing"]["io_budget"]["max_writes"] = 0
    with pytest.raises(VDR.VmDispatchRoutingError) as exc:
        VDR.execute_routed_vm_dispatch(
            tight_cfg,
            family="ORCH",
            order_path="orders/o2.md",
            card_key="ORCH-82",
            attempt_key="budget1",
            workflow_id=wf_id,
            verified_namespaces={"orch"},
            runner=lambda cmd, *, timeout: subprocess.CompletedProcess(cmd, 0, stdout=str(ok_file) + "\n", stderr=""),
            kaneo_poster=lambda *a, **kw: {"ok": True},
            actor=lead,
        )
    assert exc.value.code == "io_budget_exceeded"

    # Static hygiene: zero os.environ reads and zero network client imports
    mod_src = (ROOT / "src" / "orchestrator" / "vm_dispatch_routing.py").read_text(encoding="utf-8")
    tree = ast.parse(mod_src)
    assert "os.environ" not in mod_src
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in {"requests", "httpx", "urllib", "socket"}
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in {"requests", "httpx", "urllib", "socket"}
