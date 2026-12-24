"""TDD unit tests for UC-PLT-03 / PLT-FS-03 / PLT-F03: Automated Kaneo Intake Bridge to VM ChiefWorkflows."""
from __future__ import annotations

import hashlib
import json
import pathlib

import pytest

from orchestrator import config as C
from orchestrator.intake import bridge as B

ROOT = pathlib.Path(__file__).resolve().parents[2]

MAPPED_DESC = """# Card
## Use-case mapping
- **UseCaseId:** `UC-PLT-03`
- **FeatureSetId:** `PLT-FS-03`
- **FeatureId:** `PLT-F03`
- **Gherkin:** `plt/03_gemini_task_intake.feature`
- **WorkflowIdPattern:** `/plt/gemini-task-intake/intake-validation-pipeline/mvp-1/draft-validate-handoff/v01/<activity>`
"""


def test_unmapped_card_fails_closed_and_is_never_dispatched():
    res = B.parse_use_case_mapping("No mapping section here.")
    assert res["ok"] is False
    assert "mapping gap" in res["reason"]
    with pytest.raises(B.MappingGapError):
        B.require_use_case_mapping("No mapping section here.")


def test_mapped_card_parses_all_five_links():
    res = B.parse_use_case_mapping(MAPPED_DESC)
    assert res["ok"] is True
    assert res["mapping"]["UseCaseId"] == "UC-PLT-03"
    assert res["mapping"]["FeatureSetId"] == "PLT-FS-03"
    assert res["mapping"]["FeatureId"] == "PLT-F03"
    assert res["mapping"]["Gherkin"] == "plt/03_gemini_task_intake.feature"
    assert res["mapping"]["WorkflowIdPattern"].startswith("/plt/")


def test_el_approval_bound_to_order_sha256_and_zero_self_approval_path(tmp_path):
    # Zero drafter/intake self-approval function in bridge module
    for name in dir(B):
        assert not name.lower().startswith("approve")
        assert "record_el_approval" not in name.lower()

    order = tmp_path / "order.md"
    order.write_text("# Draft order\n", encoding="utf-8")
    approvals = tmp_path / "el-approvals.json"

    # Missing approval -> waiting_el_approval
    chk0 = B.verify_el_approval(approvals, card_key="PLT-10", order_path=order)
    assert chk0["approved"] is False
    assert chk0["status"] == "waiting_el_approval"

    # Matching sha256 -> approved
    sha = hashlib.sha256(order.read_bytes()).hexdigest()
    approvals.write_text(json.dumps({
        "PLT-10": {"card_key": "PLT-10", "order_path": str(order), "order_sha256": sha, "approved_by": "EL"}
    }), encoding="utf-8")
    chk1 = B.verify_el_approval(approvals, card_key="PLT-10", order_path=order)
    assert chk1["approved"] is True
    assert chk1["order_sha256"] == sha

    # Edit order after approval -> hash mismatch blocks dispatch
    order.write_text("# Draft order EDITED\n", encoding="utf-8")
    chk2 = B.verify_el_approval(approvals, card_key="PLT-10", order_path=order)
    assert chk2["approved"] is False
    assert chk2["status"] == "approval_sha_mismatch"


def test_happy_path_enqueues_chief_workflow_and_prevents_duplicates(tmp_path):
    order = tmp_path / "plt-uc-plt-03-order.md"
    order.write_text("# Approved order\n", encoding="utf-8")
    sha = hashlib.sha256(order.read_bytes()).hexdigest()
    approvals = tmp_path / "el-approvals.json"
    approvals.write_text(json.dumps({
        "PLT-10": {"card_key": "PLT-10", "order_path": str(order), "order_sha256": sha, "approved_by": "EL"}
    }), encoding="utf-8")
    dedupe_file = tmp_path / "enqueued.json"
    signals = []

    def fake_signaller(workflow_id, signal_name, payload, task_queue):
        signals.append((workflow_id, signal_name, payload, task_queue))

    card = {"card_key": "PLT-10", "task_id": "task-plt-10", "project": "PLT", "description": MAPPED_DESC}
    r1 = B.bridge_card_to_chief(
        card=card,
        order_path=order,
        approvals_file=approvals,
        dedupe_file=dedupe_file,
        families=B.VM_INTAKE_FAMILIES,
        signaller=fake_signaller,
    )
    assert r1["action"] == "enqueued"
    assert len(signals) == 1
    wf_id, sig, payload, tq = signals[0]
    assert wf_id == "chief-PLT"
    assert sig == "enqueue"
    assert tq == "chief-plt"
    assert payload["card_key"] == "PLT-10"
    assert payload["task_id"] == "task-plt-10"
    assert payload["order_path"] == str(order)
    assert sha[:12] in payload["attempt_key"]

    # Duplicate poll -> never signals twice
    r2 = B.bridge_card_to_chief(
        card=card,
        order_path=order,
        approvals_file=approvals,
        dedupe_file=dedupe_file,
        families=B.VM_INTAKE_FAMILIES,
        signaller=fake_signaller,
    )
    assert r2["action"] == "duplicate_already_enqueued"
    assert len(signals) == 1


def test_vm_intake_families_exclude_den_and_single_poller_colocated_on_chief_plt():
    fams = B.VM_INTAKE_FAMILIES
    assert set(fams.keys()) == {"CON", "LEND", "PLT", "OPF", "MSF"}
    assert "DEN" not in fams
    assert fams["LEND"]["kaneo_project"] == "ELMS"
    assert fams["PLT"]["chief_workflow_id"] == "chief-PLT"

    # Single poller check: only chief-plt runs intake worker
    assert B.should_colocate_intake("chief-plt", colocate_on="chief-plt") is True
    for q in ("chief-con", "chief-lend", "chief-opf", "chief-msf"):
        assert B.should_colocate_intake(q, colocate_on="chief-plt") is False


def test_reproducible_setup_chief_workers_script_is_portable():
    script = ROOT / "deploy" / "vm" / "setup-chief-workers.sh"
    assert script.exists(), "deploy/vm/setup-chief-workers.sh must exist"
    text = script.read_text(encoding="utf-8")
    assert "colocate_on: chief-plt" in text
    for fam in ("CON", "LEND", "PLT", "OPF", "MSF"):
        assert fam in text
    for forbidden in ("/Users/", "limactl", "keychain"):
        assert forbidden not in text
