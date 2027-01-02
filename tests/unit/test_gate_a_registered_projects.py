import asyncio
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from orchestrator import chief_feed as CF
from orchestrator import config
from orchestrator import gate_a_automation as GA
from orchestrator import gate_a_worker as GAW

ROOT = Path(__file__).resolve().parents[2]

ALLOWED = [
    ("LP-21", "LEND", "COPUR/LoanPayment_POC"),
    ("ELMS-181", "LEND", "COPUR/LoanPayment_POC"),
    ("LEND-1", "LEND", "COPUR/LoanPayment_POC"),
    ("SMD-44", "SMD", "COPUR/SmartDock"),
    ("PLT-743", "PLT", "COPUR/SmartDock"),
    ("PLT-755", "PLT", "COPUR/redbank-agentive-enterprise-architecture"),
    ("PLT-752", "PLT", "COPUR/EV_PNC_infra-modules"),
    ("XBF-37", "XBF", "COPUR/AgentiveArchitectureFW_v3"),
    ("PLT-1", "PLT", "COPUR/chief-orchestrator"),
    ("ELMS-1", "LEND", "COPUR/enhanced-loan-management"),
]

DENIED = [
    ("SMD-44", "SMD", "COPUR/LoanPayment_POC"),
    ("LP-21", "LEND", "COPUR/SmartDock"),
    ("XBF-37", "XBF", "COPUR/chief-orchestrator"),
    ("DEN-1", "DEN", "COPUR/SmartDock"),
    ("PLT-1", "PLT", "COPUR/unregistered"),
]


def _registry(source):
    if source == "canonical":
        return GA.RepoRegistry(GA.CANONICAL_REPO_MAP)
    return GA.RepoRegistry.from_orchestrator_yaml(ROOT / "config/orchestrator.yaml")


@pytest.mark.parametrize("source", ["canonical", "config"])
@pytest.mark.parametrize("card,family,repo", ALLOWED)
def test_registered_targets_are_allowed(source, card, family, repo):
    assert _registry(source).validate(card, family, repo)[0]


@pytest.mark.parametrize("source", ["canonical", "config"])
@pytest.mark.parametrize("card,family,repo", DENIED)
def test_other_targets_remain_denied(source, card, family, repo):
    assert not _registry(source).validate(card, family, repo)[0]


def test_config_only_prefixes_and_repo_loading():
    reg = GA.RepoRegistry.from_config_dict(
        {"repos": [
            {"chief": "PLT", "repo": "COPUR/example", "gate_a_prefixes": ["abc"]},
            {"chief": "PLT", "repo": "COPUR/other", "gate_a_prefixes": "ABC"},
        ]}
    )
    assert reg.validate("ABC-1", "PLT", "COPUR/example")[0]
    assert not reg.validate("ABC-1", "PLT", "COPUR/other")[0]
    loaded = config.load(str(ROOT / "config/orchestrator.yaml"), env={})
    families = config.intake(loaded)["families"]
    assert families["PLT"]["repo"] == "COPUR/n8n-mcp"
    assert families["LEND"]["repo"] == "COPUR/enhanced-loan-management"


def test_registered_projects_reach_gate_a_and_unknown_projects_stay_quarantined(tmp_path):
    tracked = yaml.safe_load((ROOT / "config/orchestrator.yaml").read_text())
    assert {"LP", "XBF", "SMD"} <= set(tracked["gate_a"]["additional_projects"])
    data = {
        "kaneo": {"expected_owners": {"proj-plt-1": {"project": "PLT"}}},
        "gate_a": {
            "additional_projects": tracked["gate_a"]["additional_projects"],
            "roles": {
                "drafter": {"provider": "p1", "model": "m1", "effort": "medium"},
                "gate_a_checker": {"provider": "p1", "model": "m1", "effort": "high"},
                "subagent_worker": {"provider": "p1", "model": "m1", "effort": "low"},
            },
        },
    }
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(yaml.safe_dump(data))
    intake = tmp_path / "intake"
    intake.mkdir()
    for card, family, repo in [ALLOWED[0], ALLOWED[3], ALLOWED[7], ("AOUI-12", "AOUI", "COPUR/agentive-orchestrator-ui")]:
        (intake / f"{card.lower()}.md").write_text(
            f"ORDERS v2\nCard: {card}\nFamily: {family}\nRepository: {repo}\n"
        )
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    quarantine = tmp_path / "quarantine.json"
    started = []

    class Client:
        async def execute_workflow(self, wf, arg, **kw):
            started.append(arg.draft.card_key if hasattr(arg, "draft") else arg.get("card_key", ""))
            return {"status": "approved"}

        async def start_workflow(self, wf, arg, **kw):
            return await self.execute_workflow(wf, arg, **kw)

    result = asyncio.run(GAW.process_intake_once(
        Client(), intake_dir=intake, approvals_path=approvals, config_path=cfg,
        quarantine_path=quarantine, wait=True,
    ))
    assert sorted(started) == ["LP-21", "SMD-44", "XBF-37"]
    assert result["quarantined"] == 1
    assert list(json.loads(quarantine.read_text()).values()) == ["unknown_project:AOUI"]


@pytest.mark.parametrize("prefix", ["SMD", "XBF"])
def test_platform_feed_serves_delegated_families_after_priority_orders(tmp_path, prefix):
    orders = tmp_path / "orders"
    orders.mkdir()
    holds = tmp_path / "locks"
    holds.mkdir()
    approvals = tmp_path / "approvals.json"
    records = {}

    def add(name, card, family):
        p = orders / name
        p.write_text(f"ORDERS v2\nCard: {card}\nFamily: {family}\nBand: S1\n")
        records[card] = {"order_sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
        approvals.write_text(json.dumps(records))

    card = f"{prefix}-44"
    add("30-delegated.md", card, prefix)
    add("00-p0-stalled-04-plt-743.md", "PLT-743", "PLT")

    def nxt(family="PLT", seen=None):
        return CF.find_next_approved_order_for_family(
            family, orders_dir=orders, approvals_path=approvals, hold_dir=holds,
            seen_card_keys=seen or set(), order_hold_prefixes=(), approval_hold_phrases=(),
            held_cards=(), released_cards=(),
        )

    assert nxt()["card_key"] == "PLT-743"
    # Each card family now has its own feed schedule; the platform feed no longer takes its orders.
    assert nxt(seen={"PLT-743"}) is None
    assert nxt(family=prefix)["card_key"] == card
    assert nxt(family="DEN") is None
    (holds / f"{prefix}.hold").write_text("hold")
    assert nxt(family=prefix) is None
