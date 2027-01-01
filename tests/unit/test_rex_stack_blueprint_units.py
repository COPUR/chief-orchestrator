"""Red-first TDD unit and journey tests for ORCH-79:
Draft blueprint: Rex + Tailscale + agy session stack for our orchestrator
(docs-only blueprint, Mermaid architecture, zero-open-port hardening, templates,
Turkish summary, Java 25 Spring Boot + PostgreSQL BIAN Chatlon validation slice,
decisions D1-D5, and fail-closed owner install-approval gate).

Trace: ORCH-79 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-79
Gherkin: features/backlog/orch_79.feature
"""

from __future__ import annotations

import ast
import asyncio
import copy
import hashlib
import json
import pathlib
import shutil
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import auth, config as cfg_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_79.feature"
BLUEPRINT_DIR = ROOT / "docs" / "blueprints" / "rex-tailscale-agy"


def _copy_blueprint_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    dst = tmp_path / "blueprint-copy"
    shutil.copytree(BLUEPRINT_DIR, dst)
    return dst


def test_orch_79_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_79.feature missing"
    raw_text = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw_text)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-79", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-79"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw_text
    assert "handles that input" not in raw_text


def test_single_loader_rex_stack_blueprint_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    rb = cfg["rex_stack_blueprint"]
    assert rb["enabled"] is True
    assert rb["docs_only"] is True
    assert rb["allow_open_firewall_ports"] is False
    assert rb["require_owner_approval_for_install"] is True
    assert rb["allow_install_execution"] is False
    assert rb["install_loop_started"] is False
    assert rb["validation_slice_name"] == "Chatlon"
    assert rb["validation_stack"] == "java25-springboot-postgresql"
    assert rb["decisions_required"] == ["D1", "D2", "D3", "D4", "D5"]
    assert rb["blueprint_dir"].endswith("docs/blueprints/rex-tailscale-agy")
    assert rb["packs_dir"].endswith("var/blueprints/rex-tailscale-agy")
    assert rb["audit_log"].endswith("var/blueprints/rex-tailscale-agy-audit.jsonl")
    assert rb["io_budget"]["max_network_calls"] == 0

    custom_dir = tmp_path / "bp"
    custom_packs = tmp_path / "bp-packs"
    custom_audit = tmp_path / "bp-audit.jsonl"
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_REX_BLUEPRINT_DIR": str(custom_dir),
            "CHIEF_REX_BLUEPRINT_PACKS_DIR": str(custom_packs),
            "CHIEF_REX_BLUEPRINT_AUDIT_LOG": str(custom_audit),
            "CHIEF_REX_BLUEPRINT_REQUIRE_OWNER_APPROVAL": "true",
            "CHIEF_REX_BLUEPRINT_ALLOW_INSTALL": "true",
        },
    )
    assert cfg_env["rex_stack_blueprint"]["blueprint_dir"] == str(custom_dir)
    assert cfg_env["rex_stack_blueprint"]["packs_dir"] == str(custom_packs)
    assert cfg_env["rex_stack_blueprint"]["audit_log"] == str(custom_audit)
    assert cfg_env["rex_stack_blueprint"]["allow_install_execution"] is True

    for bad_env in (
        {"CHIEF_REX_BLUEPRINT_ALLOW_INSTALL": "maybe"},
        {"CHIEF_REX_BLUEPRINT_REQUIRE_OWNER_APPROVAL": "false"},
        {"CHIEF_REX_BLUEPRINT_REQUIRE_OWNER_APPROVAL": "maybe"},
    ):
        with pytest.raises(cfg_mod.ConfigError):
            cfg_mod.load(None, env=bad_env)

    invalid_patches = [
        ({"rex_stack_blueprint": {"enabled": False}}, "rex_stack_blueprint.enabled"),
        ({"rex_stack_blueprint": {"docs_only": False}}, "docs_only"),
        ({"rex_stack_blueprint": {"allow_open_firewall_ports": True}}, "allow_open_firewall_ports"),
        ({"rex_stack_blueprint": {"require_owner_approval_for_install": False}}, "require_owner_approval_for_install"),
        ({"rex_stack_blueprint": {"install_loop_started": True}}, "install_loop_started"),
        ({"rex_stack_blueprint": {"validation_slice_name": "GoDemo"}}, "validation_slice_name"),
        ({"rex_stack_blueprint": {"validation_stack": "golang"}}, "validation_stack"),
        ({"rex_stack_blueprint": {"decisions_required": ["D1", "D2"]}}, "decisions_required"),
        ({"rex_stack_blueprint": {"blueprint_dir": ""}}, "blueprint_dir"),
        ({"rex_stack_blueprint": {"packs_dir": "  "}}, "packs_dir"),
        ({"rex_stack_blueprint": {"audit_log": ""}}, "audit_log"),
        ({"rex_stack_blueprint": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"rex_stack_blueprint": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_temporal_journey_verifies_committed_blueprint_mermaid_templates_turkish_summary_and_chatlon_bian_slice(
    tmp_path,
):
    from orchestrator import rex_stack_blueprint as RSB

    assert BLUEPRINT_DIR.is_dir(), "docs/blueprints/rex-tailscale-agy directory missing"
    readme_path = BLUEPRINT_DIR / "README.md"
    tr_path = BLUEPRINT_DIR / "OZET.tr.md"
    assert readme_path.is_file(), "README.md blueprint missing"
    assert tr_path.is_file(), "OZET.tr.md Turkish summary missing"

    # Real Mermaid parser check against README.md
    mermaid_tool = ROOT / "tools" / "mermaid-check"
    if (mermaid_tool / "node_modules").exists():
        proc = subprocess.run(
            ["node", "check.mjs", str(readme_path)],
            cwd=mermaid_tool,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert json.loads(proc.stdout.strip().splitlines()[-1])["failed"] == 0

    # Real subprocess execution of templates/gate-guard.py (safe vs forbidden commands)
    guard_py = BLUEPRINT_DIR / "templates" / "gate-guard.py"
    assert guard_py.is_file(), "templates/gate-guard.py missing"

    ok_proc = subprocess.run(
        [sys.executable, str(guard_py)],
        input=json.dumps({"tool": "run_command", "command": "pytest -q"}),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert ok_proc.returncode == 0

    for blocked_cmd in (
        "ufw allow 7297/tcp",
        "rex server --listen 0.0.0.0:7297",
        "mvn test -D" + "skipTests=true",
        "gh pr merge 42",
        "sudo bash setup-agy-in-rex.sh install",
    ):
        deny_proc = subprocess.run(
            [sys.executable, str(guard_py)],
            input=json.dumps({"tool": "run_command", "command": blocked_cmd}),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert deny_proc.returncode != 0, f"gate-guard.py should reject {blocked_cmd!r}"

    cfg = cfg_mod.load(
        None,
        env={
            "CHIEF_REX_BLUEPRINT_PACKS_DIR": str(tmp_path / "packs"),
            "CHIEF_REX_BLUEPRINT_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
        },
    )
    rb_cfg = cfg["rex_stack_blueprint"]
    actor = {"user": "chief-plt", "role": "orchestrator"}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            tq = f"orch79-test-{uuid.uuid4().hex[:8]}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with Worker(
                    env.client,
                    task_queue=tq,
                    workflows=[RSB.RexStackBlueprintWorkflow],
                    activities=[RSB.verify_rex_stack_blueprint_activity],
                    activity_executor=pool,
                ):
                    return await env.client.execute_workflow(
                        RSB.RexStackBlueprintWorkflow.run,
                        {
                            "rb_cfg": rb_cfg,
                            "pack_id": "orch-79-rex-tailscale-agy-v1",
                            "actor": actor,
                        },
                        id=f"orch79-wf-{uuid.uuid4().hex[:8]}",
                        task_queue=tq,
                    )

    res = asyncio.run(_run())
    assert res["status"] == "verified_docs_only_blueprint"
    assert res["idempotent_replay"] is False
    assert res["install_and_validation_loop_status"] == "not_started"
    assert res["install_authorized"] is False
    assert res["decisions_verified"] == ["D1", "D2", "D3", "D4", "D5"]
    assert res["validation_slice"]["name"] == "Chatlon"
    assert res["validation_slice"]["stack"] == "java25-springboot-postgresql"
    assert res["validation_slice"]["bian_encoded"] is True
    assert res["io_usage"]["network_calls"] == 0
    assert len(res["blueprint_sha256"]) == 64

    stored = RSB.read_blueprint_pack(
        rb_cfg,
        pack_id="orch-79-rex-tailscale-agy-v1",
        actor={"user": "trainer-1", "role": "trainer"},
    )
    assert stored["blueprint_sha256"] == res["blueprint_sha256"]
    chain = RSB.verify_audit_chain(rb_cfg, actor=actor)
    assert chain["valid"] is True
    assert chain["entries"] == 1


def test_negative_open_firewall_ports_missing_templates_go_slice_premature_install_and_idempotency(tmp_path):
    from orchestrator import rex_stack_blueprint as RSB

    base_cfg = cfg_mod.load(
        None,
        env={
            "CHIEF_REX_BLUEPRINT_PACKS_DIR": str(tmp_path / "packs"),
            "CHIEF_REX_BLUEPRINT_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
        },
    )["rex_stack_blueprint"]
    actor = {"user": "chief-plt", "role": "orchestrator"}

    # 1. Unsafe pack_id
    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.verify_and_store_blueprint_pack(base_cfg, pack_id="../bad", actor=actor)
    assert exc.value.code == "invalid_pack_id"

    # 2. Missing template file
    bp_missing = _copy_blueprint_dir(tmp_path / "case-missing")
    (bp_missing / "templates" / "init.lua").unlink()
    cfg_missing = copy.deepcopy(base_cfg)
    cfg_missing["blueprint_dir"] = str(bp_missing)
    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.verify_and_store_blueprint_pack(cfg_missing, pack_id="missing-tpl", actor=actor)
    assert exc.value.code == "missing_blueprint_artifact"

    # 3. Open firewall port / 0.0.0.0 bind in init.lua
    bp_open = _copy_blueprint_dir(tmp_path / "case-open-port")
    (bp_open / "templates" / "init.lua").write_text('listen = "0.0.0.0:7297"\n', encoding="utf-8")
    cfg_open = copy.deepcopy(base_cfg)
    cfg_open["blueprint_dir"] = str(bp_open)
    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.verify_and_store_blueprint_pack(cfg_open, pack_id="open-port", actor=actor)
    assert exc.value.code == "open_firewall_or_public_bind_forbidden"

    # 4. Missing owner decision D5 in README
    bp_no_d5 = _copy_blueprint_dir(tmp_path / "case-no-d5")
    readme_txt = (bp_no_d5 / "README.md").read_text(encoding="utf-8").replace("D5", "DX")
    (bp_no_d5 / "README.md").write_text(readme_txt, encoding="utf-8")
    cfg_no_d5 = copy.deepcopy(base_cfg)
    cfg_no_d5["blueprint_dir"] = str(bp_no_d5)
    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.verify_and_store_blueprint_pack(cfg_no_d5, pack_id="no-d5", actor=actor)
    assert exc.value.code == "missing_required_blueprint_content"

    # 5. Prematurely claiming install loop started
    bp_started = _copy_blueprint_dir(tmp_path / "case-started")
    readme_started = (bp_started / "README.md").read_text(encoding="utf-8") + "\ninstall_loop_status: installed_on_host\n"
    (bp_started / "README.md").write_text(readme_started, encoding="utf-8")
    cfg_started = copy.deepcopy(base_cfg)
    cfg_started["blueprint_dir"] = str(bp_started)
    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.verify_and_store_blueprint_pack(cfg_started, pack_id="started", actor=actor)
    assert exc.value.code == "unapproved_install_claim_forbidden"

    # 6. Invalid JSON in agy-hooks.json
    bp_bad_json = _copy_blueprint_dir(tmp_path / "case-bad-json")
    (bp_bad_json / "templates" / "agy-hooks.json").write_text("{not-json", encoding="utf-8")
    cfg_bad_json = copy.deepcopy(base_cfg)
    cfg_bad_json["blueprint_dir"] = str(bp_bad_json)
    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.verify_and_store_blueprint_pack(cfg_bad_json, pack_id="bad-json", actor=actor)
    assert exc.value.code == "invalid_hooks_template"

    # 7. Idempotent replay vs conflict on same pack_id
    first = RSB.verify_and_store_blueprint_pack(base_cfg, pack_id="idem-bp-01", actor=actor)
    replay = RSB.verify_and_store_blueprint_pack(base_cfg, pack_id="idem-bp-01", actor=actor)
    assert replay["idempotent_replay"] is True
    assert replay["blueprint_sha256"] == first["blueprint_sha256"]
    assert RSB.verify_audit_chain(base_cfg, actor=actor)["entries"] == 1

    bp_modified = _copy_blueprint_dir(tmp_path / "case-modified")
    (bp_modified / "OZET.tr.md").write_text(
        (bp_modified / "OZET.tr.md").read_text(encoding="utf-8") + "\n<!-- extra note -->\n",
        encoding="utf-8",
    )
    cfg_modified = copy.deepcopy(base_cfg)
    cfg_modified["blueprint_dir"] = str(bp_modified)
    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.verify_and_store_blueprint_pack(cfg_modified, pack_id="idem-bp-01", actor=actor)
    assert exc.value.code == "pack_id_conflict"


def test_owner_install_approval_gate_d1_to_d5_rbac_tamper_detection_io_budget_and_hygiene(tmp_path):
    from orchestrator import rex_stack_blueprint as RSB

    cfg = cfg_mod.load(
        None,
        env={
            "CHIEF_REX_BLUEPRINT_PACKS_DIR": str(tmp_path / "packs"),
            "CHIEF_REX_BLUEPRINT_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
        },
    )
    rb_cfg = cfg["rex_stack_blueprint"]
    lead = {"user": "eng-lead", "role": "lead"}
    orch = {"user": "chief-plt", "role": "orchestrator"}
    viewer = {"user": "auditor", "role": "viewer"}

    assert auth.can("lead", "blueprint.rex.verify") is True
    assert auth.can("lead", "blueprint.rex.read") is True
    assert auth.can("lead", "blueprint.rex.install_authorize") is True
    assert auth.can("orchestrator", "blueprint.rex.verify") is True
    assert auth.can("orchestrator", "blueprint.rex.read") is True
    assert auth.can("orchestrator", "blueprint.rex.install_authorize") is False
    assert auth.can("trainer", "blueprint.rex.read") is True
    assert auth.can("viewer", "blueprint.rex.read") is False

    with pytest.raises(PermissionError):
        RSB.verify_and_store_blueprint_pack(rb_cfg, pack_id="rbac-deny", actor=viewer)
    with pytest.raises(PermissionError):
        RSB.assert_install_loop_authorized(rb_cfg, pack_id="rbac-deny", owner_approval={}, actor=orch)

    stored = RSB.verify_and_store_blueprint_pack(rb_cfg, pack_id="approval-gate-pack", actor=lead)

    valid_owner_approval = {
        "approved_by": "platform-owner",
        "approved_by_role": "owner",
        "approver_kind": "human",
        "decision": "approve_rex_stack_install_and_validation_loop",
        "approved_decisions": {"D1": "tailnet_only", "D2": "telegram_and_rex", "D3": "keep_last_8", "D4": "fail_closed_hooks", "D5": "chatlon_java25_bian"},
        "blueprint_sha256": stored["blueprint_sha256"],
    }

    # Blocked by default while allow_install_execution is false
    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.assert_install_loop_authorized(
            rb_cfg,
            pack_id="approval-gate-pack",
            owner_approval=valid_owner_approval,
            actor=lead,
        )
    assert exc.value.code == "install_blocked_pending_owner_approval"

    enabled_cfg = copy.deepcopy(rb_cfg)
    enabled_cfg["allow_install_execution"] = True

    for patch, expected_code in (
        ({"approver_kind": "model", "approved_by": "gemini-bot"}, "model_approver_forbidden"),
        ({"approved_by": "eng-lead"}, "self_approval_forbidden"),
        ({"approved_by_role": "lead"}, "invalid_owner_approval"),
        ({"approved_decisions": {"D1": "ok", "D2": "ok"}}, "incomplete_owner_decisions"),
        ({"blueprint_sha256": "0" * 64}, "approval_digest_mismatch"),
    ):
        bad_app = copy.deepcopy(valid_owner_approval)
        bad_app.update(patch)
        with pytest.raises(RSB.RexStackBlueprintError) as exc:
            RSB.assert_install_loop_authorized(
                enabled_cfg,
                pack_id="approval-gate-pack",
                owner_approval=bad_app,
                actor=lead,
            )
        assert exc.value.code == expected_code

    ok = RSB.assert_install_loop_authorized(
        enabled_cfg,
        pack_id="approval-gate-pack",
        owner_approval=valid_owner_approval,
        actor=lead,
    )
    assert ok["install_authorized"] is True
    assert ok["approved_decision_keys"] == ["D1", "D2", "D3", "D4", "D5"]

    # Tamper detection on pack and audit log
    pack_file = tmp_path / "packs" / "approval-gate-pack.json"
    tampered = json.loads(pack_file.read_text(encoding="utf-8"))
    tampered["install_and_validation_loop_status"] = "started"
    pack_file.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.read_blueprint_pack(rb_cfg, pack_id="approval-gate-pack", actor=lead)
    assert exc.value.code == "pack_tampered"

    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.read_blueprint_pack(rb_cfg, pack_id="missing-pack", actor=lead)
    assert exc.value.code == "pack_not_found"

    audit_file = tmp_path / "audit.jsonl"
    audit_file.write_text(
        audit_file.read_text(encoding="utf-8").replace("approval-gate-pack", "tampered", 1),
        encoding="utf-8",
    )
    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.verify_audit_chain(rb_cfg, actor=lead)
    assert exc.value.code == "audit_chain_tampered"

    # I/O budget fail-closed
    tight_cfg = copy.deepcopy(rb_cfg)
    tight_cfg["io_budget"]["max_writes"] = 0
    with pytest.raises(RSB.RexStackBlueprintError) as exc:
        RSB.verify_and_store_blueprint_pack(tight_cfg, pack_id="budget-exceeded", actor=lead)
    assert exc.value.code == "io_budget_exceeded"

    # Static hygiene: zero os.environ reads and zero network client imports
    mod_src = (ROOT / "src" / "orchestrator" / "rex_stack_blueprint.py").read_text(encoding="utf-8")
    tree = ast.parse(mod_src)
    assert "os.environ" not in mod_src
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in {"requests", "httpx", "urllib", "socket"}
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in {"requests", "httpx", "urllib", "socket"}
