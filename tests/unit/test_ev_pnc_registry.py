import asyncio
import copy
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from orchestrator import chief_feed as CF
from orchestrator import config
from orchestrator import ev_pnc_registry as E
from orchestrator import gate_a_automation as GA
from orchestrator import gate_a_worker as GAW
from orchestrator.intake import bridge

ROOT = Path(__file__).resolve().parents[2]
CFG = ROOT / "config/orchestrator.yaml"


def tracked():
    return yaml.safe_load(CFG.read_text())


EXPECTED = {
    "Consent": "COPUR/EV_PnC_Consent_registry",
    "Invoicing": "COPUR/EV_PNC_invoicing",
    "Navigation": "COPUR/EV_PNC_planner",
    "Payments": "COPUR/EV_PNC_payments",
    "Roaming": "COPUR/EV_PNC_ocpi-emsp",
    "Telemetry": "COPUR/EV_PNC_telemetry",
    "Shared": "COPUR/EV_PNC_docs",
}


@pytest.mark.parametrize("context,repo", sorted(EXPECTED.items()))
def test_context_resolves_to_its_default_repository(context, repo):
    text = f"# card\n- Context: {context}\n"
    assert E.resolve_text(text, tracked()) == repo
    spec = bridge.families_from_config(tracked())["CON"]
    assert bridge.extract_target_repo(text, spec) == repo
    assert GA.RepoRegistry.from_orchestrator_yaml(CFG).validate("CON-100", "CON", repo)[0]


def test_every_existing_repository_is_registered_everywhere():
    data = tracked()
    assert E.registry_errors(data, GA.CANONICAL_REPO_MAP["CON"]) == []
    assert E.contexts(data) == E.DEFAULT_CONTEXTS
    existing = set(E.all_repos(data).values())
    assert len(existing) >= 20
    canonical = GA.RepoRegistry(GA.CANONICAL_REPO_MAP)
    configured = GA.RepoRegistry.from_config_dict(data)
    for repo in existing:
        assert canonical.validate("CON-100", "CON", repo)[0]
        assert configured.validate("CON-100", "CON", repo)[0]
        assert not configured.validate("DEN-1", "DEN", repo)[0]
    assert canonical.validate("PLT-1", "PLT", "COPUR/EV_PNC_docs")[0]
    assert canonical.validate("PLT-1", "PLT", "COPUR/EV_PNC_infra-modules")[0]


def test_existing_defaults_and_legacy_cards_are_unchanged():
    loaded = config.load(str(CFG), env={})
    assert config.intake(loaded)["families"]["CON"]["repo"] == "COPUR/EV_PnC_Consent_decision"
    spec = bridge.families_from_config(loaded)["CON"]
    assert spec["repo"] == "COPUR/EV_PnC_Consent_decision"
    assert bridge.extract_target_repo("No target here", spec) == "COPUR/EV_PnC_Consent_decision"
    old = "Repository: COPUR/EV_PnC_Consent_decision\nLabels: src:PAY\n"
    assert E.resolve_text(old, tracked()) is None
    assert bridge.extract_target_repo(old, spec) == "COPUR/EV_PnC_Consent_decision"
    assert E.resolve_text("Labels: src:PAY\n", tracked()) == "COPUR/EV_PNC_payments"


@pytest.mark.parametrize("text,repo", [
    ("Context: consent\nLabels: src:CON, repo:EV_PnC_Consent_testkit", "COPUR/EV_PnC_Consent_testkit"),
    ("Context: Roaming\nRepository: COPUR/EV_PNC_hub-gateway", "COPUR/EV_PNC_hub-gateway"),
    ("- repo:EV_PNC_simulator", "COPUR/EV_PNC_simulator"),
    ("Context: Security\nRepository: COPUR/EV_PNC_ocpi-emsp", "COPUR/EV_PNC_ocpi-emsp"),
    ("Context: Payments\nRepository: https://github.com/COPUR/EV_PNC_payments", "COPUR/EV_PNC_payments"),
])
def test_specific_repository_selection(text, repo):
    assert E.resolve_text(text, tracked()) == repo


