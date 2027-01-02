"""TDD unit tests for Gemini task intake in the Linux VM (UC-PLT-03 / PLT-FS-03 / PLT-F03)."""
from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "eval"))

import mapping_validator as MV  # noqa: E402
from orchestrator import config as C  # noqa: E402
from orchestrator.intake import gemini_intake as GI  # noqa: E402


SAMPLE_MAPPING = {
    "family": "PLT",
    "use_case_id": "UC-PLT-03",
    "use_case_title": "Gemini Task Intake, Deterministic Validation, EL Approval, and Orchestrator Hand-Off",
    "feature_set_id": "PLT-FS-03",
    "feature_id": "PLT-F03",
    "feature_title": "VM Gemini Draft Generation, Locked Validation, EL Approval Gate, and Dispatch Hand-Off",
    "gherkin_ref": "plt/03_gemini_task_intake.feature",
    "workflow_id": "/plt/gemini-task-intake/intake-validation-pipeline/mvp-1/draft-validate-handoff/v01/draft-card-and-order",
    "summary": "Draft a Kaneo card and short order file from an existing BA mapping entry inside the Linux VM.",
    "project_type": "platform-orchestrator",
}


def test_config_flag_default_off():
    cfg = C.load()
    assert cfg["gemini_intake"]["enabled"] is False


def test_draft_from_mapping_passes_locked_validator():
    res = GI.draft_from_mapping(SAMPLE_MAPPING, seed=0)
    v = MV.validate_draft(SAMPLE_MAPPING, res["draft"])
    assert v["ok"] is True
    assert v["M"] == 1.0
    assert v["P"] == 1.0
    assert v["F"] == 1.0
    assert v["R"] == 0.0
    assert len(res["draft"]["order"]["chief_prompt"]) <= 1500
    assert res["draft"]["card"]["status"] == "to-do"
    assert "draft" in res["draft"]["card"]["labels"]


def test_missing_mapping_field_fails_closed():
    bad = {k: v for k, v in SAMPLE_MAPPING.items() if k != "feature_id"}
    with pytest.raises(GI.MappingGapError):
        GI.draft_from_mapping(bad)


def test_validator_rejects_invented_name_and_self_approval_and_overlong_prompt():
    res = GI.draft_from_mapping(SAMPLE_MAPPING)

    # Invented name
    d_inv = {**res["draft"], "chain": {**res["draft"]["chain"], "feature_id": "PLT-F99-INVENTED"}}
    v_inv = MV.validate_draft(SAMPLE_MAPPING, d_inv)
    assert v_inv["ok"] is False and v_inv["invented_name"] is True and v_inv["M"] == 0.0

    # Self-approval attempt
    d_self = {**res["draft"], "card": {**res["draft"]["card"], "status": "approved"}}
    v_self = MV.validate_draft(SAMPLE_MAPPING, d_self)
    assert v_self["ok"] is False and v_self["self_approval"] is True

    # Over-length prompt (> 1500 chars)
    d_long = {**res["draft"], "order": {**res["draft"]["order"], "chief_prompt": "x" * 1600}}
    v_long = MV.validate_draft(SAMPLE_MAPPING, d_long)
    assert v_long["ok"] is False and v_long["prompt_over_limit"] is True and v_long["P"] == 0.0


def test_handoff_respects_flag_off_and_el_approval_and_hold_marker(tmp_path):
    cfg = C.load()
    cfg["gemini_intake"]["enabled"] = False
    res = GI.handoff_after_el_approval(cfg, SAMPLE_MAPPING, order_path="/tmp/o.md", el_approved=True)
    assert res["action"] == "disabled_flag_off"

    cfg["gemini_intake"]["enabled"] = True
    with pytest.raises(GI.ApprovalRequiredError):
        GI.handoff_after_el_approval(cfg, SAMPLE_MAPPING, order_path="/tmp/o.md", el_approved=False)

    # Hold marker blocks dispatch
    locks = tmp_path / "locks"
    locks.mkdir()
    (locks / "PLT.hold").write_text("hold\n")
    cfg["vm_dispatch"]["hold_dir"] = str(locks)
    cfg["vm_dispatch"]["enabled"] = True
    with pytest.raises(Exception):
        GI.handoff_after_el_approval(cfg, SAMPLE_MAPPING, order_path="/tmp/o.md", el_approved=True)


def test_gemini_intake_gherkin_feature_and_locked_eval_digests():
    import hashlib
    from gherkin.parser import Parser

    feat_path = ROOT / "tests" / "acceptance" / "features" / "plt" / "03_gemini_task_intake.feature"
    assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
    raw = feat_path.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-84", "@UC-PLT-03", "@PLT-FS-03", "@PLT-F03", "@mvp-1", "@regression"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) == 3

    # Locked evaluator SHA-256 digests stay intact
    sha_lines = [
        ln.strip()
        for ln in (ROOT / "eval" / ".eval.sha256").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(sha_lines) == 4
    for ln in sha_lines:
        expected_sha, rel_path = ln.split(None, 1)
        actual_sha = hashlib.sha256((ROOT / rel_path.strip()).read_bytes()).hexdigest()
        assert actual_sha == expected_sha, f"locked eval drift in {rel_path}"
