"""TDD unit tests for PLT-256 (UC-PLT-138 / PLT-FS-89 / PLT-F188): COSMIC/SP sizing skill wiring."""

from __future__ import annotations

import pathlib

import pytest

from orchestrator.sizing_skill import (
    ADAPTERS,
    assemble_card_sizing_context,
    generate_skill_artifacts,
    load_sizing_module,
    resolve_skill_set,
    validate_card_sizing_estimate,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_sizing_module_schema_and_role_resolution():
    mod = load_sizing_module(ROOT / "policies" / "modules" / "sizing.md")
    for field in ("id", "description", "paths", "always_apply", "roles"):
        assert field in mod.front_matter
    assert mod.front_matter["id"] == "sizing"

    for role in ("chief", "business-architect", "drafter", "subagent_worker", "gate_a_checker"):
        resolved = resolve_skill_set(role, ["src/orchestrator/gate_a_automation.py"], provider="provider-alpha")
        assert "sizing" in resolved


def test_provider_invariance_and_zero_hardcoded_models(tmp_path):
    r1 = resolve_skill_set("chief", ["src/app.py"], provider="provider-alpha")
    r2 = resolve_skill_set("chief", ["src/app.py"], provider="provider-beta")
    r3 = resolve_skill_set("chief", ["src/app.py"], provider="")
    assert r1 == r2 == r3

    emitted = generate_skill_artifacts(
        module_path=ROOT / "policies" / "modules" / "sizing.md",
        out_root=tmp_path,
        adapters=ADAPTERS,
    )
    assert set(ADAPTERS) == {"agents-md", "gemini-md", "claude", "cursor", "orchestrator-skill"}
    skill_md = (tmp_path / "skills" / "sizing" / "SKILL.md").read_text(encoding="utf-8")
    for forbidden in ("gpt-4", "claude-3", "gemini-2", "openai", "anthropic"):
        assert forbidden not in skill_md.lower()
    # Deterministic second run produces identical bytes
    emitted2 = generate_skill_artifacts(
        module_path=ROOT / "policies" / "modules" / "sizing.md",
        out_root=tmp_path,
        adapters=ADAPTERS,
    )
    assert emitted == emitted2


def test_generated_skill_md_contains_verbatim_cosmic_sp_rules():
    skill_path = ROOT / "skills" / "sizing" / "SKILL.md"
    assert skill_path.is_file()
    text = skill_path.read_text(encoding="utf-8")
    for required in (
        "COSMIC",
        "ISO 19761",
        "Entry (E)",
        "Exit (X)",
        "Read (R)",
        "Write (W)",
        "Effort = β0 + (β1 × CFP)",
        "β0 ≈ 1.8, β1 ≈ 0.92, R² ≈ 0.78, slope p ≈ 0.0001",
        "grooming/velocity-only",
        "Ertaban, Gezgin, Bağrıyanık",
    ):
        assert required in text


def test_card_sizing_step_wiring_loads_skill_for_authoring_roles():
    for role in ("chief", "business-architect", "drafter", "subagent_worker"):
        ctx = assemble_card_sizing_context(role, ["src/orchestrator/intake/bridge.py"], provider="any-provider")
        assert "sizing" in ctx["skills"]
        assert ctx["skill_path"].endswith("skills/sizing/SKILL.md")
        assert "COSMIC" in ctx["instructions"]
        assert "ISO 19761" in ctx["instructions"]
        assert "grooming/velocity-only" in ctx["instructions"]


def test_gate_a_estimation_check_flags_non_conforming_and_passes_conforming():
    # Missing estimate
    bad_missing = validate_card_sizing_estimate("# PLT-999\nNo size section here.\n")
    assert bad_missing["ok"] is False and bad_missing["findings"]

    # Bare CFP without E/X/R/W breakdown
    bad_bare = validate_card_sizing_estimate("Size: 8 CFP (COSMIC / ISO 19761)\n")
    assert bad_bare["ok"] is False

    # Missing COSMIC / ISO 19761 citation
    bad_cite = validate_card_sizing_estimate("FP1: 1 E + 1 R + 1 W + 1 X = 4 CFP\n")
    assert bad_cite["ok"] is False

    # SP-only without CFP
    bad_sp_only = validate_card_sizing_estimate("Story Points: 5 SP (grooming/velocity-only)\n")
    assert bad_sp_only["ok"] is False

    # Unlabelled SP alongside CFP
    bad_unlabelled_sp = validate_card_sizing_estimate(
        "Size (COSMIC / ISO 19761): FP1: 1 E + 1 R + 1 W + 1 X = 4 CFP. 5 SP.\n"
    )
    assert bad_unlabelled_sp["ok"] is False

    # Conforming card passes with zero findings
    good = validate_card_sizing_estimate(
        "## Size (COSMIC CFP — ISO 19761)\n"
        "- FP1 Process order: 1 E + 1 R + 1 W + 1 X = 4 CFP\n"
        "- Total: 4 CFP (COSMIC / ISO 19761)\n"
        "- Story Points (separate; grooming/velocity-only): 3 SP\n"
    )
    assert good["ok"] is True and good["findings"] == []


def test_evaluate_checklist_gaps_calls_check_card_sizing_estimate_on_card_text(tmp_path):
    from orchestrator.gate_a_automation import CardDraft, evaluate_checklist_gaps

    feat = tmp_path / "f.feature"
    feat.write_text("Feature: F\n", encoding="utf-8")

    bad_draft = CardDraft(
        card_key="PLT-256",
        family="PLT",
        target_repo="COPUR/chief-orchestrator",
        order_sha256="a" * 64,
        feature_path=str(feat),
        aidlc_required=False,
        aidlc_evidence_present=False,
        card_text="Size: 5 SP\n",
    )
    gaps_bad = evaluate_checklist_gaps(bad_draft)
    assert any(g.startswith("sizing_non_conforming:") for g in gaps_bad)

    good_draft = CardDraft(
        card_key="PLT-256",
        family="PLT",
        target_repo="COPUR/chief-orchestrator",
        order_sha256="a" * 64,
        feature_path=str(feat),
        aidlc_required=False,
        aidlc_evidence_present=False,
        card_text=(
            "## Size (COSMIC / ISO 19761)\n"
            "- FP1: 1 E + 1 R + 1 W + 1 X = 4 CFP\n"
            "- Story Points (grooming/velocity-only): 3 SP\n"
        ),
    )
    gaps_good = evaluate_checklist_gaps(good_draft)
    assert not any(g.startswith("sizing_non_conforming:") for g in gaps_good)


def test_draft_order_for_card_includes_sizing_skill_and_rules_in_prompt(tmp_path):
    from orchestrator.intake import bridge as IB

    captured_prompts: list[str] = []

    def _fake_runner(prompt, order_path, _timeout):
        captured_prompts.append(prompt)
        order_path.write_text("ORDERS v2\nCard: PLT-256\nUseCaseId: UC-1\nFeatureSetId: FS-1\nFeatureId: F-1\n", encoding="utf-8")
        return "ok"

    IB.draft_order_for_card(
        card={"card_key": "PLT-256", "description": "Repository: COPUR/chief-orchestrator\n"},
        family_spec={"chief": "chief-plt", "default_repo": "COPUR/chief-orchestrator"},
        mapping={"UseCaseId": "UC-1", "FeatureSetId": "FS-1", "FeatureId": "F-1", "Gherkin": "plt/198.feature"},
        orders_dir=tmp_path / "orders",
        failures_file=tmp_path / "fails.json",
        agy_runner=_fake_runner,
        active_agy_fn=lambda: 0,
    )
    assert len(captured_prompts) == 1
    p = captured_prompts[0]
    assert "skills/sizing/SKILL.md" in p
    assert "COSMIC" in p and "ISO 19761" in p and "grooming/velocity-only" in p


def test_resolve_skill_set_is_additive_with_other_policy_modules(tmp_path):
    mod_dir = tmp_path / "modules"
    mod_dir.mkdir()
    (mod_dir / "golden-principles.md").write_text(
        "---\nid: golden-principles\ndescription: GP\npaths: ['**/*']\nalways_apply: true\nroles: [chief, drafter]\n---\n# GP\n",
        encoding="utf-8",
    )
    (mod_dir / "sizing.md").write_text(
        (ROOT / "policies" / "modules" / "sizing.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    r1 = resolve_skill_set("chief", ["src/app.py"], provider="p1", modules_dir=mod_dir)
    r2 = resolve_skill_set("chief", ["src/app.py"], provider="p2", modules_dir=mod_dir)
    assert r1 == r2
    assert "golden-principles" in r1 and "sizing" in r1


def test_parse_draft_file_loads_companion_card_md_for_gate_a_sizing(tmp_path, monkeypatch):
    from orchestrator.gate_a_automation import evaluate_checklist_gaps
    from orchestrator.gate_a_worker import _parse_draft_file

    feat = tmp_path / "198.feature"
    feat.write_text("Feature: F\n", encoding="utf-8")
    order_body = f"ORDERS v2\nCard: PLT-256\nRepository: COPUR/chief-orchestrator\nGherkin: {feat}\n"

    # 1. Missing companion .card.md -> must NOT crash or pass silently; must flag sizing finding
    order_missing = tmp_path / "plt-256-missing.md"
    order_missing.write_text(order_body, encoding="utf-8")
    draft_missing = _parse_draft_file(order_missing, "a" * 64)
    assert draft_missing is not None
    gaps_missing = evaluate_checklist_gaps(draft_missing)
    assert any(g.startswith("sizing_non_conforming:") for g in gaps_missing)

    # 2. Non-conforming companion .card.md -> sizing finding
    order_bad = tmp_path / "plt-256-bad.md"
    order_bad.write_text(order_body, encoding="utf-8")
    (tmp_path / "plt-256-bad.card.md").write_text("# PLT-256\nSize: 5 SP\n", encoding="utf-8")
    draft_bad = _parse_draft_file(order_bad, "b" * 64)
    assert draft_bad is not None
    gaps_bad = evaluate_checklist_gaps(draft_bad)
    assert any(g.startswith("sizing_non_conforming:") for g in gaps_bad)

    # 3. Unreadable companion .card.md -> must NOT crash; must flag sizing finding
    order_unreadable = tmp_path / "plt-256-unreadable.md"
    order_unreadable.write_text(order_body, encoding="utf-8")
    card_unreadable = tmp_path / "plt-256-unreadable.card.md"
    card_unreadable.write_text("secret", encoding="utf-8")
    orig_read_text = pathlib.Path.read_text

    def _deny_card(self, *a, **kw):
        if self == card_unreadable:
            raise PermissionError("denied")
        return orig_read_text(self, *a, **kw)

    monkeypatch.setattr(pathlib.Path, "read_text", _deny_card)
    draft_unreadable = _parse_draft_file(order_unreadable, "c" * 64)
    monkeypatch.undo()
    assert draft_unreadable is not None
    gaps_unreadable = evaluate_checklist_gaps(draft_unreadable)
    assert any(g.startswith("sizing_non_conforming:") for g in gaps_unreadable)

    # 4. Conforming companion .card.md -> zero sizing findings
    order_ok = tmp_path / "plt-256-ok.md"
    order_ok.write_text(order_body, encoding="utf-8")
    (tmp_path / "plt-256-ok.card.md").write_text(
        "# PLT-256\n## Size (COSMIC / ISO 19761)\n- FP1: 1 E + 1 R + 1 W + 1 X = 4 CFP\n- Story Points (grooming/velocity-only): 3 SP\n",
        encoding="utf-8",
    )
    draft_ok = _parse_draft_file(order_ok, "d" * 64)
    assert draft_ok is not None
    gaps_ok = evaluate_checklist_gaps(draft_ok)
    assert not any(g.startswith("sizing_non_conforming:") for g in gaps_ok)
