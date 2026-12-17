"""RED unit & journey tests for ORCH-22: Decision pipeline 3/8 (Area tagging across five knowledge areas)."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest

from orchestrator import auth as A, config as C
from orchestrator.decision_llm import area_tagger as AT, eval_harness


FIVE_AREAS = ("management/decision", "technology/architecture", "implementation", "business", "data")


def test_area_tagging_config_and_rbac():
    c = C.load(env={})
    acfg = c["decision_pipeline"]["area"]
    assert tuple(acfg["areas"]) == FIVE_AREAS
    assert acfg["io_budget"]["max_reads"] >= 1
    assert acfg["io_budget"]["max_writes"] >= 1
    assert acfg["io_budget"]["max_network_calls"] == 0
    assert A.can("orchestrator", "pipeline.tag") is True
    assert A.can("viewer", "pipeline.tag") is False


def test_rules_first_multilabel_classifier_fallback_and_propagation(tmp_path):
    c = C.load(env={})
    c["decision_pipeline"]["area"]["output_file"] = str(tmp_path / "tagged_chains.jsonl.gz")

    fallback_calls = []

    def fake_classifier(item: dict) -> object:
        fallback_calls.append(item["id"])
        if item["id"] == "ambiguous-valid":
            return {"areas": ["business", "management/decision"]}
        return {"areas": ["unknown_area_injection"]}

    items = [
        {"id": "c1", "agent_name": "data-architect", "text": "Review postgres schema"},
        {"id": "c2", "agent_name": "application-architect", "text": "Refactor SQL migration and Kubernetes service"},
        {"id": "ambiguous-valid", "agent_name": "", "text": "Quick note from meeting"},
        {"id": "ambiguous-bad", "agent_name": "", "text": "Unclear scratchpad"},
    ]

    with pytest.raises(PermissionError):
        AT.tag_items(c, items, actor={"user": "viewer-1", "role": "viewer"}, classifier=fake_classifier)

    res = AT.tag_items(c, items, actor={"user": "orch-1", "role": "orchestrator"}, classifier=fake_classifier)
    # Classifier asked ONLY when rules could not decide
    assert fallback_calls == ["ambiguous-valid", "ambiguous-bad"]

    by_id = {it["id"]: it for it in res["items"]}
    # Role rule tags data architect -> ["data"], source="rule"
    assert by_id["c1"]["area_tags"] == ["data"]
    assert by_id["c1"]["tag_source"] == "rule"

    # Multi-label role + keyword -> application-architect gives technology/architecture + implementation (+ data from SQL keyword)
    assert set(by_id["c2"]["area_tags"]) >= {"technology/architecture", "implementation", "data"}
    assert by_id["c2"]["tag_source"] == "rule"

    # Classifier valid fallback accepted
    assert set(by_id["ambiguous-valid"]["area_tags"]) == {"business", "management/decision"}
    assert by_id["ambiguous-valid"]["tag_source"] == "model"

    # Classifier invalid fallback leaves item untagged & flagged
    assert by_id["ambiguous-bad"]["area_tags"] == []
    assert by_id["ambiguous-bad"]["tag_source"] == "untagged"
    assert by_id["ambiguous-bad"]["flagged_untagged"] is True

    assert res["metrics"]["rule_first_share"] == pytest.approx(0.5)
    assert res["metrics"]["untagged_share"] == pytest.approx(0.25)

    # Propagate tags onto chains, derived lessons, and preference pairs
    chain = {
        "card_key": "ORCH-200",
        "conversations": [by_id["c1"], by_id["c2"]],
        "lessons": [{"lesson_id": "L1", "text": "Pin DB migration order"}],
        "preference_pairs": [{"chosen": "use parameterized SQL", "rejected": "string concat"}],
    }
    prop = AT.propagate_chain_tags(c, [chain], actor={"user": "orch-1", "role": "orchestrator"})
    ch_out = prop["chains"][0]
    expected_areas = set(by_id["c1"]["area_tags"]) | set(by_id["c2"]["area_tags"])
    assert set(ch_out["area_tags"]) == expected_areas
    assert set(ch_out["lessons"][0]["area_tags"]) == expected_areas
    assert set(ch_out["preference_pairs"][0]["area_tags"]) == expected_areas


def test_area_tagging_locked_fixture_macro_f1_and_io_budget(tmp_path, monkeypatch):
    c = C.load(env={})
    c["decision_pipeline"]["area"]["output_file"] = str(tmp_path / "tagged_chains.jsonl.gz")

    root = pathlib.Path(__file__).resolve().parents[2]
    fx_path = root / "regression" / "decision-area-fixture.jsonl"
    sha_path = root / "regression" / "decision-area-fixture.jsonl.sha256"
    fx_items = eval_harness.load_locked_eval(fx_path, sha_path)
    expected_sha = sha_path.read_text(encoding="utf-8").split()[0]
    assert hashlib.sha256(fx_path.read_bytes()).hexdigest() == expected_sha

    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    t0 = time.perf_counter()
    res = AT.evaluate_locked_sample(c, fx_items, actor={"user": "orch-1", "role": "orchestrator"})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    budget = c["decision_pipeline"]["area"]["io_budget"]
    assert res["io_metrics"]["reads"] <= budget["max_reads"]
    assert res["io_metrics"]["writes"] <= budget["max_writes"]
    assert res["io_metrics"]["network_calls"] <= budget["max_network_calls"]
    assert elapsed_ms <= budget["max_latency_ms"]
    assert res["metrics"]["macro_f1"] >= 0.85
    assert res["metrics"]["accuracy"] >= 0.85
