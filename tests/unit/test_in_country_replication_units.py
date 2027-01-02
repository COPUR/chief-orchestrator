"""Red-first TDD unit and journey tests for ORCH-45 ([DM-SOV 11/14]):
Active-active in-country replication check.

Trace: ORCH-45 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-45
Gherkin: features/backlog/orch_45.feature
"""

from __future__ import annotations

import ast
import asyncio
import copy
import hashlib
import json
import pathlib
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import auth, config as cfg_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_45.feature"
STUDY_DOC_PATH = ROOT / "docs" / "adoption" / "dm-sov-11-in-country-replication-check.md"


def _valid_bidirectional_links() -> list[dict]:
    return [
        {
            "link_id": "ae-a-to-b",
            "data_classification": "raw_data",
            "source_node_id": "ae-dc1-primary",
            "source_country": "AE",
            "source_zone": "ae-north-1",
            "target_node_id": "ae-dc2-active",
            "target_country": "AE",
            "target_zone": "ae-south-1",
            "replication_mode": "synchronous",
            "ack_quorum": True,
            "tls_in_transit": True,
            "replication_lag_ms": 4,
        },
        {
            "link_id": "ae-b-to-a",
            "data_classification": "raw_data",
            "source_node_id": "ae-dc2-active",
            "source_country": "AE",
            "source_zone": "ae-south-1",
            "target_node_id": "ae-dc1-primary",
            "target_country": "AE",
            "target_zone": "ae-north-1",
            "replication_mode": "synchronous",
            "ack_quorum": True,
            "tls_in_transit": True,
            "replication_lag_ms": 5,
        },
        {
            "link_id": "tr-a-to-b",
            "data_classification": "raw_data",
            "source_node_id": "tr-dc1-primary",
            "source_country": "TR",
            "source_zone": "tr-west-1",
            "target_node_id": "tr-dc2-active",
            "target_country": "TR",
            "target_zone": "tr-central-1",
            "replication_mode": "sync_quorum",
            "ack_quorum": True,
            "tls_in_transit": True,
            "replication_lag_ms": 6,
        },
        {
            "link_id": "tr-b-to-a",
            "data_classification": "raw_data",
            "source_node_id": "tr-dc2-active",
            "source_country": "TR",
            "source_zone": "tr-central-1",
            "target_node_id": "tr-dc1-primary",
            "target_country": "TR",
            "target_zone": "tr-west-1",
            "replication_mode": "sync_quorum",
            "ack_quorum": True,
            "tls_in_transit": True,
            "replication_lag_ms": 5,
        },
    ]


def test_orch_45_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_45.feature missing"
    raw_text = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw_text)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-45", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-45"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw_text
    assert "handles that input" not in raw_text


