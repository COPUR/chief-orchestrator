"""RED-first TDD tests for PLT-268: config-derived per-family schedules, Gate-A-passable BA drafts, and AGY_EFFORT."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import pathlib
import subprocess

import pytest
import yaml
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import chief_feed as CF, config as CFG, gate_a_adapters as GAD, gate_a_automation as GA, gate_a_worker as GAW, vm_dispatch as VMD

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/206_per_family_feed_schedules_and_gate_a_ba_drafts.feature"


def test_feature_206_parses_all_eight_scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 8


def test_config_derived_families_and_idempotent_schedule_ensure_preserves_paused():
    fams = CF.resolve_active_feed_families()
    assert fams == ("PLT", "DEN", "CON", "OPF", "MSF", "LEND", "CBDC", "PLT-BA", "BDAT-BA", "ORCH", "AOUI", "SMD", "XBF", "ELMS", "LP")
    assert "PLT-BA" in fams and "BDAT-BA" in fams

    existing = {
        "chief-feed-plt": {"paused": False, "note": "active"},
        "chief-feed-con": {"paused": True, "note": "owner hold"},
        "chief-feed-plt-ba": {"paused": True, "note": "ba-only paused"},
    }
    created: dict[str, object] = {}

    class _Handle:
        def __init__(self, sid: str):
            self.sid = sid

        async def describe(self):
            if self.sid not in existing:
                raise RuntimeError("NOT_FOUND: schedule not found")
            return existing[self.sid]

    class _FakeClient:
        def get_schedule_handle(self, sid: str):
            return _Handle(sid)

        async def create_schedule(self, sid: str, sched: object):
            created[sid] = sched

    res = asyncio.run(CF.ensure_chief_feed_schedules(_FakeClient(), interval_s=300))
    assert isinstance(res, dict)
    assert "chief-feed-cbdc" in res["created"]
    assert "chief-feed-con" in res["existing_untouched"]
    assert "chief-feed-con" not in created
    assert "chief-feed-plt-ba" not in created
    assert existing["chief-feed-con"]["paused"] is True
    assert existing["chief-feed-con"]["note"] == "owner hold"


def test_missing_chief_workflow_loop_completes_cleanly_with_reason(tmp_path, monkeypatch):
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    def _not_found(wf_id: str) -> dict:
        raise RuntimeError(f"NOT_FOUND: workflow execution not found: {wf_id}")

    CF.set_chief_feed_runtime_hooks(board_querier=_not_found)
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                async with Worker(
                    env.client,
                    task_queue="chief-cbdc-missing",
                    workflows=[CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                    activities=[CF.chief_feed_inspect_board, CF.chief_feed_next_approved_order, CF.chief_feed_enqueue_order, CF.ba_mvp_iteration_generate],
                    activity_executor=ex,
                ):
                    res = await env.client.execute_workflow(
                        CF.ChiefFeedWorkflow.run,
                        {"family": "CBDC", "paused": False},
                        id="/plt/orchestrator/chief-feed/v01/CBDC-missing",
                        task_queue="chief-cbdc-missing",
                    )
                    assert res["idle"] is False
                    assert res["branch"] == "none"
                    assert res["reason"] == "chief_workflow_not_running"

        asyncio.run(_run())
    finally:
        CF.clear_chief_feed_runtime_hooks()


def test_concrete_ba_drafts_for_java_and_node_pass_gate_a_without_unmapped_or_host_paths(tmp_path, monkeypatch):
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")
    monkeypatch.delenv("CHIEF_FEED_BA_REFS_PATH", raising=False)
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))

    reg = GA.RepoRegistry.from_orchestrator_yaml(ROOT / "config/orchestrator.yaml")

    for fam, expected_proj, expected_gherkin_prefix, expected_choreo, expect_java in (
        ("LEND", "ELMS", "src/test/resources/features/lend/", "docs/architecture/README.md", True),
        ("DEN", "DEN", "nodejs/tests/features/den/", "docs/README.md", False),
    ):
        res = CF.generate_ba_mvp_iteration(
            family=fam,
            ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
            intake_dir=orders_dir,
            approvals_path=approvals_path,
            kaneo_creator=lambda family, project, title, description, _ep=expected_proj: {"card_key": f"{_ep}-201", "task_id": f"t-{family.lower()}-201"},
            require_kaneo=True,
        )
        assert res["status"] == "submitted_to_gate_a", res
        assert "unmapped" not in res["UseCaseId"].lower()
        assert "unmapped" not in res["FeatureSetId"].lower()
        assert "unmapped" not in res["FeatureId"].lower()

        order_path = pathlib.Path(res["order_path"])
        card_path = pathlib.Path(res["card_path"])
        order_text = order_path.read_text(encoding="utf-8")
        card_text = card_path.read_text(encoding="utf-8")

        assert len(order_text) <= 1450
        assert "unmapped" not in order_text.lower()
        assert f"Gherkin: {expected_gherkin_prefix}" in order_text
        assert f"ChoreographyRef: {expected_choreo}" in order_text
        assert str(tmp_path) not in order_text
        assert "Java 25" in order_text if expect_java else "Java 25" not in order_text
        assert "```gherkin" in card_text and "@negative" in card_text
        assert GA.check_card_sizing_estimate(card_text)["ok"] is True

        # Gate A parses Family:, target-repo-relative Gherkin backed by embedded card Gherkin, and RepoRegistry
        sha = hashlib.sha256(order_path.read_bytes()).hexdigest()
        draft = GAW._parse_draft_file(order_path, sha)
        assert draft is not None and draft.family == fam
        gaps = GA.evaluate_checklist_gaps(draft, repo_registry=reg)
        assert gaps == [], gaps


def test_unresolvable_ba_mapping_creates_no_drafts_and_sets_ba_status(tmp_path):
    refs = tmp_path / "empty-increments.yaml"
    refs.write_text(
        "version: 1\nfamilies:\n  PLT:\n    repo: COPUR/chief-orchestrator\n    kaneo_project: PLT\n    choreography_ref: docs/architecture/README.md\n    increments: []\n",
        encoding="utf-8",
    )
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    created: list[dict] = []
    res = CF.generate_ba_mvp_iteration(
        family="PLT",
        ba_refs_path=refs,
        intake_dir=orders_dir,
        kaneo_creator=lambda **kw: created.append(kw) or {"card_key": "PLT-999", "task_id": "t"},
        require_kaneo=True,
    )
    assert res["status"] == "ba_mapping_unresolved"
    assert created == []
    assert list(orders_dir.glob("*.md")) == []


def test_bounded_ba_redraft_reuses_kaneo_card_and_parks_when_exhausted(tmp_path, monkeypatch):
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")
    verdicts_path = tmp_path / "gate-a-verdicts.json"
    monkeypatch.setenv("CHIEF_FEED_MAX_BA_REDRAFTS", "2")
    monkeypatch.setenv("GATE_A_VERDICTS_PATH", str(verdicts_path))

    created: list[dict] = []

    def _kaneo(**kw):
        created.append(kw)
        return {"card_key": "OPF-82", "task_id": "t-opf-82"}

    # Initial draft creates OPF-82
    r0 = CF.generate_ba_mvp_iteration(
        family="OPF",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        kaneo_creator=_kaneo,
        require_kaneo=True,
    )
    assert r0["status"] == "submitted_to_gate_a" and len(created) == 1

    # Simulate Gate A BLOCKED on attempt 0 -> redraft 1 reuses OPF-82 (0 new Kaneo cards)
    sha0 = hashlib.sha256(pathlib.Path(r0["order_path"]).read_bytes()).hexdigest()
    verdicts_path.write_text(json.dumps({sha0: {"status": "BLOCKED", "card_key": "OPF-82", "gaps": ["missing_detail"]}}), encoding="utf-8")
    r1 = CF.generate_ba_mvp_iteration(
        family="OPF",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        kaneo_creator=_kaneo,
        require_kaneo=True,
    )
    assert r1["status"] == "submitted_to_gate_a" and r1["card_key"] == "OPF-82"
    assert len(created) == 1

    # Block attempt 1 -> redraft 2 reuses OPF-82
    sha1 = hashlib.sha256(pathlib.Path(r1["order_path"]).read_bytes()).hexdigest()
    verdicts_path.write_text(json.dumps({sha1: {"status": "BLOCKED", "card_key": "OPF-82", "gaps": ["still_blocked"]}}), encoding="utf-8")
    r2 = CF.generate_ba_mvp_iteration(
        family="OPF",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        kaneo_creator=_kaneo,
        require_kaneo=True,
    )
    assert r2["status"] == "submitted_to_gate_a" and len(created) == 1

    # Block attempt 2 -> exhausted!
    sha2 = hashlib.sha256(pathlib.Path(r2["order_path"]).read_bytes()).hexdigest()
    verdicts_path.write_text(json.dumps({sha2: {"status": "BLOCKED", "card_key": "OPF-82", "gaps": ["still_blocked"]}}), encoding="utf-8")
    r3 = CF.generate_ba_mvp_iteration(
        family="OPF",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        kaneo_creator=_kaneo,
        require_kaneo=True,
    )
    assert r3["status"] == "ba_redraft_exhausted" and len(created) == 1


def test_kaneo_lookup_resolves_task_id_and_top_level_columns_and_planned_tasks():
    # Top-level columns + plannedTasks (without "data" wrapper)
    def _fake_get(url: str):
        if "/api/task/t-opf-82" in url:
            return 200, {"id": "t-opf-82", "number": 82, "projectId": "proj-opf"}
        return 200, {
            "columns": [{"tasks": [{"id": "t-den-130", "number": 130}]}],
            "plannedTasks": [{"id": "t-opf-82", "number": 82}],
        }

    assert GAW._resolve_kaneo_task_id("http://127.0.0.1:5173", "k", "proj-den", "DEN-130", getter=_fake_get) == "t-den-130"
    assert GAW._resolve_kaneo_task_id("http://127.0.0.1:5173", "k", "proj-opf", "OPF-82", getter=_fake_get) == "t-opf-82"
    assert GAW._resolve_kaneo_task_id("http://127.0.0.1:5173", "k", "proj-opf", "OPF-82", task_id="t-opf-82", getter=_fake_get) == "t-opf-82"


def test_gate_a_subprocess_adapter_unwraps_json_envelopes_and_fails_closed():
    envelope = json.dumps({"result": '```json\n{"verdict": "APPROVED", "gaps": [], "summary": "ok"}\n```'})
    parsed = GAD._parse_provider_json_verdict(envelope)
    assert parsed["verdict"] == "APPROVED" and parsed["gaps"] == []

    with pytest.raises(ValueError):
        GAD._parse_provider_json_verdict("not json at all")


def test_capability_tier_propagates_to_vm_dispatch_agy_effort(tmp_path):
    res_file = tmp_path / "res.json"
    res_file.write_text(
        json.dumps({"family": "PLT", "order": "o.md", "exit_code": 0, "conversation_id": "c1", "status": "ok", "result": "ok"}),
        encoding="utf-8",
    )
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    seen_env: dict[str, str] = {}

    def _runner(cmd, timeout=60, env=None):
        if env:
            seen_env.update(env)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{res_file}\n", stderr="")

    cfg = {
        "vm_dispatch": {
            "enabled": True,
            "script_path": "/opt/agent-host/bin/agy_dispatch.sh",
            "families": ["PLT"],
            "timeout_s": 60,
            "state_file": str(tmp_path / "idem.json"),
            "hold_dir": str(hold_dir),
            "kaneo_secret_file": "",
            "kaneo_base_url": "http://127.0.0.1:5173",
            "released_cards": [],
        },
        "kaneo": {"expected_owners": {}},
    }
    out = VMD.dispatch_vm_chief_order(
        cfg,
        "PLT",
        "orders/plt-268.md",
        card_key="PLT-268",
        attempt_key="PLT-268:abc123",
        capability_tier="elevated",
        runner=_runner,
        kaneo_poster=lambda *a: {"ok": True},
    )
    assert seen_env.get("AGY_EFFORT") == "medium"
    assert out["capability_tier"] == "elevated"
    assert out["effort"] == "medium"


# ---- PLT-268 Rework R1 RED tests (must fail on eab6273 before fixes) ----


def test_r1_1_default_runner_passes_agy_effort_env_to_real_script(tmp_path):
    script = tmp_path / "stub_dispatch.sh"
    res_file = tmp_path / "out.json"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'cat > "{res_file}" <<EOF\n'
        '{"family":"PLT","order":"o.md","exit_code":0,"conversation_id":"c1","status":"ok","result":"effort=$AGY_EFFORT tier=$CHIEF_CAPABILITY_TIER"}\n'
        "EOF\n"
        f'echo "{res_file}"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    cfg = {
        "vm_dispatch": {
            "enabled": True,
            "script_path": str(script),
            "families": ["PLT"],
            "timeout_s": 30,
            "state_file": str(tmp_path / "idem.json"),
            "hold_dir": str(hold_dir),
            "kaneo_secret_file": "",
            "kaneo_base_url": "http://127.0.0.1:5173",
            "released_cards": [],
        },
        "kaneo": {"expected_owners": {}},
    }
    out = VMD.dispatch_vm_chief_order(
        cfg,
        "PLT",
        "orders/plt-268.md",
        card_key="PLT-268",
        attempt_key="PLT-268:realrunner",
        capability_tier="high",
        kaneo_poster=lambda *a: {"ok": True},
    )
    assert out["result"] == "effort=high tier=high"
    assert out["effort"] == "high"


def test_r1_2_3_4_5_6_ba_order_effort_gates_repo_gherkin_and_novelty_check(tmp_path):
    # Verify all family refs IDs against canonical family schemes
    verified = CF.verify_ba_refs_ids(CFG.chief_feed_env()["ba_refs_path"])
    assert verified["ok"] is False, verified
    assert len(verified.get("missing_specs", [])) == 1, verified
    assert verified["errors"] == verified["missing_specs"], verified
    assert verified["missing_specs"][0].startswith("CBDC: spec missing for use_case_id UC-CB-03")
    for mapped_family in ("PLT", "DEN", "CON", "OPF", "MSF", "LEND"):
        assert CF.verify_ba_refs_ids(CFG.chief_feed_env()["ba_refs_path"], family=mapped_family)["ok"] is True
    assert set(verified["families"]) >= {"PLT", "DEN", "CON", "OPF", "MSF", "LEND", "CBDC"}

    # BA order emits routed CapabilityTier + Effort (!= low) + dependency feature-adoption gate
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")
    family_repo = tmp_path / "den-repo"
    (family_repo / "docs").mkdir(parents=True)
    (family_repo / "docs/README.md").write_text("# DEN\nUC-NEWS-02\n", encoding="utf-8")

    r1 = CF.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        family_repo_root=family_repo,
        kaneo_creator=lambda **kw: {"card_key": "DEN-301", "task_id": "t-den-301"},
        require_kaneo=True,
    )
    assert r1["status"] == "submitted_to_gate_a"
    order_txt = pathlib.Path(r1["order_path"]).read_text(encoding="utf-8")
    assert "CapabilityTier: medium" in order_txt or "CapabilityTier: high" in order_txt
    assert "Effort: medium" in order_txt or "Effort: high" in order_txt
    assert "dependency feature-adoption" in order_txt.lower()

    # Gherkin written idempotently into target family repo relative path
    repo_feat = family_repo / "nodejs/tests/features/den/ev_news_source_dedup_guard.feature"
    assert repo_feat.is_file()

    # find_next_approved_order_for_family reads Effort: when CapabilityTier: is absent
    o_eff = orders_dir / "00-effort-only.md"
    o_eff.write_text("ORDERS v2\nCard: DEN-302\nFamily: DEN\nEffort: high\n", encoding="utf-8")
    sha_eff = hashlib.sha256(o_eff.read_bytes()).hexdigest()
    approvals_path.write_text(json.dumps({"DEN-302": {"order_sha256": sha_eff}}), encoding="utf-8")
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    sel = CF.find_next_approved_order_for_family("DEN", orders_dir=orders_dir, approvals_path=approvals_path, hold_dir=hold_dir)
    assert sel is not None and sel["effort"] == "high" and sel["capability_tier"] == "high"

    # Novelty check skips already-existing family features and returns ba_no_novel_increment when all increments are exhausted
    import yaml as _yaml
    _den_incs = _yaml.safe_load(pathlib.Path(CFG.chief_feed_env()["ba_refs_path"]).read_text(encoding="utf-8"))["families"]["DEN"]["increments"]
    for _inc in _den_incs:
        (family_repo / "nodejs" / "tests" / "features" / "den" / f"{_inc['slug']}.feature").write_text("Feature: existing\n", encoding="utf-8")
    orders_dir2 = tmp_path / "orders2"
    orders_dir2.mkdir()
    r_dup = CF.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir2,
        approvals_path=approvals_path,
        family_repo_root=family_repo,
        kaneo_creator=lambda **kw: (_ for _ in ()).throw(AssertionError("must not create card when no novel increment")),
        require_kaneo=True,
    )
    assert r_dup["status"] == "ba_no_novel_increment"


def test_r1_7_9_10_11_12_retry_503_kaneo_confirm_boot_ensure_gate_a_and_placeholder_redraft(tmp_path, monkeypatch):
    # 7 & 9: Bounded 503 retry + GET TaskId confirmation in create_kaneo_ba_card
    calls: list[tuple[str, str]] = []

    def _flaky_transport(method: str, url: str, body: dict, headers: dict):
        calls.append((method, url))
        if method == "POST" and len(calls) < 3:
            return 503, {"error": "temporarily unavailable"}
        if method == "POST":
            return 201, {"id": "t-confirmed-77", "number": 77}
        return 200, {"id": "t-confirmed-77", "number": 77}

    synth_key = "fake" + "-" + "r1" + "-" + "key" + "-" + "77"
    env_cfg = CFG.chief_feed_env({"CHIEF_FEED_KANEO_API_KEY": synth_key})
    created = CF.create_kaneo_ba_card(
        family="DEN",
        project="DEN",
        title="t",
        description="d",
        env_cfg=env_cfg,
        transport=_flaky_transport,
        confirm_task=True,
    )
    assert created["card_key"] == "DEN-77" and created["task_id"] == "t-confirmed-77"
    assert any(m == "GET" and "t-confirmed-77" in u for m, u in calls)

    # Unconfirmed TaskId (GET returns 404) fails closed
    def _bad_confirm(method: str, url: str, body: dict, headers: dict):
        if method == "POST":
            return 201, {"id": "t-ghost-88", "number": 88}
        return 404, {"error": "not found"}

    with pytest.raises(RuntimeError, match="confirm|verify|404"):
        CF.create_kaneo_ba_card(family="DEN", project="DEN", title="t", description="d", env_cfg=env_cfg, transport=_bad_confirm, confirm_task=True)

    # 8: worker startup helper calls ensure_chief_feed_schedules only on designated queue
    from orchestrator import worker as W

    called_boot: list[str] = []

    async def _fake_ensure(cli):
        called_boot.append("ensured")
        return {"created": [], "existing_untouched": ["chief-feed-con"]}

    monkeypatch.setattr(CF, "ensure_chief_feed_schedules", _fake_ensure)
    asyncio.run(W.maybe_ensure_chief_feed_schedules(object(), {"worker": {"queue": "chief-plt"}}))
    assert called_boot == ["ensured"]
    asyncio.run(W.maybe_ensure_chief_feed_schedules(object(), {"worker": {"queue": "chief-den"}}))
    assert called_boot == ["ensured"]

    # 11: CANONICAL_REPO_MAP includes DEN, MSF, CON and SubprocessProviderAdapter unwraps JSON envelope with timeout < 300s
    assert "DEN" in GA.CANONICAL_REPO_MAP and "MSF" in GA.CANONICAL_REPO_MAP and "CON" in GA.CANONICAL_REPO_MAP
    adapter = GAD.SubprocessProviderAdapter(
        command_template=["fake-cli"],
        timeout_s=400,
        runner=lambda cmd, prompt, t: (0, json.dumps({"result": '```json\n{"gaps": []}\n```'}), ""),
    )
    assert adapter._timeout_s < 300
    draft = GA.CardDraft(
        card_key="DEN-130",
        family="DEN",
        target_repo="COPUR/daily-ev-news-agent",
        order_sha256="a" * 64,
        feature_path="nodejs/tests/features/den/x.feature",
        aidlc_required=False,
        aidlc_evidence_present=False,
        mapping_chain_complete=True,
        card_text="Feature: x\n  Scenario: y\n    Given z\nSize (COSMIC / ISO 19761): 1 E + 1 R = 2 CFP\n",
    )
    role_cfg = GA.RoleModelConfig(provider="p", model="m", effort="high")
    assert adapter.run_checklist(role_cfg, draft) == []

    # 12: Pending draft with placeholder 'unmapped' or missing TaskId is rejected and redrafted reusing card (0 dupes)
    orders_dir = tmp_path / "orders_redraft"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals_redraft.json"
    approvals_path.write_text("{}", encoding="utf-8")
    stale_order = orders_dir / "ba-mvp-opf-opf_82.md"
    stale_order.write_text(
        "ORDERS v2\nCard: OPF-82\nFamily: OPF\nRepository: COPUR/OPF_Agentive_Platform_V4\n"
        "UseCaseId: unmapped - Gate A to assign\nTaskId: t-opf-82\n",
        encoding="utf-8",
    )
    kaneo_calls: list[dict] = []
    r_fix = CF.generate_ba_mvp_iteration(
        family="OPF",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        kaneo_creator=lambda **kw: kaneo_calls.append(kw) or {"card_key": "OPF-999", "task_id": "new"},
        require_kaneo=True,
    )
    assert r_fix["status"] == "submitted_to_gate_a"
    assert r_fix["card_key"] == "OPF-82"
    assert kaneo_calls == []
    assert "unmapped" not in pathlib.Path(r_fix["order_path"]).read_text(encoding="utf-8").lower()


# ---- PLT-268 Rework R2 RED tests (must fail on 8431155 before fixes) ----


def test_r2_1_and_2_prod_activity_resolves_family_repo_root_writes_gherkin_no_doubling_and_checks_novelty(tmp_path, monkeypatch):
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")
    den_repo = tmp_path / "den-repo"
    (den_repo / "docs").mkdir(parents=True)
    (den_repo / "docs/README.md").write_text("# DEN\n- UC-NEWS-02 / DEN-FS-02 / DEN-F02\n", encoding="utf-8")

    monkeypatch.delenv("CHIEF_FEED_BA_REFS_PATH", raising=False)
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_FAMILY_REPO_ROOTS", f"DEN={den_repo}")

    kaneo_calls: list[dict] = []
    CF.set_chief_feed_runtime_hooks(
        kaneo_creator=lambda **kw: kaneo_calls.append(kw) or {"card_key": "DEN-401", "task_id": "t-den-401"}
    )
    try:
        r1 = CF.ba_mvp_iteration_generate({"family": "DEN"})
        assert r1["status"] == "submitted_to_gate_a", r1
        # Written into family repo relative path (no doubled feature_dir, no orchestrator copy)
        expected_feat = den_repo / "nodejs/tests/features/den/ev_news_source_dedup_guard.feature"
        assert expected_feat.is_file()
        assert not (ROOT / "tests/acceptance/features/den").exists()
        assert "nodejs/tests/features/den/nodejs/tests/features/den" not in r1["feature_path"]

        # When all configured DEN increments already exist in family_repo_root, prod-path call returns ba_no_novel_increment
        import yaml as _yaml
        _den_incs = _yaml.safe_load(pathlib.Path(CFG.chief_feed_env()["ba_refs_path"]).read_text(encoding="utf-8"))["families"]["DEN"]["increments"]
        for _inc in _den_incs:
            (den_repo / "nodejs/tests/features/den" / f"{_inc['slug']}.feature").write_text("Feature: existing\n", encoding="utf-8")
        orders_dir2 = tmp_path / "orders2"
        orders_dir2.mkdir()
        monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir2))
        r2 = CF.ba_mvp_iteration_generate({"family": "DEN"})
        assert r2["status"] == "ba_no_novel_increment", r2
        assert len(kaneo_calls) == 1
    finally:
        CF.clear_chief_feed_runtime_hooks()


def test_r2_3_verify_ba_refs_ids_checks_real_family_specs_and_fails_closed(tmp_path):
    # Real DEN spec contains UC-NEWS-02 (not fake UC-DEN-01); MSF contains UC-MSF-07 / MSF-FS-07 / MSF-F08
    den_repo = tmp_path / "den-repo"
    (den_repo / "docs").mkdir(parents=True)
    (den_repo / "docs/spec.md").write_text("UC-NEWS-02\n", encoding="utf-8")
    msf_repo = tmp_path / "msf-repo"
    (msf_repo / "docs").mkdir(parents=True)
    (msf_repo / "docs/spec.md").write_text("UC-MSF-07 MSF-FS-07 MSF-F08\n", encoding="utf-8")

    ok = CF.verify_ba_refs_ids(
        CFG.chief_feed_env()["ba_refs_path"],
        family_repo_roots={"DEN": den_repo, "MSF": msf_repo},
    )
    assert ok["ok"] is False, ok
    assert ok["errors"] == ok["missing_specs"], ok
    for mapped_family, root in (("DEN", den_repo), ("MSF", msf_repo)):
        assert CF.verify_ba_refs_ids(
            CFG.chief_feed_env()["ba_refs_path"],
            family_repo_roots={mapped_family: root},
            family=mapped_family,
        )["ok"] is True

    # Repo missing the configured UC ID must fail closed (0 Kaneo cards, 0 drafts, visible ba_status)
    empty_den = tmp_path / "empty-den"
    (empty_den / "docs").mkdir(parents=True)
    (empty_den / "docs/spec.md").write_text("UC-NEWS-99\n", encoding="utf-8")
    bad = CF.verify_ba_refs_ids(
        CFG.chief_feed_env()["ba_refs_path"],
        family_repo_roots={"DEN": empty_den},
    )
    assert bad["ok"] is False

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    kaneo_calls: list[dict] = []
    res = CF.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        family_repo_root=empty_den,
        kaneo_creator=lambda **kw: kaneo_calls.append(kw) or {"card_key": "DEN-500", "task_id": "t-500"},
        require_kaneo=True,
    )
    assert res["status"] == "ba_spec_id_unverified"
    assert kaneo_calls == []
    assert list(orders_dir.glob("*.md")) == []


def test_r2_4_require_kaneo_fails_closed_on_empty_or_unconfirmed_task_id_create_and_redraft(tmp_path):
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")

    # (a) Create returning empty task_id under require_kaneo=True must fail closed
    with pytest.raises(RuntimeError, match="TaskId|task_id|confirm"):
        CF.generate_ba_mvp_iteration(
            family="DEN",
            ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
            intake_dir=orders_dir,
            approvals_path=approvals_path,
            kaneo_creator=lambda **kw: {"card_key": "DEN-601", "task_id": ""},
            require_kaneo=True,
        )
    assert list(orders_dir.glob("*.md")) == []

    # (b) Redraft reuse with empty TaskId under require_kaneo=True must fail closed
    stale = orders_dir / "ba-mvp-opf-opf_82.md"
    stale.write_text(
        "ORDERS v2\nCard: OPF-82\nFamily: OPF\nRepository: COPUR/OPF_Agentive_Platform_V4\n"
        "UseCaseId: unmapped - Gate A to assign\nTaskId:\n",
        encoding="utf-8",
    )
    res_empty = CF.generate_ba_mvp_iteration(
        family="OPF",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        require_kaneo=True,
    )
    assert res_empty["status"] == "ba_kaneo_task_unconfirmed"

    # (c) Redraft reuse with non-empty but unconfirmed TaskId (404 / number mismatch) fails closed
    stale.write_text(
        "ORDERS v2\nCard: OPF-82\nFamily: OPF\nRepository: COPUR/OPF_Agentive_Platform_V4\n"
        "UseCaseId: unmapped - Gate A to assign\nTaskId: ghost-tid-82\n",
        encoding="utf-8",
    )
    env_cfg = CFG.chief_feed_env(
        {
            "CHIEF_FEED_KANEO_BASE_URL": "http://127.0.0.1:5173",
            "CHIEF_FEED_KANEO_API_KEY": "synth" + "-" + "key" + "-" + "r24",
            "CHIEF_FEED_KANEO_PROJECT_MAP": "OPF=proj-opf",
        }
    )
    res_unconf = CF.generate_ba_mvp_iteration(
        family="OPF",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        require_kaneo=True,
        kaneo_confirmer=lambda tid, ck: CF.confirm_kaneo_task(
            tid, ck, env_cfg=env_cfg, transport=lambda *a: (404, {})
        ),
    )
    assert res_unconf["status"] == "ba_kaneo_task_unconfirmed"

    # (d) create_kaneo_ba_card itself rejects empty TaskId from POST
    with pytest.raises(RuntimeError, match="missing TaskId"):
        CF.create_kaneo_ba_card(
            family="OPF",
            project="OPF",
            title="t",
            description="d",
            env_cfg=env_cfg,
            transport=lambda *a: (201, {"id": "", "number": 82}),
            confirm_task=True,
        )


def test_r2_5_vm_dispatch_fails_closed_without_routed_tier_no_silent_low(tmp_path):
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    cfg = {
        "vm_dispatch": {
            "enabled": True,
            "script_path": "/opt/agent-host/bin/agy_dispatch.sh",
            "families": ["PLT"],
            "timeout_s": 30,
            "state_file": str(tmp_path / "idem.json"),
            "hold_dir": str(hold_dir),
            "kaneo_secret_file": "",
            "kaneo_base_url": "http://127.0.0.1:5173",
            "released_cards": [],
        },
        "kaneo": {"expected_owners": {}},
    }
    called = {"n": 0}

    def _env_runner(cmd, timeout=30, env=None):
        called["n"] += 1
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with pytest.raises(VMD.MissingCapabilityTierError):
        VMD.dispatch_vm_chief_order(
            cfg,
            "PLT",
            "orders/plt-268.md",
            card_key="PLT-268",
            attempt_key="PLT-268:notier",
            runner=_env_runner,
            kaneo_poster=lambda *a: {"ok": True},
        )
    assert called["n"] == 0


def test_r2_6_autonomous_gate_a_end_to_end_draft_to_approval_zero_manual(tmp_path):
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")
    den_repo = tmp_path / "den-repo"
    (den_repo / "docs").mkdir(parents=True)
    (den_repo / "docs/README.md").write_text("# DEN\nUC-NEWS-02\n", encoding="utf-8")

    ba_res = CF.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        family_repo_root=den_repo,
        kaneo_creator=lambda **kw: {"card_key": "DEN-701", "task_id": "t-den-701"},
        require_kaneo=True,
    )
    assert ba_res["status"] == "submitted_to_gate_a"

    order_path = pathlib.Path(ba_res["order_path"])
    sha = hashlib.sha256(order_path.read_bytes()).hexdigest()
    draft = GAW._parse_draft_file(order_path, sha)
    assert draft is not None and draft.card_key == "DEN-701" and draft.family == "DEN"

    repo_reg = GA.RepoRegistry.from_orchestrator_yaml(ROOT / "config/orchestrator.yaml")
    adapter = GAD.SubprocessProviderAdapter(
        command_template=["fake-checker"],
        timeout_s=120,
        runner=lambda cmd, prompt, t: (0, json.dumps({"result": '{"gaps": []}'}), ""),
        repo_registry=repo_reg,
    )
    reg = GA.AdapterRegistry(allow_stub=False)
    reg.register("checker-prov", adapter)
    reg.register("worker-prov", adapter)
    roles = GA.RolesConfig(
        drafter=GA.RoleModelConfig(provider="drafter-prov", model="m-draft", effort="medium"),
        gate_a_checker=GA.RoleModelConfig(provider="checker-prov", model="m-check", effort="high"),
        subagent_worker=GA.RoleModelConfig(provider="worker-prov", model="m-work", effort="medium"),
    )
    comments: list[tuple[str, str]] = []
    out = asyncio.run(
        GA.execute_gate_a(
            GA.GateAChecklistInput(draft=draft, roles=roles, approvals_path=str(approvals_path)),
            registry=reg,
            kaneo_comment=lambda ck, body: comments.append((ck, body)),
        )
    )
    assert out["status"] == "APPROVED", out
    saved = json.loads(approvals_path.read_text(encoding="utf-8"))
    assert saved["DEN-701"]["approved_by"] == GA.APPROVED_BY_GATE_A
    assert saved["DEN-701"]["order_sha256"] == sha
    assert len(comments) == 1 and comments[0][0] == "DEN-701"


def test_r3_1_prod_activity_resolves_family_repo_default_without_roots_env_and_fails_closed_if_missing(tmp_path, monkeypatch):
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")
    ws_root = tmp_path / "ws"
    ws_root.mkdir()

    # CHIEF_FEED_FAMILY_REPO_ROOTS and CHIEF_FEED_BA_FEATURES_DIR are BOTH unset (real prod worker env)
    monkeypatch.delenv("CHIEF_FEED_FAMILY_REPO_ROOTS", raising=False)
    monkeypatch.delenv("CHIEF_FEED_BA_FEATURES_DIR", raising=False)
    monkeypatch.setenv("CHIEF_FEED_WORKSPACE_ROOT", str(ws_root))
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))

    created: list[dict] = []
    CF.set_chief_feed_runtime_hooks(kaneo_creator=lambda **kw: (created.append(kw) or {"card_key": "DEN-801", "task_id": "t-den-801"}))
    try:
        # Missing family checkout -> fail closed, 0 Kaneo cards, 0 drafts
        r_missing = CF.ba_mvp_iteration_generate({"family": "DEN"})
        assert r_missing["status"] == "ba_family_repo_unresolved", r_missing
        assert r_missing["route_via_gate_a"] is False
        assert created == []
        assert list(orders_dir.glob("*.md")) == []

        # Create the default workspace checkout for DEN -> resolves without CHIEF_FEED_FAMILY_REPO_ROOTS
        den_checkout = ws_root / "DEN" / "daily-ev-news-agent"
        (den_checkout / "docs").mkdir(parents=True)
        (den_checkout / "docs/README.md").write_text("# DEN\nUC-NEWS-02\n", encoding="utf-8")

        r_ok = CF.ba_mvp_iteration_generate({"family": "DEN"})
        assert r_ok["status"] == "submitted_to_gate_a", r_ok
        feat_p = den_checkout / "nodejs/tests/features/den/ev_news_source_dedup_guard.feature"
        assert feat_p.is_file()
        assert pathlib.Path(r_ok["feature_path"]) == feat_p
    finally:
        CF.clear_chief_feed_runtime_hooks()


def test_r3_2_verify_all_three_ids_against_specs_fix_plt_ids_and_refs_only_fs_f_rules(tmp_path):
    refs_path = CFG.chief_feed_env()["ba_refs_path"]
    refs = yaml.safe_load(pathlib.Path(refs_path).read_text(encoding="utf-8"))

    # PLT refs IDs must exist on main (not unmerged UC-PLT-143)
    plt_inc = refs["families"]["PLT"]["increments"][0]
    assert plt_inc["use_case_id"] != "UC-PLT-143"
    assert plt_inc["feature_set_id"] != "PLT-FS-94"
    assert plt_inc["feature_id"] != "PLT-F193"

    # Full 3-ID repo (PLT/MSF style: repo defines UC, FS, and F) -> wrong FS or F MUST fail closed even if UC matches
    plt_repo = tmp_path / "plt-repo"
    (plt_repo / "tests/acceptance/features/plt").mkdir(parents=True)
    (plt_repo / "tests/acceptance/features/plt/199_boot.feature").write_text(
        "@UC-PLT-139 @PLT-FS-90 @PLT-F189\nFeature: Boot\n", encoding="utf-8"
    )
    ok_plt = CF.verify_ba_refs_ids(refs_path, family_repo_roots={"PLT": plt_repo}, family="PLT")
    assert ok_plt["ok"] is True, ok_plt

    bad_fs_refs = tmp_path / "bad-fs-refs.yaml"
    bad_fs_refs.write_text(
        "families:\n  PLT:\n    repo: COPUR/chief-orchestrator\n    kaneo_project: PLT\n"
        "    increments:\n      - slug: x\n        use_case_id: UC-PLT-139\n"
        "        feature_set_id: PLT-FS-999\n        feature_id: PLT-F189\n",
        encoding="utf-8",
    )
    bad_fs_res = CF.verify_ba_refs_ids(bad_fs_refs, family_repo_roots={"PLT": plt_repo}, family="PLT")
    assert bad_fs_res["ok"] is False

    # Refs-only FS/F family (DEN/OPF/LEND): valid if FS/F in refs & UC in family specs; fails if UC absent
    den_repo = tmp_path / "den-repo"
    (den_repo / "docs").mkdir(parents=True)
    (den_repo / "docs/README.md").write_text("UC-NEWS-02\n", encoding="utf-8")
    assert CF.verify_ba_refs_ids(refs_path, family_repo_roots={"DEN": den_repo}, family="DEN")["ok"] is True

    den_bad_repo = tmp_path / "den-bad"
    (den_bad_repo / "docs").mkdir(parents=True)
    (den_bad_repo / "docs/README.md").write_text("UC-NEWS-99\n", encoding="utf-8")
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    existing_order = orders_dir / "ba-mvp-den-den_50.md"
    existing_order.write_text("ORIGINAL CONTENT\n", encoding="utf-8")
    r_fail = CF.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=refs_path,
        intake_dir=orders_dir,
        family_repo_root=den_bad_repo,
        require_kaneo=True,
        require_family_checkout=True,
    )
    assert r_fail["status"] == "ba_spec_id_unverified"
    assert existing_order.read_text(encoding="utf-8") == "ORIGINAL CONTENT\n"


def test_r3_3_never_emit_or_refresh_unmapped_until_kaneo_ids_gherkin_and_gates_verified(tmp_path):
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")
    den_repo = tmp_path / "den-repo"
    (den_repo / "docs").mkdir(parents=True)
    (den_repo / "docs/README.md").write_text("UC-NEWS-02\n", encoding="utf-8")

    # Refs without increments under require_kaneo=True must fail closed (never emit "unmapped - Gate A to assign")
    no_inc_refs = tmp_path / "no-inc.yaml"
    no_inc_refs.write_text(
        "families:\n  DEN:\n    repo: COPUR/daily-ev-news-agent\n    kaneo_project: DEN\n    feature_dir: nodejs/tests/features/den\n",
        encoding="utf-8",
    )
    created: list[dict] = []
    res = CF.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=no_inc_refs,
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        family_repo_root=den_repo,
        kaneo_creator=lambda **kw: (created.append(kw) or {"card_key": "DEN-802", "task_id": "t-den-802"}),
        require_kaneo=True,
        require_family_checkout=True,
    )
    assert res["status"] in ("ba_mapping_unresolved", "ba_spec_id_unverified"), res
    assert created == []
    assert list(orders_dir.glob("*.md")) == []


def test_r3_4_gate_a_worker_timeout_headroom_no_transient_quarantine_and_e2e_autonomous_approval(tmp_path):
    from temporalio.testing import WorkflowEnvironment

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")
    q_path = tmp_path / "quarantine.json"
    den_repo = tmp_path / "den-repo"
    (den_repo / "docs").mkdir(parents=True)
    (den_repo / "docs/README.md").write_text("# DEN\nUC-NEWS-02\n", encoding="utf-8")

    ba_res = CF.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=CFG.chief_feed_env()["ba_refs_path"],
        intake_dir=orders_dir,
        approvals_path=approvals_path,
        family_repo_root=den_repo,
        kaneo_creator=lambda **kw: {"card_key": "DEN-808", "task_id": "t-den-808"},
        require_kaneo=True,
    )
    assert ba_res["status"] == "submitted_to_gate_a"
    order_path = pathlib.Path(ba_res["order_path"])
    sha = hashlib.sha256(order_path.read_bytes()).hexdigest()

    cfg_path = tmp_path / "orch.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "kaneo": {"expected_owners": {"pid-den": {"project": "DEN"}}},
                "repos": [{"slug": "den", "chief": "DEN", "repo": "COPUR/daily-ev-news-agent"}],
                "gate_a": {
                    "allow_stub": False,
                    "roles": {
                        "drafter": {"provider": "drafter-p", "model": "m-d", "effort": "medium"},
                        "gate_a_checker": {"provider": "checker-p", "model": "m-c", "effort": "high"},
                        "subagent_worker": {"provider": "worker-p", "model": "m-w", "effort": "medium"},
                    },
                    "providers": {
                        "checker-p": {"command": ["fake-checker"], "timeout_s": 180},
                        "worker-p": {"command": ["fake-worker"], "timeout_s": 180},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    # 1. Transient TimeoutError during process_intake_once must NOT permanently quarantine the valid draft,
    #    and activity_timeout_s passed into GateAChecklistInput must exceed provider timeout_s (>= 300s headroom).
    seen_timeouts: list[int] = []

    class _TimeoutClient:
        async def execute_workflow(self, wf_run, inp, *, id, task_queue):
            seen_timeouts.append(inp.activity_timeout_s)
            raise TimeoutError("Activity task timed out (StartToClose)")

    r_to = asyncio.run(
        GAW.process_intake_once(
            _TimeoutClient(),
            intake_dir=orders_dir,
            approvals_path=approvals_path,
            config_path=cfg_path,
            quarantine_path=q_path,
            wait=True,
        )
    )
    assert seen_timeouts and seen_timeouts[0] >= 300 and seen_timeouts[0] > 180
    assert r_to["quarantined"] == 0
    assert not q_path.exists() or sha not in json.loads(q_path.read_text(encoding="utf-8"))

    # 2. Stale timeout quarantine entry is auto-evicted; full Temporal GateAAutomationWorkflow approves autonomously (0 manual)
    q_path.write_text(json.dumps({sha: "WorkflowFailureError: Activity task timed out"}), encoding="utf-8")
    cfg_data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    reg = GAD.build_adapter_registry_from_config(
        cfg_data,
        runner=lambda cmd, prompt, t: (0, json.dumps({"result": '{"gaps": []}'}), ""),
    )
    comments: list[tuple[str, str]] = []

    def _direct_writer(ap: pathlib.Path, ck: str, osha: str) -> None:
        GA.write_approval_safe(ap, ck, osha)

    async def _run_e2e():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            worker = GAW.build_gate_a_worker(
                env.client,
                config_path=str(cfg_path),
                registry=reg,
                kaneo_comment=lambda ck, body: comments.append((ck, body)),
            )
            GA.set_gate_a_runtime_hooks(approval_writer=_direct_writer)
            async with worker:
                res = await GAW.process_intake_once(
                    env.client,
                    intake_dir=orders_dir,
                    approvals_path=approvals_path,
                    config_path=cfg_path,
                    quarantine_path=q_path,
                    wait=True,
                )
                assert res["quarantined"] == 0
                assert any(x["card_key"] == "DEN-808" and x["status"] == "completed" for x in res["results"])

    try:
        asyncio.run(_run_e2e())
    finally:
        GA.clear_gate_a_runtime_hooks()

    saved = json.loads(approvals_path.read_text(encoding="utf-8"))
    assert saved["DEN-808"]["approved_by"] == GA.APPROVED_BY_GATE_A
    assert saved["DEN-808"]["order_sha256"] == sha
    assert len(comments) == 1 and comments[0][0] == "DEN-808"
