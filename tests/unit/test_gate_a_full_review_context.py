"""Gate A must give its reviewer the complete order, Gherkin and specification."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path


def _env(tmp_path, monkeypatch):
    from orchestrator import config as C

    intake = tmp_path / "intake"
    intake.mkdir(exist_ok=True)
    workspace = tmp_path / "workspace"
    (workspace / "features").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GATE_A_INTAKE_DIR", str(intake))
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(intake))
    monkeypatch.setenv("CHIEF_FEED_WORKSPACE_ROOT", str(tmp_path / "agent-work"))
    monkeypatch.setenv("CHIEF_FEED_FAMILY_REPO_ROOTS", f"DEN={workspace}")
    assert C.gate_a_runtime_env()["intake_dir"] == str(intake)
    return intake, workspace


def _run(draft, responses=None, role=None):
    from orchestrator import gate_a_adapters as A
    from orchestrator import gate_a_automation as GA

    prompts = []
    commands = []

    def runner(cmd, prompt, timeout):
        prompts.append(prompt)
        commands.append(cmd)
        if responses:
            return responses(len(prompts), cmd, prompt)
        return 0, json.dumps({"gaps": []}), ""

    adapter = A.SubprocessProviderAdapter(
        command_template=["agy", "--model", "{model}", "--output-format", "json"],
        runner=runner,
    )
    role = role or GA.RoleModelConfig("agy", "Gemini Neon (High)", "high")
    gaps = adapter.run_checklist(role, draft)
    return gaps, prompts, commands


def _card(extra=""):
    return (
        "# DEN-164\n"
        + "Detailed requirements for the reviewer.\n" * 80
        + "Feature: Free CI\n"
        + "  Scenario: Public repository\n"
        + "    Given .github/workflows/shift-left-cve.yml uses a visibility-based runner\n"
        + "    When the public repository runs CI\n"
        + "    Then it uses ubuntu-latest\n"
        + "END-OF-CARD\n"
        + extra
    )


def test_card_over_1500_chars_reaches_reviewer_in_full(tmp_path, monkeypatch):
    from orchestrator import gate_a_automation as GA

    _env(tmp_path, monkeypatch)
    card = _card()
    assert len(card) > 1500
    draft = GA.CardDraft(
        card_key="DEN-164", family="DEN", target_repo="COPUR/daily-ev-news-agent",
        order_sha256="a" * 64, feature_path="features/ci.feature",
        aidlc_required=False, aidlc_evidence_present=False, card_text=card,
    )
    _, prompts, _ = _run(draft)
    assert len(prompts) == 1
    assert card in prompts[0]


def test_order_gherkin_and_referenced_spec_reach_reviewer_in_full(tmp_path, monkeypatch):
    from orchestrator import gate_a_worker as GW

    intake, workspace = _env(tmp_path, monkeypatch)
    order = (
        "ORDERS v2\nCard: DEN-164\nFamily: DEN\nRepository: COPUR/daily-ev-news-agent\n"
        "Band: S2\nGherkin: features/ci.feature\nSpec: den-164-original.card.md\n"
        + "Scope: keep every quality gate.\n" * 80
        + "END-OF-ORDER\n"
    )
    feature = "Feature: Separate feature\n  Scenario: Separate scenario\n    Given END-OF-FEATURE\n"
    spec = _card("END-OF-SPEC\n")
    companion = "Companion card content\nEND-OF-COMPANION\n"
    p = intake / "00-p0-den-164.md"
    p.write_text(order, encoding="utf-8")
    p.with_suffix(".card.md").write_text(companion, encoding="utf-8")
    (intake / "den-164-original.card.md").write_text(spec, encoding="utf-8")
    (workspace / "features" / "ci.feature").write_text(feature, encoding="utf-8")
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    draft = GW._parse_draft_file(p, sha)
    _, prompts, _ = _run(draft)
    assert len(prompts) == 1
    for content in (order, feature, spec, companion):
        assert content in prompts[0]


def test_inflight_legacy_draft_finds_order_by_hash(tmp_path, monkeypatch):
    from dataclasses import replace
    from orchestrator import gate_a_worker as GW

    intake, _ = _env(tmp_path, monkeypatch)
    p = intake / "legacy.md"
    order = "ORDERS v2\nCard: DEN-164\nFamily: DEN\nRepository: COPUR/daily-ev-news-agent\nLegacy order content.\n"
    p.write_text(order, encoding="utf-8")
    draft = GW._parse_draft_file(p, hashlib.sha256(p.read_bytes()).hexdigest())
    legacy = replace(draft, source_order_path="")
    _, prompts, _ = _run(legacy)
    assert order in prompts[0]
