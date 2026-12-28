"""RED-first TDD tests for PLT-268: config-derived per-family schedules, Gate-A-passable BA drafts, and AGY_EFFORT."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import pathlib
import subprocess

import pytest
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
    assert fams == ("PLT", "DEN", "CON", "OPF", "MSF", "LEND", "CBDC")
    assert "PLT-BA" not in fams and "BDAT-BA" not in fams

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
        return subprocess.CompletedProcess(cmd, 0, stdout=f"RESULT_FILE={res_file}\n", stderr="")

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