@pytest.mark.parametrize("text,error", [
    ("Context: Billing", "unknown_ev_pnc_context"),
    ("Context:", "unknown_ev_pnc_context"),
    ("Context: Payments\nContext: Telemetry", "conflicting_ev_pnc_contexts"),
    ("Context: Payments\nRepository: COPUR/EV_PNC_telemetry", "ev_pnc_context_mismatch"),
    ("Context: Payments\nLabels: repo:EV_PnC_Payments_other", "unregistered_ev_pnc_repo"),
    ("Context: Security", "ev_pnc_context_without_repo"),
    ("Context: Products\nRepository: COPUR/SmartDock", "unregistered_ev_pnc_repo"),
    ("Context: Consent\nLabels: repo:EV_PnC_Consent_docs\nRepository: COPUR/EV_PnC_Consent_infra", "conflicting_ev_pnc_repositories"),
    ("Labels: src:PAY, src:TEL", "conflicting_ev_pnc_contexts"),
])
def test_invalid_context_routing_fails_closed(text, error):
    with pytest.raises(E.ContextResolutionError, match=error):
        E.resolve_text(text, tracked())
    assert bridge.extract_target_repo(text, bridge.families_from_config(tracked())["CON"]) == "UNCONFIRMED"


def test_card_metadata_and_disabled_repositories():
    data = tracked()
    assert E.resolve_text("", data, card={"context": "Telemetry"}) == "COPUR/EV_PNC_telemetry"
    assert E.resolve_text("", data, card={"labels": [{"name": "repo:EV_PNC_loyalty"}]}) == "COPUR/EV_PNC_loyalty"
    for r in data["repos"]:
        if r["repo"] == "COPUR/EV_PNC_payments":
            r["enabled"] = False
    with pytest.raises(E.ContextResolutionError, match="unregistered"):
        E.resolve_text("Context: Payments", data)
    assert any("disabled" in e for e in E.registry_errors(data))


def test_new_repository_must_be_registered_in_the_same_change():
    data = tracked()
    canonical = set(GA.CANONICAL_REPO_MAP["CON"])
    new = "COPUR/EV_PnC_Security_service"
    assert len(E.check_new_repository(new, data, canonical)) == 3
    assert E.unregistered([new, "COPUR/unrelated"], data) == [new]
    assert E.check_new_repository("COPUR/security", data, canonical)
    assert E.check_new_repository("COPUR/EV_PnC_Unknown_service", data, canonical)

    partial = copy.deepcopy(data)
    partial["repos"].insert(0, {
        "slug": "ev-pnc-security-service", "chief": "CON", "repo": new,
        "queue": "chief-con", "enabled": True, "test_runner": "manifest",
    })
    assert any("missing from ev_pnc.contexts" in e for e in E.registry_errors(partial))

    data = partial
    data["ev_pnc"]["contexts"]["Security"] = {"default": new, "repos": [new]}
    assert any("CANONICAL_REPO_MAP" in e for e in E.registry_errors(data, canonical))
    canonical.add(new)
    assert E.check_new_repository(new, data, canonical) == []
    assert E.registry_errors(data, canonical) == []
    assert E.resolve_text("Context: Security", data) == new
    assert E.unregistered([new], data) == []

    wrong = copy.deepcopy(data)
    wrong["ev_pnc"]["contexts"]["Security"] = {"default": None, "repos": []}
    wrong["ev_pnc"]["contexts"]["Products"] = {"default": new, "repos": [new]}
    assert any("name belongs to Security" in e for e in E.registry_errors(wrong))