def test_single_loader_in_country_replication_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    icr = cfg["in_country_replication"]
    assert icr["enabled"] is True
    assert icr["require_synchronous_mode"] is True
    assert icr["forbid_cross_country_raw_replication"] is True
    assert icr["allowed_replication_modes"] == ["synchronous", "sync_quorum"]
    assert icr["max_sync_lag_ms"] == 50
    assert [p["country"] for p in icr["country_pairs"]] == ["AE", "TR"]
    assert icr["study_doc"].endswith("docs/adoption/dm-sov-11-in-country-replication-check.md")
    assert icr["evidence_dir"].endswith("var/decision-llm/in-country-replication-evidence")
    assert icr["audit_log"].endswith("var/decision-llm/in-country-replication-audit.jsonl")
    assert icr["io_budget"]["max_network_calls"] == 0

    custom_ev = tmp_path / "rep-evidence"
    custom_audit = tmp_path / "rep-audit.jsonl"
    de_topology = [
        {
            "country": "DE",
            "site_a": {"node_id": "de-dc1-primary", "country": "DE", "zone": "de-central-1"},
            "site_b": {"node_id": "de-dc2-active", "country": "DE", "zone": "de-south-1"},
            "allowed_zones": ["de-central-1", "de-south-1"],
        }
    ]
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_IN_COUNTRY_REP_EVIDENCE_DIR": str(custom_ev),
            "CHIEF_IN_COUNTRY_REP_AUDIT_LOG": str(custom_audit),
            "CHIEF_IN_COUNTRY_REP_MAX_SYNC_LAG_MS": "25",
            "CHIEF_IN_COUNTRY_REP_TOPOLOGY_JSON": json.dumps(de_topology),
        },
    )
    assert cfg_env["in_country_replication"]["evidence_dir"] == str(custom_ev)
    assert cfg_env["in_country_replication"]["audit_log"] == str(custom_audit)
    assert cfg_env["in_country_replication"]["max_sync_lag_ms"] == 25
    assert [p["country"] for p in cfg_env["in_country_replication"]["country_pairs"]] == ["DE"]

    for bad_env in (
        {"CHIEF_IN_COUNTRY_REP_TOPOLOGY_JSON": "{not-valid-json"},
        {"CHIEF_IN_COUNTRY_REP_TOPOLOGY_JSON": json.dumps({"not": "a-list"})},
        {"CHIEF_IN_COUNTRY_REP_MAX_SYNC_LAG_MS": "abc"},
    ):
        with pytest.raises(cfg_mod.ConfigError):
            cfg_mod.load(None, env=bad_env)

    invalid_patches = [
        ({"in_country_replication": {"enabled": False}}, "in_country_replication.enabled"),
        ({"in_country_replication": {"require_synchronous_mode": False}}, "require_synchronous_mode"),
        (
            {"in_country_replication": {"forbid_cross_country_raw_replication": False}},
            "forbid_cross_country_raw_replication",
        ),
        (
            {"in_country_replication": {"allowed_replication_modes": ["async"]}},
            "allowed_replication_modes",
        ),
        ({"in_country_replication": {"max_sync_lag_ms": -1}}, "max_sync_lag_ms"),
        ({"in_country_replication": {"country_pairs": []}}, "country_pairs"),
        (
            {
                "in_country_replication": {
                    "country_pairs": [
                        {
                            "country": "AE",
                            "site_a": {"node_id": "ae-dc1", "country": "AE", "zone": "ae-north-1"},
                            "site_b": {"node_id": "tr-dc2", "country": "TR", "zone": "ae-south-1"},
                            "allowed_zones": ["ae-north-1", "ae-south-1"],
                        }
                    ]
                }
            },
            "country_pairs",
        ),
        (
            {
                "in_country_replication": {
                    "country_pairs": [
                        {
                            "country": "AE",
                            "site_a": {"node_id": "ae-same", "country": "AE", "zone": "ae-north-1"},
                            "site_b": {"node_id": "ae-same", "country": "AE", "zone": "ae-south-1"},
                            "allowed_zones": ["ae-north-1", "ae-south-1"],
                        }
                    ]
                }
            },
            "country_pairs",
        ),
        (
            {
                "in_country_replication": {
                    "country_pairs": [
                        {
                            "country": "AE",
                            "site_a": {"node_id": "ae-dc1", "country": "AE", "zone": "ae-north-1"},
                            "site_b": {"node_id": "ae-dc2", "country": "AE", "zone": "ae-north-1"},
                            "allowed_zones": ["ae-north-1", "ae-south-1"],
                        }
                    ]
                }
            },
            "country_pairs",
        ),
        ({"in_country_replication": {"evidence_dir": "  "}}, "evidence_dir"),
        ({"in_country_replication": {"audit_log": ""}}, "audit_log"),
        ({"in_country_replication": {"study_doc": ""}}, "study_doc"),
        ({"in_country_replication": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"in_country_replication": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_temporal_journey_verifies_in_country_active_active_pairs_and_stores_evidence(tmp_path):
    from orchestrator.decision_llm import in_country_replication as ICR

    assert STUDY_DOC_PATH.is_file(), "Committed DM-SOV 11/14 study/adoption report missing"
    doc_md = STUDY_DOC_PATH.read_text(encoding="utf-8")
    for token in (
        "ORCH-45",
        "DM-SOV 11/14",
        "in_country_replication",
        "active-active",
        "synchronous",
        "cross_country_replication_target",
    ):
        assert token in doc_md

    cfg = cfg_mod.load(None, env={})
    rep_cfg = copy.deepcopy(cfg["in_country_replication"])
    rep_cfg["evidence_dir"] = str(tmp_path / "evidence")
    rep_cfg["audit_log"] = str(tmp_path / "audit.jsonl")

    lead = {"user": "eng-lead", "role": "lead"}
    links = _valid_bidirectional_links()

    async def _run_workflow() -> dict:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            task_queue = f"icr-tq-{uuid.uuid4().hex[:8]}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with Worker(
                    env.client,
                    task_queue=task_queue,
                    workflows=[ICR.InCountryReplicationCheckWorkflow],
                    activities=[ICR.verify_in_country_replication_activity],
                    activity_executor=pool,
                ):
                    return await env.client.execute_workflow(
                        ICR.InCountryReplicationCheckWorkflow.run,
                        {
                            "rep_cfg": rep_cfg,
                            "check_id": "icr-check-20261216-01",
                            "replication_links": links,
                            "actor": lead,
                        },
                        id=f"wf-icr-{uuid.uuid4().hex[:8]}",
                        task_queue=task_queue,
                    )

    receipt = asyncio.run(_run_workflow())
    assert receipt["status"] == "verified_in_country"
    assert receipt["idempotent_replay"] is False
    assert receipt["countries_verified"] == ["AE", "TR"]
    assert receipt["links_verified"] == 4
    assert receipt["cross_country_targets_detected"] == 0
    assert receipt["all_synchronous"] is True
    assert len(receipt["evidence_sha256"]) == 64
    assert receipt["io_usage"]["network_calls"] == 0

    stored = ICR.read_replication_evidence(
        rep_cfg,
        check_id="icr-check-20261216-01",
        actor={"user": "trainer-bot", "role": "trainer"},
    )
    assert stored["evidence_sha256"] == receipt["evidence_sha256"]
    assert stored["per_country_status"]["AE"]["bidirectional_active_active"] is True
    assert stored["per_country_status"]["TR"]["bidirectional_active_active"] is True

    chain = ICR.verify_audit_chain(rep_cfg, actor={"user": "orch-bot", "role": "orchestrator"})
    assert chain["valid"] is True
    assert chain["entries"] == 1


def test_negative_out_of_country_targets_spoofed_endpoints_async_incomplete_pair_and_idempotency(tmp_path):
    from orchestrator.decision_llm import in_country_replication as ICR

    cfg = cfg_mod.load(None, env={})
    rep_cfg = copy.deepcopy(cfg["in_country_replication"])
    rep_cfg["evidence_dir"] = str(tmp_path / "evidence")
    rep_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    # 1. Explicit cross-country replication target (AE -> TR) fails closed
    cross_country = _valid_bidirectional_links()
    cross_country[0]["target_country"] = "TR"
    cross_country[0]["target_node_id"] = "tr-dc1-primary"
    cross_country[0]["target_zone"] = "tr-west-1"

    # 2. Spoofed target_country == "AE" but target_node_id belongs to TR -> fails closed as cross_country_replication_target
    spoofed_foreign_node = _valid_bidirectional_links()
    spoofed_foreign_node[0]["target_node_id"] = "tr-dc2-active"

    # 3. Spoofed target_country == "AE" and domestic node, but foreign zone -> fails closed
    spoofed_foreign_zone = _valid_bidirectional_links()
    spoofed_foreign_zone[0]["target_zone"] = "eu-west-1"

    # 4. Unregistered external target node claiming AE -> fails closed as outside_country_active_active_pair
    unapproved_node = _valid_bidirectional_links()
    unapproved_node[0]["target_node_id"] = "ae-rogue-shadow-dc3"

    # 5. Asynchronous raw-data replication -> fails closed
    async_mode = _valid_bidirectional_links()
    async_mode[1]["replication_mode"] = "asynchronous"

    # 6. Synchronous mode without quorum ack -> fails closed
    no_quorum = _valid_bidirectional_links()
    no_quorum[1]["ack_quorum"] = False

    # 7. Unencrypted replication link -> fails closed
    no_tls = _valid_bidirectional_links()
    no_tls[2]["tls_in_transit"] = False

    # 8. Excessive synchronous lag -> fails closed
    high_lag = _valid_bidirectional_links()
    high_lag[2]["replication_lag_ms"] = 250

    # 9. Missing reverse active-active link in TR -> fails closed
    incomplete_pair = _valid_bidirectional_links()[:-1]

    # 10. Self-loop source == target -> fails closed
    self_loop = _valid_bidirectional_links()
    self_loop[0]["target_node_id"] = "ae-dc1-primary"
    self_loop[0]["target_zone"] = "ae-north-1"

    # 11. Unconfigured source country -> fails closed
    unknown_country = _valid_bidirectional_links()
    unknown_country.append(
        {
            "link_id": "us-a-to-b",
            "data_classification": "raw_data",
            "source_node_id": "us-dc1",
            "source_country": "US",
            "source_zone": "us-east-1",
            "target_node_id": "us-dc2",
            "target_country": "US",
            "target_zone": "us-west-2",
            "replication_mode": "synchronous",
            "ack_quorum": True,
            "tls_in_transit": True,
            "replication_lag_ms": 5,
        }
    )

    cases = [
        (cross_country, "cross_country_replication_target"),
        (spoofed_foreign_node, "cross_country_replication_target"),
        (spoofed_foreign_zone, "outside_country_active_active_pair"),
        (unapproved_node, "outside_country_active_active_pair"),
        (async_mode, "asynchronous_raw_replication_forbidden"),
        (no_quorum, "asynchronous_raw_replication_forbidden"),
        (no_tls, "unencrypted_replication_link"),
        (high_lag, "sync_lag_budget_exceeded"),
        (incomplete_pair, "incomplete_active_active_pair"),
        (self_loop, "self_loop_not_active_active"),
        (unknown_country, "unconfigured_country"),
        ([], "empty_replication_links"),
    ]
    for idx, (bad_links, expected_code) in enumerate(cases):
        with pytest.raises(ICR.InCountryReplicationError) as exc_info:
            ICR.verify_and_store_replication_evidence(
                rep_cfg,
                check_id=f"bad-check-{idx}",
                replication_links=bad_links,
                actor=lead,
            )
        assert exc_info.value.reason_code == expected_code

    # Zero partial state written across all failed runs
    assert not pathlib.Path(rep_cfg["evidence_dir"]).exists()
    assert not pathlib.Path(rep_cfg["audit_log"]).exists()

    # Now run a valid check twice -> idempotent replay with zero duplicate audit entries
    valid_links = _valid_bidirectional_links()
    first = ICR.verify_and_store_replication_evidence(
        rep_cfg,
        check_id="idem-check-01",
        replication_links=valid_links,
        actor=lead,
    )
    second = ICR.verify_and_store_replication_evidence(
        rep_cfg,
        check_id="idem-check-01",
        replication_links=valid_links,
        actor=lead,
    )
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert second["evidence_sha256"] == first["evidence_sha256"]
    assert second["io_usage"]["writes"] == 0
    assert ICR.verify_audit_chain(rep_cfg, actor=lead)["entries"] == 1

    # Re-using check_id with different link observations fails closed
    altered_links = _valid_bidirectional_links()
    altered_links[0]["replication_lag_ms"] = 12
    with pytest.raises(ICR.InCountryReplicationError) as exc_conflict:
        ICR.verify_and_store_replication_evidence(
            rep_cfg,
            check_id="idem-check-01",
            replication_links=altered_links,
            actor=lead,
        )
    assert exc_conflict.value.reason_code == "conflicting_check_id_payload"


def test_rbac_tamper_detection_io_budget_and_static_hygiene(tmp_path):
    from orchestrator import static_io_rules as SIR
    from orchestrator.decision_llm import in_country_replication as ICR

    cfg = cfg_mod.load(None, env={})
    rep_cfg = copy.deepcopy(cfg["in_country_replication"])
    rep_cfg["evidence_dir"] = str(tmp_path / "evidence")
    rep_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    # RBAC default deny for anonymous, viewer, and release-manager
    for unpriv in (
        None,
        {"user": "anon", "role": ""},
        {"user": "v1", "role": "viewer"},
        {"user": "rm1", "role": "release-manager"},
    ):
        assert not auth.can((unpriv or {}).get("role"), "replication.sovereignty.check")
        assert not auth.can((unpriv or {}).get("role"), "replication.sovereignty.read")
        with pytest.raises(PermissionError):
            ICR.verify_and_store_replication_evidence(
                rep_cfg,
                check_id="unpriv-check",
                replication_links=_valid_bidirectional_links(),
                actor=unpriv,
            )
        with pytest.raises(PermissionError):
            ICR.verify_audit_chain(rep_cfg, actor=unpriv)
        with pytest.raises(PermissionError):
            ICR.read_replication_evidence(rep_cfg, check_id="unpriv-check", actor=unpriv)

    # Unsafe check_id path traversal rejected fail-closed
    for bad_id in ("", "../escape", "bad/slash"):
        with pytest.raises(ICR.InCountryReplicationError) as exc_id:
            ICR.verify_and_store_replication_evidence(
                rep_cfg,
                check_id=bad_id,
                replication_links=_valid_bidirectional_links(),
                actor=lead,
            )
        assert exc_id.value.reason_code == "invalid_check_id"

    # Disabled policy at runtime fails closed
    disabled_cfg = copy.deepcopy(rep_cfg)
    disabled_cfg["enabled"] = False
    with pytest.raises(ICR.InCountryReplicationError) as exc_dis:
        ICR.verify_and_store_replication_evidence(
            disabled_cfg,
            check_id="dis-check",
            replication_links=_valid_bidirectional_links(),
            actor=lead,
        )
    assert exc_dis.value.reason_code == "replication_policy_disabled"

    # Missing evidence check_id fails closed
    with pytest.raises(ICR.InCountryReplicationError) as exc_miss:
        ICR.read_replication_evidence(rep_cfg, check_id="does-not-exist", actor=lead)
    assert exc_miss.value.reason_code == "evidence_not_found"

    # Write valid evidence, then test I/O budget overrun, evidence tamper, and audit tamper
    ICR.verify_and_store_replication_evidence(
        rep_cfg,
        check_id="tamper-check-01",
        replication_links=_valid_bidirectional_links(),
        actor=lead,
    )

    zero_read_cfg = copy.deepcopy(rep_cfg)
    zero_read_cfg["io_budget"]["max_reads"] = 0
    with pytest.raises(ICR.InCountryReplicationError) as exc_io:
        ICR.verify_audit_chain(zero_read_cfg, actor=lead)
    assert exc_io.value.reason_code == "io_budget_exceeded"

    # Tamper with stored evidence JSON -> read_replication_evidence fails closed
    ev_file = pathlib.Path(rep_cfg["evidence_dir"]) / "tamper-check-01" / "replication_evidence.json"
    ev_obj = json.loads(ev_file.read_text(encoding="utf-8"))
    ev_obj["cross_country_targets_detected"] = 99
    ev_file.write_text(json.dumps(ev_obj, sort_keys=True), encoding="utf-8")
    with pytest.raises(ICR.InCountryReplicationError) as exc_ev_tamper:
        ICR.read_replication_evidence(rep_cfg, check_id="tamper-check-01", actor=lead)
    assert exc_ev_tamper.value.reason_code == "evidence_tampered"

    # Tamper with audit log entry -> verify_audit_chain fails closed
    audit_p = pathlib.Path(rep_cfg["audit_log"])
    lines = audit_p.read_text(encoding="utf-8").splitlines()
    tampered_audit = json.loads(lines[0])
    tampered_audit["links_verified"] = 999
    lines[0] = json.dumps(tampered_audit, sort_keys=True)
    audit_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(ICR.InCountryReplicationError) as exc_aud_tamper:
        ICR.verify_audit_chain(rep_cfg, actor=lead)
    assert exc_aud_tamper.value.reason_code == "audit_chain_tampered"

    # Static hygiene: zero direct env reads outside config.py, zero redis imports, zero new static I/O findings
    mod_path = ROOT / "src" / "orchestrator" / "decision_llm" / "in_country_replication.py"
    src = mod_path.read_text(encoding="utf-8")
    assert "os.environ" not in src and "os.getenv" not in src
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all("redis" not in a.name.lower() for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert "redis" not in (node.module or "").lower()
    static_eval = SIR.evaluate_repository(ROOT, baseline_path=ROOT / "policy" / "static-io-baseline.json")
    assert static_eval["ok"] is True, static_eval["new_violations"]
