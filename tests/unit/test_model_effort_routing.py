"""RED-first TDD tests for PLT-274: RULE-GOV-05 autonomous fail-closed model & effort routing (Temporal state + ledger, no Redis)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import pathlib

import pytest
import yaml
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/207_model_effort_routing_golden_rule.feature"


class _FakeVisibilityStore:
    """In-memory Temporal visibility + workflow-state store substitute for unit tests."""

    def __init__(self, *, down: bool = False):
        self.records: dict[str, dict] = {}
        self.down = down

    def get(self, card_key: str) -> dict | None:
        if self.down:
            raise ConnectionError("temporal visibility unreachable")
        return self.records.get(card_key.strip().upper())

    def put(self, card_key: str, decision: dict) -> None:
        if self.down:
            raise ConnectionError("temporal visibility unreachable")
        self.records[card_key.strip().upper()] = dict(decision)

    def list_active(self) -> list[dict]:
        if self.down:
            raise ConnectionError("temporal visibility unreachable")
        return [dict(v) for _, v in sorted(self.records.items())]


def test_feature_207_routing_parses_all_ten_scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 11
    assert "redis" not in FEATURE.read_text(encoding="utf-8").lower().replace("without redis", "")


def test_s4_security_receives_higher_tier_than_s1_with_full_attributes_temporal_and_ledger(tmp_path):
    from orchestrator import config as CFG
    from orchestrator import model_routing as MR

    # No Redis routing config or exception class remains
    assert "redis_ttl_s" not in CFG.model_routing_env()
    assert not hasattr(MR, "RoutingRedisUnavailableError")

    vis = _FakeVisibilityStore()
    ledger = MR.AgentEconomicsLedger(tmp_path / "agent_economics.jsonl")

    d_s1 = MR.compute_routing_decision(
        card_key="PLT-901",
        family="PLT",
        role="docs",
        band="S1",
        risk_flags=[],
        prompt_text="secret-free docs prompt",
        visibility_store=vis,
        ledger=ledger,
    )
    d_s4 = MR.compute_routing_decision(
        card_key="PLT-902",
        family="PLT",
        role="reviewer",
        band="S4",
        risk_flags=["security"],
        prompt_text="security review prompt",
        visibility_store=vis,
        ledger=ledger,
    )
    assert MR.tier_rank(d_s4["tier"]) > MR.tier_rank(d_s1["tier"])
    for ck in ("PLT-901", "PLT-902"):
        stored = vis.get(ck)
        assert stored is not None
        memo = MR.build_routing_memo(stored)
        assert memo["card_key"] == ck
        for attr in (
            "thinking_mode", "thinking_budget", "temperature", "max_output_tokens",
            "context_window", "latency_ms", "rate_limit_remaining", "tool_use",
            "provider_available", "Q", "floor", "estimated_cost_per_step", "rationale",
        ):
            assert attr in stored

    records = ledger.read_all()
    assert len(records) == 2
    assert all(len(r["prompt_sha256"]) == 64 for r in records)
    assert "secret-free docs prompt" not in (tmp_path / "agent_economics.jsonl").read_text(encoding="utf-8")


def test_fail_closed_when_missing_routing_decision_invalid_attribute_or_visibility_down(tmp_path):
    from orchestrator import model_routing as MR

    # 1. Missing routing decision in Temporal visibility -> fail closed
    vis_ok = _FakeVisibilityStore()
    with pytest.raises(MR.MissingRoutingDecisionError):
        MR.require_routing_decision("PLT-903", visibility_store=vis_ok)

    # 2. Invalid/missing attribute -> fail closed
    bad = {"card_key": "PLT-904", "model": "m1", "effort": "medium", "max_output_tokens": 0}
    with pytest.raises(MR.InvalidRoutingAttributeError):
        MR.validate_routing_decision(bad)

    # 3. Temporal visibility unreachable -> fail closed (no silent low fallback)
    vis_down = _FakeVisibilityStore(down=True)
    with pytest.raises(MR.RoutingVisibilityUnavailableError):
        MR.require_routing_decision("PLT-905", visibility_store=vis_down)


def test_rework_escalation_and_green_de_escalation_in_temporal_workflow(tmp_path, monkeypatch):
    from orchestrator import model_routing as MR

    upserted: list[list] = []
    monkeypatch.setattr(MR.workflow, "upsert_search_attributes", lambda attrs: upserted.append(list(attrs)))
    vis = _FakeVisibilityStore()
    ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")

    MR.set_routing_runtime_hooks(visibility_store=vis, ledger=ledger)
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                async with Worker(
                    env.client,
                    task_queue="routing-lifecycle",
                    workflows=[MR.RoutingDecisionWorkflow],
                    activities=[MR.routing_compute_decision],
                    activity_executor=ex,
                ):
                    handle = await env.client.start_workflow(
                        MR.RoutingDecisionWorkflow.run,
                        {
                            "card_key": "PLT-906",
                            "family": "PLT",
                            "role": "implementer",
                            "band": "S2",
                            "risk_flags": [],
                            "wait_for_signals": True,
                        },
                        id="/plt/orchestrator/routing-decision/v01/PLT-906",
                        task_queue="routing-lifecycle",
                    )
                    d0: dict = {}
                    for _ in range(40):
                        d0 = await handle.query(MR.RoutingDecisionWorkflow.current_routing)
                        if d0.get("card_key") == "PLT-906":
                            break
                        await asyncio.sleep(0.05)
                    assert d0["card_key"] == "PLT-906"
                    assert d0["effort"] in ("low", "medium", "high")

                    # Escalate via workflow update after 2 failed sound-input rounds
                    d1 = await handle.execute_update(
                        MR.RoutingDecisionWorkflow.apply_escalation,
                        {"failed_rounds": 2, "input_spec_sound": True},
                    )
                    assert MR.tier_rank(d1["tier"]) > MR.tier_rank(d0["tier"])
                    assert d1["escalated"] is True

                    # Green completion signal de-escalates and finishes workflow
                    await handle.signal(MR.RoutingDecisionWorkflow.complete_green)
                    final_res = await handle.result()
                    assert final_res["status"] == "finished"
                    assert final_res["escalated"] is False

        asyncio.run(_run())
    finally:
        MR.clear_routing_runtime_hooks()

    # Verify all 6 search attributes were upserted (Tier, Model, Band, Effort, Thinking, QuotaBand)
    assert len(upserted) >= 2
    assert len(upserted[0]) == 6


def test_temporal_routing_workflow_and_reconcile_schedule_idempotent(tmp_path, monkeypatch):
    from orchestrator import model_routing as MR

    monkeypatch.setattr(MR.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    vis = _FakeVisibilityStore()
    ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")

    # Schedule reconciliation (15m, SKIP, agentops)
    created_scheds: list[str] = []

    class _FakeClient:
        async def create_schedule(self, sid: str, sched: object):
            created_scheds.append(sid)

    sres = asyncio.run(MR.ensure_routing_reconcile_schedule(_FakeClient()))
    assert sres["schedule_id"] == "routing-reconcile"
    assert sres["interval_s"] == 900
    assert sres["overlap_policy"] == "SKIP"
    assert created_scheds == ["routing-reconcile"]

    # Reconcile queued PLT-908 (no decision) and running PLT-909 (2 REQUEST_CHANGES -> escalate once)
    MR.compute_routing_decision(
        card_key="PLT-909", family="PLT", role="implementer", band="S2", risk_flags=[],
        visibility_store=vis, ledger=ledger,
    )
    tier_before = vis.get("PLT-909")["tier"]

    tasks = [
        {"card_key": "PLT-908", "family": "PLT", "role": "implementer", "band": "S2", "state": "queued"},
        {"card_key": "PLT-909", "family": "PLT", "role": "implementer", "band": "S2", "state": "running", "request_changes": 2},
    ]
    r1 = MR.reconcile_routing_tasks(tasks, visibility_store=vis, ledger=ledger)
    tier_after_1 = vis.get("PLT-909")["tier"]
    r2 = MR.reconcile_routing_tasks(tasks, visibility_store=vis, ledger=ledger)
    tier_after_2 = vis.get("PLT-909")["tier"]

    assert vis.get("PLT-908") is not None
    assert MR.tier_rank(tier_after_1) > MR.tier_rank(tier_before)
    assert tier_after_2 == tier_after_1
    assert r1["assigned"] == 1 and r2["assigned"] == 0

    # Temporal time-skipping RoutingDecisionWorkflow (one-shot mode)
    MR.set_routing_runtime_hooks(visibility_store=vis, ledger=ledger)
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                async with Worker(
                    env.client,
                    task_queue="routing-test",
                    workflows=[MR.RoutingDecisionWorkflow],
                    activities=[MR.routing_compute_decision],
                    activity_executor=ex,
                ):
                    out = await env.client.execute_workflow(
                        MR.RoutingDecisionWorkflow.run,
                        {"card_key": "PLT-910", "family": "PLT", "role": "implementer", "band": "S2", "risk_flags": []},
                        id="/plt/orchestrator/routing-decision/v01/PLT-910",
                        task_queue="routing-test",
                    )
                    assert out["card_key"] == "PLT-910" and out["effort"] in ("low", "medium", "high")

        asyncio.run(_run())
    finally:
        MR.clear_routing_runtime_hooks()


def test_nightly_recalibration_and_telegram_turkish_telemetry(tmp_path):
    from orchestrator import model_routing as MR

    ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")
    for i in range(22):
        ledger.append({
            "card_key": f"PLT-{i}", "family": "PLT", "role": "implementer", "model": "model-a", "provider": "prov-a",
            "band": "S2", "effort": "medium", "tier": "T2", "thinking_mode": "on", "thinking_budget": 4096,
            "temperature": 0.2, "max_output_tokens": 4096, "context_window": 128000, "rework_round": 0,
            "duration_s": 12.0, "tokens": 1500, "estimated_cost_per_step": 0.0118, "baseline_cost_per_step": 0.0100,
            "status": "finished", "prompt_sha256": "a" * 64,
        })
    for i in range(7):
        ledger.append({
            "card_key": f"DEN-{i}", "family": "DEN", "role": "reviewer", "model": "model-b", "provider": "prov-b",
            "band": "S3", "effort": "high", "tier": "T3", "thinking_mode": "on", "thinking_budget": 8192,
            "temperature": 0.1, "max_output_tokens": 8192, "context_window": 200000, "rework_round": 1,
            "duration_s": 20.0, "tokens": 3000, "estimated_cost_per_step": 0.0200, "baseline_cost_per_step": 0.0200,
            "status": "finished", "prompt_sha256": "b" * 64,
        })

    recal = MR.run_nightly_recalibration(ledger, min_samples=20, drift_threshold_pct=15.0)
    assert recal["cells"]["model-a:S2"]["calibrated"] is True
    assert recal["cells"]["model-a:S2"]["drift_alarm"] is True
    assert recal["cells"]["model-b:S3"]["calibrated"] is False
    assert recal["cells"]["model-b:S3"]["status"] == "thin"

    vis = _FakeVisibilityStore()
    vis.put("PLT-99", {
        "card_key": "PLT-99", "family": "PLT", "role": "implementer", "model": "model-a", "provider": "prov-a",
        "effort": "medium", "thinking_mode": "on", "thinking_budget": 4096, "temperature": 0.2,
        "max_output_tokens": 4096, "context_window": 128000, "tier": "T2", "rework_round": 0,
        "estimated_cost_per_step": 0.01, "status": "running",
    })
    report = MR.render_turkish_routing_telemetry(visibility_records=vis.list_active(), ledger=ledger, refused_count=1, slot="09:00 UTC+4")
    assert "09:00 UTC+4" in report
    assert "PLT-99" in report and "model-a" in report and "medium" in report
    assert "reddedilen: 1" in report.lower() or "red: 1" in report.lower()


def test_golden_principles_rule_gov_05_and_dec_16_present_add_only():
    mdc = (ROOT / "policy/golden-principles/sources/mdc/00-core-governance.mdc").read_text(encoding="utf-8")
    mod = (ROOT / "policy/golden-principles/modules/00-core-governance.md").read_text(encoding="utf-8")
    idx = yaml.safe_load((ROOT / "policy/golden-principles/rules-index.yaml").read_text(encoding="utf-8"))
    dec = (ROOT / "policy/golden-principles/DECISION-LOG.md").read_text(encoding="utf-8")
    pol = (ROOT / "policies/modules/model-effort-routing.md").read_text(encoding="utf-8")

    assert "RULE-GOV-05" in mdc and "RULE-GOV-05" in mod
    assert "DEC-16" in dec
    assert "RULE-GOV-05" in pol
    # RULE-GOV-05 and model-effort-routing.md must NOT require Redis
    assert "redis" not in pol.lower()
    gov05_lines = [ln for ln in mod.splitlines() if "RULE-GOV-05" in ln]
    assert gov05_lines and all("redis" not in ln.lower() for ln in gov05_lines)
    rules = idx.get("rules", idx) if isinstance(idx, dict) else idx
    found = [r for r in rules if isinstance(r, dict) and r.get("id") == "RULE-GOV-05"]
    assert len(found) == 1 and found[0]["severity"] == "BLOCKER"


def test_addendum_no_default_effort_model_thinking_in_dispatch_paths_and_agy_dispatch_exits_nonzero(tmp_path):
    import os
    import subprocess
    from orchestrator.intake import bridge as IB

    # 1. agy_dispatch.sh MUST exit non-zero when AGY_EFFORT is unset and order has no Effort: line
    order_f = tmp_path / "order-no-effort.md"
    order_f.write_text("ORDERS v2\nCard: PLT-999\nFamily: PLT\n", encoding="utf-8")
    clean_env = {k: v for k, v in os.environ.items() if k not in ("AGY_EFFORT", "AGY_MODEL")}
    clean_env["GROK_HANDOVER"] = str(tmp_path / "gh")
    clean_env["AGY_RESULT_DIR"] = str(tmp_path / "res")
    proc = subprocess.run(
        ["bash", str(ROOT / "deploy/vm/agy_dispatch.sh"), "PLT", str(order_f)],
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode != 0
    assert "effort" in (proc.stderr + proc.stdout).lower()

    # 2. intake/bridge.py validate_effort must fail closed when unset (no default "low")
    with pytest.raises(ValueError):
        IB.validate_effort(None)
    with pytest.raises(ValueError):
        IB.validate_effort("")

    # 3. Static grep guard: no silent effort-default literals in dispatch paths
    agy_txt = (ROOT / "deploy/vm/agy_dispatch.sh").read_text(encoding="utf-8")
    assert "${EFFORT:-low}" not in agy_txt and "${AGY_EFFORT:-low}" not in agy_txt
    mr_txt = (ROOT / "src/orchestrator/model_routing.py").read_text(encoding="utf-8")
    for forbidden in ('or "T1"', 'or "S2"', 'or "low"', 'or "unknown"', ", 'off'"):
        assert forbidden not in mr_txt, f"silent default {forbidden} found in model_routing.py"


def test_addendum_vm_dispatch_requires_routing_decision_and_passes_model_effort_thinking(tmp_path):
    import subprocess
    from orchestrator import model_routing as MR
    from orchestrator import vm_dispatch as VMD

    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    order_f = tmp_path / "plt-920.md"
    order_f.write_text("ORDERS v2\nCard: PLT-920\nFamily: PLT\n", encoding="utf-8")
    cfg = {
        "vm_dispatch": {
            "enabled": True,
            "script_path": str(ROOT / "deploy/vm/agy_dispatch.sh"),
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

    # Unrouted dispatch -> refused fail-closed, 0 subprocess calls
    vis = _FakeVisibilityStore()
    called = {"n": 0}
    with pytest.raises(MR.MissingRoutingDecisionError):
        VMD.dispatch_vm_chief_order(
            cfg,
            "PLT",
            str(order_f),
            card_key="PLT-920",
            attempt_key="PLT-920:1",
            visibility_store=vis,
            runner=lambda cmd, timeout=30, env=None: (called.__setitem__("n", called["n"] + 1) or subprocess.CompletedProcess(cmd, 0, "", "")),
        )
    assert called["n"] == 0

    # Routed dispatch -> passes AGY_MODEL, AGY_EFFORT, AGY_THINKING_MODE, AGY_THINKING_BUDGET
    ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")
    dec = MR.compute_routing_decision(
        card_key="PLT-920",
        family="PLT",
        role="implementer",
        band="S3",
        risk_flags=["security"],
        visibility_store=vis,
        ledger=ledger,
    )
    res_file = tmp_path / "res.json"
    res_file.write_text('{"family":"PLT","order":"x","exit_code":0,"status":"ok","conversation_id":"c1","result":{}}', encoding="utf-8")
    seen_env: dict[str, str] = {}

    def _capture_runner(cmd, timeout=30, env=None):
        seen_env.update(env or {})
        return subprocess.CompletedProcess(cmd, 0, stdout=str(res_file) + "\n", stderr="")

    out = VMD.dispatch_vm_chief_order(
        cfg,
        "PLT",
        str(order_f),
        card_key="PLT-920",
        attempt_key="PLT-920:2",
        visibility_store=vis,
        runner=_capture_runner,
        kaneo_poster=lambda *a: {"ok": True},
    )
    assert out["status"] == "ok"
    assert seen_env["AGY_MODEL"] == dec["concrete_model"]
    assert dec["concrete_model"] != dec["model"]
    assert seen_env["AGY_EFFORT"] == dec["effort"]
    assert seen_env["AGY_THINKING_MODE"] == dec["thinking_mode"]
    assert seen_env["AGY_THINKING_BUDGET"] == str(dec["thinking_budget"])


def test_addendum_model_routing_fails_closed_on_missing_band_role_or_invalid_sa_record(tmp_path):
    from orchestrator import model_routing as MR

    with pytest.raises(MR.InvalidRoutingAttributeError):
        MR.compute_routing_decision(card_key="PLT-921", family="PLT", role="implementer", band="")
    with pytest.raises(MR.InvalidRoutingAttributeError):
        MR.compute_routing_decision(card_key="PLT-922", family="PLT", role="", band="S2")
    with pytest.raises(MR.InvalidRoutingAttributeError):
        MR._upsert_routing_search_attributes({"card_key": "PLT-923"})


def test_rework_vm_dispatch_fails_closed_without_routing_or_visibility_logs_refusal_and_scores_tier(tmp_path, caplog):
    import logging
    import subprocess
    from orchestrator import model_routing as MR
    from orchestrator import vm_dispatch as VMD

    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    order_no_tier = tmp_path / "plt-930.md"
    order_no_tier.write_text("ORDERS v2\nCard: PLT-930\nFamily: PLT\n", encoding="utf-8")
    cfg = {
        "vm_dispatch": {
            "enabled": True,
            "script_path": str(ROOT / "deploy/vm/agy_dispatch.sh"),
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

    # 1. Both routing_decision=None and visibility_store=None with no routed tier -> MUST fail closed
    #    raising MissingRoutingDecisionError (and MissingCapabilityTierError), log structured refusal, 0 subprocesses.
    ledger = MR.AgentEconomicsLedger(tmp_path / "refusal-econ.jsonl")
    called = {"n": 0}
    with caplog.at_level(logging.WARNING):
        with pytest.raises(MR.MissingRoutingDecisionError) as exc_info:
            VMD.dispatch_vm_chief_order(
                cfg,
                "PLT",
                str(order_no_tier),
                card_key="PLT-930",
                attempt_key="PLT-930:fail",
                runner=lambda cmd, timeout=30, env=None: (called.__setitem__("n", called["n"] + 1) or subprocess.CompletedProcess(cmd, 0, "", "")),
                refusal_ledger=ledger,
            )
    assert isinstance(exc_info.value, VMD.MissingCapabilityTierError)
    assert called["n"] == 0
    refusals = [r for r in ledger.read_all() if r.get("status") == "refused"]
    assert len(refusals) == 1
    assert refusals[0]["card_key"] == "PLT-930" and refusals[0]["family"] == "PLT"
    assert refusals[0].get("effort") is None and refusals[0].get("model") is None
    assert any("routing_refused" in rec.message and "PLT-930" in rec.message for rec in caplog.records)

    # 2. Both routing_decision=None and visibility_store=None WITH routed capability_tier='high' ->
    #    maps to a real scored routing decision with rationale, passes model+effort+thinking in env.
    res_file = tmp_path / "res-931.json"
    res_file.write_text('{"family":"PLT","order":"x","exit_code":0,"status":"ok","conversation_id":"c931","result":{}}', encoding="utf-8")
    seen_env: dict[str, str] = {}

    def _capture_runner(cmd, timeout=30, env=None):
        seen_env.update(env or {})
        return subprocess.CompletedProcess(cmd, 0, stdout=str(res_file) + "\n", stderr="")

    out = VMD.dispatch_vm_chief_order(
        cfg,
        "PLT",
        str(order_no_tier),
        card_key="PLT-931",
        attempt_key="PLT-931:scored",
        capability_tier="high",
        runner=_capture_runner,
        kaneo_poster=lambda *a: {"ok": True},
        refusal_ledger=ledger,
    )
    assert out["status"] == "ok"
    assert seen_env["AGY_EFFORT"] == "high"
    assert seen_env["AGY_MODEL"] == "gemini-4-neon-high"
    assert seen_env["AGY_THINKING_MODE"] == "on"
    assert int(seen_env["AGY_THINKING_BUDGET"]) > 0
    assert seen_env["CHIEF_CAPABILITY_TIER"] == "high"
    assert out["routing_decision"]["rationale"]
    assert out["routing_decision"]["model"] == "role-tier-3-strong"
    assert out["routing_decision"]["concrete_model"] == "gemini-4-neon-high"
    assert out["routing_decision"]["Q"] >= out["routing_decision"]["floor"]


def test_provider_adapter_maps_logical_profiles_to_concrete_agy_models_and_fails_closed(tmp_path, caplog):
    import logging
    import subprocess
    from orchestrator import model_routing as MR
    from orchestrator import vm_dispatch as VMD

    # 1. All 4 logical profiles map to concrete agy model IDs and validate supported_efforts
    expected = {
        ("role-tier-1-fast", "low"): "gemini-4-carbon-low",
        ("role-tier-2-balanced", "medium"): "gemini-4-neon-medium",
        ("role-tier-3-strong", "high"): "gemini-4-neon-high",
        ("role-tier-4-max", "xhigh"): "gemini-4-neon-xhigh",
    }
    for (logical, eff), concrete in expected.items():
        assert MR.resolve_adapter_model(logical, eff) == concrete

    # 2. Unmapped logical profile or unsupported/empty effort fails closed (no default effort)
    with pytest.raises(MR.InvalidRoutingAttributeError):
        MR.resolve_adapter_model("role-tier-99-unknown", "high")
    with pytest.raises(MR.InvalidRoutingAttributeError):
        MR.resolve_adapter_model("role-tier-2-balanced", "low")
    with pytest.raises(MR.InvalidRoutingAttributeError):
        MR.resolve_adapter_model("role-tier-3-strong", "")
    with pytest.raises(MR.InvalidRoutingAttributeError):
        MR.resolve_adapter_model("", "high")
    with pytest.raises(MR.InvalidRoutingAttributeError):
        MR.resolve_adapter_model("p1", "high", table={"profiles": [{"model": "p1", "concrete_model": "", "supported_efforts": ["high"]}]})
    with pytest.raises(MR.InvalidRoutingAttributeError):
        MR.resolve_adapter_model("p1", "high", table={"profiles": [{"model": "p1", "concrete_model": "gemini-4-neon-high", "supported_efforts": []}]})

    # 3. compute_routing_decision + build_routing_memo retain logical model and include concrete_model
    dec = MR.compute_routing_decision(
        card_key="PLT-940",
        family="PLT",
        role="implementer",
        band="S3",
        risk_flags=[],
    )
    assert dec["model"] == "role-tier-3-strong"
    assert dec["concrete_model"] == "gemini-4-neon-high"
    memo = MR.build_routing_memo(dec)
    assert memo["model"] == "role-tier-3-strong"
    assert memo["concrete_model"] == "gemini-4-neon-high"

    # 4. vm_dispatch fails closed on unmapped logical profile & unsupported effort (0 subprocess calls)
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    order_f = tmp_path / "plt-941.md"
    order_f.write_text("ORDERS v2\nCard: PLT-941\nFamily: PLT\n", encoding="utf-8")
    cfg = {
        "vm_dispatch": {
            "enabled": True,
            "script_path": str(ROOT / "deploy/vm/agy_dispatch.sh"),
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
    ledger = MR.AgentEconomicsLedger(tmp_path / "refusal-adapter.jsonl")
    called = {"n": 0}

    def _never_run(cmd, timeout=30, env=None):
        called["n"] += 1
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    bad_unmapped = {**dec, "card_key": "PLT-941", "model": "role-tier-unmapped"}
    with caplog.at_level(logging.WARNING, logger="orchestrator.model_routing"):
        with pytest.raises(MR.InvalidRoutingAttributeError):
            VMD.dispatch_vm_chief_order(
                cfg,
                "PLT",
                str(order_f),
                card_key="PLT-941",
                attempt_key="PLT-941:unmapped",
                routing_decision=bad_unmapped,
                runner=_never_run,
                refusal_ledger=ledger,
            )

    bad_effort = {**dec, "card_key": "PLT-942", "model": "role-tier-2-balanced", "effort": "low"}
    with pytest.raises(MR.InvalidRoutingAttributeError):
        VMD.dispatch_vm_chief_order(
            cfg,
            "PLT",
            str(order_f),
            card_key="PLT-942",
            attempt_key="PLT-942:bad-effort",
            routing_decision=bad_effort,
            runner=_never_run,
            refusal_ledger=ledger,
        )
    assert called["n"] == 0
    refusals = [r for r in ledger.read_all() if r.get("status") == "refused"]
    assert len(refusals) == 2