def _gate(tmp_path, orders):
    data = tracked()
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(yaml.safe_dump({
        "repos": data["repos"],
        "ev_pnc": data["ev_pnc"],
        "kaneo": {"expected_owners": {"p": {"project": "CON"}}},
        "gate_a": {"roles": {
            "drafter": {"provider": "p1", "model": "m1", "effort": "medium"},
            "gate_a_checker": {"provider": "p1", "model": "m1", "effort": "high"},
            "subagent_worker": {"provider": "p1", "model": "m1", "effort": "low"},
        }},
    }))
    intake = tmp_path / "intake"
    intake.mkdir()
    for name, body in orders.items():
        (intake / f"{name}.md").write_text(body)
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    quarantine = tmp_path / "quarantine.json"
    started = {}

    class Client:
        async def execute_workflow(self, wf, arg, **kw):
            started[arg.draft.card_key] = arg.draft
            return {"status": "approved"}

    result = asyncio.run(GAW.process_intake_once(
        Client(), intake_dir=intake, approvals_path=approvals, config_path=cfg,
        quarantine_path=quarantine, wait=True,
    ))
    return result, started, cfg


def test_gate_a_intake_resolves_context_and_quarantines_unregistered(tmp_path):
    result, started, cfg = _gate(tmp_path, {
        "a": "ORDERS v2\nCard: CON-101\nFamily: CON\nContext: Payments\n",
        "b": "ORDERS v2\nCard: CON-102\nFamily: CON\nRepository: COPUR/EV_PnC_Security_service\n",
        "c": "ORDERS v2\nCard: CON-103\nFamily: CON\nRepository: COPUR/EV_PnC_Consent_decision\n",
        "d": "ORDERS v2\nCard: CON-104\nFamily: CON\nContext: Payments\nRepository: COPUR/EV_PNC_telemetry\n",
    })
    assert started["CON-101"].target_repo == "COPUR/EV_PNC_payments"
    assert started["CON-103"].target_repo == "COPUR/EV_PnC_Consent_decision"
    assert set(started) == {"CON-101", "CON-103"}
    assert result["quarantined"] == 2

    reg = GA.RepoRegistry.from_orchestrator_yaml(cfg)
    good = started["CON-101"]
    assert "invalid_target_repo" not in GA.evaluate_checklist_gaps(good, reg)
    from dataclasses import replace
    bad = replace(good, target_repo="COPUR/EV_PNC_telemetry")
    assert "invalid_target_repo" in GA.evaluate_checklist_gaps(bad, reg)


def test_feed_resolves_context(tmp_path, monkeypatch):
    orders = tmp_path / "orders"
    orders.mkdir()
    p = orders / "a.md"
    p.write_text("ORDERS v2\nCard: CON-110\nFamily: CON\nContext: Navigation\nBand: S1\n")
    approvals = tmp_path / "approvals.json"
    approvals.write_text(json.dumps({"CON-110": {"order_sha256": hashlib.sha256(p.read_bytes()).hexdigest()}}))
    (tmp_path / "holds").mkdir()
    loaded = config.load(str(CFG), env={})
    monkeypatch.setattr(CF._cfg_mod, "cfg", lambda: loaded)
    out = CF.find_next_approved_order_for_family(
        "CON", orders_dir=orders, approvals_path=approvals, hold_dir=tmp_path / "holds",
        seen_card_keys=set(), order_hold_prefixes=(), approval_hold_phrases=(),
        held_cards=(), released_cards=(),
    )
    assert out["repo"] == "COPUR/EV_PNC_planner"


def test_legacy_narrative_context_does_not_change_routing():
    text = "Context: the previous service version returned duplicate responses.\nRepository: COPUR/EV_PnC_Consent_decision\n"
    assert E.resolve_text(text, tracked()) is None
    with pytest.raises(E.ContextResolutionError, match="unknown_ev_pnc_context"):
        E.resolve_text("BoundedContext: the previous service version returned duplicate responses.", tracked())
    with pytest.raises(E.ContextResolutionError, match="unknown_ev_pnc_context"):
        E.resolve_text("Context: Payments and Invoicing together", tracked())


def test_shared_contracts_repository_is_registered():
    data = tracked()
    repo = "COPUR/EV_PnC_contracts"
    text = "Context: Shared\nLabels: repo:EV_PnC_contracts"
    assert E.resolve_text(text, data) == repo
    assert E.check_new_repository(repo, data, GA.CANONICAL_REPO_MAP["CON"]) == []
