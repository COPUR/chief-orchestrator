"""Gate A reviewer context limits, disclosure and source resolution."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from tests.unit.test_gate_a_full_review_context import _card, _env, _run


def _simple_draft(tmp_path, card):
    from orchestrator import gate_a_automation as GA

    return GA.CardDraft(
        card_key="DEN-164", family="DEN", target_repo="COPUR/daily-ev-news-agent",
        order_sha256="b" * 64, feature_path="features/ci.feature",
        aidlc_required=False, aidlc_evidence_present=False, card_text=card,
    )


def _table(tmp_path, monkeypatch, window):
    import yaml
    from orchestrator import model_routing as MR

    table = MR.load_routing_table(Path(__file__).resolve().parents[2] / "config" / "routing-table.yaml")
    for profile in table["profiles"]:
        if profile["concrete_model"] == "gemini-4-neon-high":
            profile["context_window"] = window
            profile["max_output_tokens"] = 200
            profile["thinking_budget"] = 200
    path = tmp_path / "routing.yaml"
    path.write_text(yaml.safe_dump(table), encoding="utf-8")
    monkeypatch.setenv("MODEL_ROUTING_TABLE_PATH", str(path))


def test_review_budget_uses_routed_models_context_window(tmp_path, monkeypatch):
    from orchestrator import gate_a_automation as GA
    from orchestrator import gate_a_review_context as RC
    from orchestrator import model_routing as MR

    _env(tmp_path, monkeypatch)
    draft = _simple_draft(tmp_path, _card("additional requirement line\n" * 300))
    for model, effort in [
        ("Gemini Neon (High)", "high"),
        ("gemini-4-carbon-low", "low"),
        ("gemini-4-neon-medium", "medium"),
        ("gemini-4-neon-xhigh", "xhigh"),
    ]:
        decision = RC.reviewer_routing(GA.RoleModelConfig("agy", model, effort), draft)
        expected = RC._ALIASES.get(model.lower(), model)
        profile = next(p for p in MR.load_routing_table()["profiles"] if p["concrete_model"] == expected)
        assert decision["concrete_model"] == expected
        assert decision["context_window"] == profile["context_window"]
        assert decision["effort"] == effort

    escalated = MR.compute_routing_decision(
        card_key="DEN-164", family="DEN", role="reviewer", band="S4", failed_rounds=2
    )
    roles = GA.RolesConfig(
        drafter=GA.RoleModelConfig("agy", "Gemini Carbon (Medium)", "medium"),
        gate_a_checker=GA.RoleModelConfig("agy", "Gemini Neon (High)", "high"),
        subagent_worker=GA.RoleModelConfig("agy", "Gemini Carbon (High)", "high"),
    )
    role, recorded = GA._escalated_gate_a_checker(GA.GateAChecklistInput(draft=draft, roles=roles))
    assert role.context_window == escalated["context_window"] == recorded["context_window"]
    assert RC.reviewer_routing(role, draft)["context_window"] == escalated["context_window"]


def test_content_larger_than_context_window_is_sent_in_lossless_sections(tmp_path, monkeypatch):
    import re
    from orchestrator import gate_a_review_context as RC

    _env(tmp_path, monkeypatch)
    _table(tmp_path, monkeypatch, 3000)
    card = _card("Türkçe gereksinimler ve ayrıntılar. " * 100 + "\nFINAL-SECTION-MARKER\n")
    draft = _simple_draft(tmp_path, card)

    def respond(n, cmd, prompt):
        return 0, json.dumps({"gaps": ["common finding", f"section {n}"]}), ""

    gaps, prompts, _ = _run(draft, responses=respond)
    assert len(prompts) > 1
    bodies = []
    for i, prompt in enumerate(prompts, 1):
        assert RC.estimate_tokens(prompt) <= 3000 - 600
        assert f"section {i} of {len(prompts)}" in prompt
        assert "NOTICE: REVIEW INPUT TRIMMED" not in prompt
        start = prompt.index("Context: ") + len("Context: ")
        end = prompt.index(f" \nThis is section {i} of {len(prompts)}")
        bodies.append(prompt[start:end])
    assert "".join(bodies) == RC.render_documents([("Card", card)]).replace("\x00", "")
    assert "common finding" in gaps
    assert gaps.count("common finding") == 1
    for i in range(1, len(prompts) + 1):
        assert f"section {i}" in gaps


def test_failed_section_fails_the_review_instead_of_returning_partial_success(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    _table(tmp_path, monkeypatch, 3000)
    draft = _simple_draft(tmp_path, _card("additional requirement line\n" * 300))

    def respond(n, cmd, prompt):
        if n == 2:
            return 124, "", "timeout"
        return 0, json.dumps({"gaps": []}), ""

    gaps, prompts, _ = _run(draft, responses=respond)
    assert len(prompts) == 2
    assert "provider_timeout" in gaps


def test_too_small_context_window_is_reported_without_cutting(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    _table(tmp_path, monkeypatch, 100)
    gaps, prompts, _ = _run(_simple_draft(tmp_path, _card()))
    assert prompts == []
    assert any(g.startswith("provider_unavailable") for g in gaps)


def test_missing_routing_table_refuses_review(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    monkeypatch.setenv("MODEL_ROUTING_TABLE_PATH", str(tmp_path / "absent.yaml"))
    gaps, prompts, _ = _run(_simple_draft(tmp_path, _card()))
    assert prompts == []
    assert any(g.startswith("provider_unavailable") for g in gaps)


import pytest


@pytest.mark.parametrize("nonblocking", [True, False])
def test_explicit_trim_is_disclosed_to_reviewer_and_recorded_in_verdict(tmp_path, monkeypatch, nonblocking):
    import asyncio
    from orchestrator import debt_escalation as DE
    from orchestrator import gate_a_adapters as A
    from orchestrator import gate_a_automation as GA

    _env(tmp_path, monkeypatch)
    debt = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    monkeypatch.setattr(DE, "open_debt_store", lambda *a, **k: debt)
    prompts = []

    def runner(cmd, prompt, timeout):
        prompts.append(prompt)
        return 0, json.dumps({"gaps": []}), ""

    registry = A.build_adapter_registry_from_config(
        {"gate_a": {"providers": {"agy": {"command": ["agy"], "review_trim_chars": 1800}}}},
        runner=runner,
    )
    card = _card()
    draft = _simple_draft(tmp_path, card)
    roles = GA.RolesConfig(
        drafter=GA.RoleModelConfig("agy", "Gemini Carbon (Medium)", "medium"),
        gate_a_checker=GA.RoleModelConfig("agy", "Gemini Neon (High)", "high"),
        subagent_worker=GA.RoleModelConfig("agy", "Gemini Carbon (High)", "high"),
    )
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    inp = GA.GateAChecklistInput(
        draft=draft, roles=roles, approvals_path=str(approvals),
        report_path=str(tmp_path / "report.jsonl"), max_retries=0, nonblocking=nonblocking,
    )
    result = asyncio.run(GA.execute_gate_a(inp, registry=registry, approval_writer=lambda *a: None))
    assert "NOTICE: REVIEW INPUT TRIMMED" in prompts[0]
    context = result["reviewer_context"]
    assert context["trimmed"] is True
    assert context["trim"]["sent_chars"] == 1800
    assert context["trim"]["omitted_chars"] > 0
    saved = json.loads((tmp_path / "report.jsonl").read_text().splitlines()[-1])
    assert saved["reviewer_context"] == context

    from orchestrator import config as C
    verdicts = tmp_path / "verdicts.json"
    original = C.chief_feed_env

    def env(*args, **kwargs):
        data = dict(original(*args, **kwargs))
        data["gate_a_verdicts_path"] = str(verdicts)
        return data

    monkeypatch.setattr(C, "chief_feed_env", env)
    GA.set_gate_a_runtime_hooks(registry=registry, approval_writer=lambda *a: None, persist_verdicts=True)
    try:
        asyncio.run(GA.run_gate_a_activity(inp))
    finally:
        GA.clear_gate_a_runtime_hooks()
    assert json.loads(verdicts.read_text())[draft.order_sha256]["reviewer_context"]["trimmed"] is True


def test_full_review_verdict_records_untrimmed_context(tmp_path, monkeypatch):
    import asyncio
    from orchestrator import debt_escalation as DE
    from orchestrator import gate_a_adapters as A
    from orchestrator import gate_a_automation as GA

    intake, workspace = _env(tmp_path, monkeypatch)
    debt = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    monkeypatch.setattr(DE, "open_debt_store", lambda *a, **k: debt)
    from orchestrator import gate_a_worker as GW

    card = _card()
    order = intake / "custom.md"
    order.write_text(
        "ORDERS v2\nCard: DEN-164\nFamily: DEN\nRepository: COPUR/daily-ev-news-agent\n"
        "Gherkin: features/ci.feature\nSpec: custom.card.md\nOrder-only instruction.\n",
        encoding="utf-8",
    )
    order.with_suffix(".card.md").write_text(card, encoding="utf-8")
    draft = GW._parse_draft_file(order, hashlib.sha256(order.read_bytes()).hexdigest())
    # The source path also supports intake folders other than the configured defaults.
    monkeypatch.setenv("GATE_A_INTAKE_DIR", str(tmp_path / "other"))
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(tmp_path / "other"))
    prompts = []
    adapter = A.SubprocessProviderAdapter(
        command_template=["agy"],
        runner=lambda cmd, prompt, timeout: (prompts.append(prompt) or 0, '{"gaps": []}', ""),
    )
    registry = GA.AdapterRegistry()
    registry.register("agy", adapter)
    roles = GA.RolesConfig(
        drafter=GA.RoleModelConfig("agy", "Gemini Carbon (Medium)", "medium"),
        gate_a_checker=GA.RoleModelConfig("agy", "Gemini Neon (High)", "high"),
        subagent_worker=GA.RoleModelConfig("agy", "Gemini Carbon (High)", "high"),
    )
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    inp = GA.GateAChecklistInput(draft=draft, roles=roles, approvals_path=str(approvals), nonblocking=True)
    result = asyncio.run(GA.execute_gate_a(inp, registry=registry, approval_writer=lambda *a: None))
    assert card in prompts[0]
    assert "Order-only instruction." in prompts[0]
    assert result["reviewer_context"]["trimmed"] is False
    assert result["reviewer_context"]["sections"] == 1
    assert result["reviewer_context"]["context_window"] == 200000


def test_satellite_feature_and_referenced_spec_boundaries(tmp_path, monkeypatch):
    from orchestrator import gate_a_worker as GW

    intake, workspace = _env(tmp_path, monkeypatch)
    satellite = tmp_path / "den-shorts-worker"
    (satellite / "tests").mkdir(parents=True)
    feature = "Feature: Satellite\n  Scenario: Separate repository content\n"
    (satellite / "tests" / "satellite.feature").write_text(feature, encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("OUTSIDE-CONTENT-MUST-NOT-BE-SENT", encoding="utf-8")
    (intake / "escape.md").symlink_to(outside)

    p = intake / "satellite.md"
    p.write_text(
        "ORDERS v2\nCard: DEN-164\nFamily: DEN\nRepository: COPUR/den-shorts-worker\n"
        "Gherkin: tests/satellite.feature\nSpec: ../outside.md\n",
        encoding="utf-8",
    )
    p.with_suffix(".card.md").write_text("Spec: escape.md\nSpec: missing.md\n", encoding="utf-8")
    draft = GW._parse_draft_file(p, hashlib.sha256(p.read_bytes()).hexdigest())
    _, prompts, _ = _run(draft)
    assert feature in prompts[0]
    assert "OUTSIDE-CONTENT-MUST-NOT-BE-SENT" not in prompts[0]
    assert "Specification (missing.md) was not found" in prompts[0]


def test_changed_order_is_disclosed_and_not_replaced_by_another_revision(tmp_path, monkeypatch):
    from orchestrator import gate_a_worker as GW

    intake, _ = _env(tmp_path, monkeypatch)
    p = intake / "changed.md"
    p.write_text("ORDERS v2\nCard: DEN-164\nFamily: DEN\nORIGINAL\n", encoding="utf-8")
    draft = GW._parse_draft_file(p, hashlib.sha256(p.read_bytes()).hexdigest())
    p.write_text("ORDERS v2\nCard: DEN-164\nFamily: DEN\nDIFFERENT-REVISION\n", encoding="utf-8")
    _, prompts, _ = _run(draft)
    assert "DIFFERENT-REVISION" not in prompts[0]
    assert "Order could not be read" in prompts[0]


def test_chief_order_limit_remains_1500_characters():
    from orchestrator.intake.bridge import validate_draft_order

    mapping = {"UseCaseId": "UC-1", "FeatureSetId": "FS-1", "FeatureId": "F-1"}
    base = "DEN-164 UC-1 FS-1 F-1 "
    assert validate_draft_order(base + "x" * (1500 - len(base)), card_key="DEN-164", mapping=mapping)
    assert not validate_draft_order(base + "x" * (1501 - len(base)), card_key="DEN-164", mapping=mapping)


@pytest.mark.parametrize("legacy_input", [True, False])
def test_gate_a_workflow_replays_with_legacy_and_current_inputs(tmp_path, monkeypatch, legacy_input):
    import asyncio
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Replayer, Worker
    from orchestrator import gate_a_automation as GA

    _env(tmp_path, monkeypatch)
    draft = _simple_draft(tmp_path, _card())
    if not legacy_input:
        draft.source_order_path = str(tmp_path / "order.md")
    roles = GA.RolesConfig(
        drafter=GA.RoleModelConfig("agy", "Gemini Carbon (Medium)", "medium"),
        gate_a_checker=GA.RoleModelConfig("agy", "Gemini Neon (High)", "high"),
        subagent_worker=GA.RoleModelConfig("agy", "Gemini Carbon (High)", "high"),
    )
    inp = GA.GateAChecklistInput(draft=draft, roles=roles, approvals_path=str(tmp_path / "approvals.json"), nonblocking=True)
    from dataclasses import asdict
    payload = asdict(inp)
    if legacy_input:
        payload["draft"].pop("source_order_path")
        for role in payload["roles"].values():
            for key in ("context_window", "max_output_tokens", "thinking_budget"):
                role.pop(key)

    @activity.defn(name="run_gate_a_activity")
    async def fake_activity(value: dict) -> dict:
        assert value["draft"]["card_text"] == draft.card_text
        return {"card_key": value["draft"]["card_key"], "status": "APPROVED"}

    async def run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client, task_queue="gate-a-context-replay",
                workflows=[GA.GateAAutomationWorkflow], activities=[fake_activity],
            ):
                handle = await env.client.start_workflow(
                    "GateAAutomationWorkflow", payload,
                    id="gate-a-context-replay", task_queue="gate-a-context-replay",
                )
                result = await handle.result()
                history = await handle.fetch_history()
        await Replayer(workflows=[GA.GateAAutomationWorkflow]).replay_workflow(history)
        return result

    assert asyncio.run(run())["status"] == "APPROVED"
