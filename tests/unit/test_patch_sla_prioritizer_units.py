"""Red-first TDD unit & acceptance tests for PLT-131:
[FS-ISAC #3] Compress patching: patch SLAs with EPSS and CISA KEV prioritization.

Trace: PLT-131 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-131 / UC-PLT-07 / PLT-FS-05 / PLT-F09
Gherkin: features/backlog/plt_131.feature
"""

from __future__ import annotations

import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_131.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-131-fs-isac-3-epss-kev-patch-sla.md"


def test_plt_131_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_131.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-131",
        "@FS-ISAC-3",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-131",
        "@UC-PLT-07",
        "@PLT-FS-05",
        "@PLT-F09",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_patch_sla_prioritization_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.patch_sla_prioritization_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-131"
    assert defaults["kev_sla_hours"] == 48
    assert defaults["critical_epss_sla_hours"] == 72
    assert defaults["critical_cvss_sla_hours"] == 168
    assert defaults["high_sla_hours"] == 336
    assert defaults["medium_sla_hours"] == 720
    assert defaults["low_sla_hours"] == 2160
    assert defaults["epss_high_threshold"] == 0.50
    assert defaults["epss_elevated_threshold"] == 0.10
    assert defaults["kpi_min_kev_pct"] == 100.0
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/epss-kev-patch-sla/platform-security-resilience/mvp-1/patch-sla-prioritizer/v01/prioritize-patch-queue"
    )

    over = config.patch_sla_prioritization_env(
        {
            "CHIEF_PATCH_SLA_ENABLED": "false",
            "CHIEF_PATCH_SLA_KEV_HOURS": "24",
            "CHIEF_PATCH_SLA_CRITICAL_EPSS_HOURS": "48",
            "CHIEF_PATCH_SLA_EPSS_HIGH_THRESHOLD": "0.60",
            "CHIEF_PATCH_SLA_EPSS_ELEVATED_THRESHOLD": "0.15",
        }
    )
    assert over["enabled"] is False
    assert over["kev_sla_hours"] == 24
    assert over["critical_epss_sla_hours"] == 48
    assert over["epss_high_threshold"] == 0.60
    assert over["epss_elevated_threshold"] == 0.15

    for bad_env in (
        {"CHIEF_PATCH_SLA_ENABLED": "maybe"},
        {"CHIEF_PATCH_SLA_KEV_HOURS": "0"},
        {"CHIEF_PATCH_SLA_KEV_HOURS": "not-an-int"},
        # Inverted SLA compression (KEV slower than critical-EPSS) must fail closed!
        {"CHIEF_PATCH_SLA_KEV_HOURS": "96", "CHIEF_PATCH_SLA_CRITICAL_EPSS_HOURS": "72"},
        {"CHIEF_PATCH_SLA_CRITICAL_EPSS_HOURS": "200", "CHIEF_PATCH_SLA_CRITICAL_CVSS_HOURS": "168"},
        {"CHIEF_PATCH_SLA_EPSS_HIGH_THRESHOLD": "1.5"},
        {"CHIEF_PATCH_SLA_EPSS_HIGH_THRESHOLD": "0.0"},
        {"CHIEF_PATCH_SLA_EPSS_ELEVATED_THRESHOLD": "0.80", "CHIEF_PATCH_SLA_EPSS_HIGH_THRESHOLD": "0.50"},
        {"CHIEF_PATCH_SLA_KPI_MIN_KEV_PCT": "95.0"},
        {"CHIEF_PATCH_SLA_WORKFLOW_ID": "/invalid/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.patch_sla_prioritization_env(bad_env)


def test_kev_and_high_epss_findings_get_compressed_slas_rank_ahead_of_cvss_alone_and_meet_kpi_100(tmp_path):
    from orchestrator import config, patch_sla_prioritizer as psp

    policy = psp.PatchSlaPolicy.from_env(config.patch_sla_prioritization_env({}))
    audit_path = tmp_path / "patch-sla-audit.jsonl"

    kev_catalog = psp.parse_cisa_kev_catalog(
        json.dumps(
            {
                "title": "CISA Known Exploited Vulnerabilities Catalog",
                "vulnerabilities": [
                    {
                        "cveID": "CVE-2026-24400",
                        "vendorProject": "AssertJ",
                        "product": "assertj-core",
                        "dateAdded": "2026-12-01",
                        "dueDate": "2026-12-22",
                        "knownRansomwareCampaignUse": "Known",
                    }
                ],
            }
        )
    )
    epss_feed = psp.parse_epss_scores(
        json.dumps(
            {
                "status": "OK",
                "data": [
                    {"cve": "CVE-2026-24400", "epss": "0.9120", "percentile": "0.9960"},
                    {"cve": "CVE-2026-31001", "epss": "0.6800", "percentile": "0.9750"},
                    {"cve": "CVE-2026-11111", "epss": "0.0040", "percentile": "0.1200"},
                ],
            }
        )
    )

    engine = psp.PatchSlaPrioritizer(
        policy=policy,
        audit_log_path=audit_path,
        kev_catalog=kev_catalog,
        epss_scores=epss_feed,
    )

    # Notice:
    # - CVE-2026-11111 has CVSS 9.8 (Critical) but EPSS 0.004 and NOT in KEV -> 168h SLA
    # - CVE-2026-31001 has CVSS 8.1 (High) and EPSS 0.68 (>= 0.50) -> 72h SLA
    # - CVE-2026-24400 has CVSS 7.5 (High, LOWER CVSS than both!) but IS on CISA KEV -> 48h SLA (shortest!)
    # - CVE-2026-40002 has CVSS 7.4, EPSS 0.12 -> 336h SLA
    # - CVE-2026-50003 has CVSS 5.3, EPSS 0.02 -> 720h SLA
    # - CVE-2026-60004 has CVSS 2.8, EPSS 0.01 -> 2160h SLA
    ingest = engine.ingest_findings(
        [
            {
                "cve_id": "CVE-2026-11111",
                "repo": "COPUR/AgentiveArchitectureFW_v3",
                "component": "net.sf.jasperreports:jasperreports",
                "cvss": 9.8,
                "epss": 0.004,
                "kev": False,
                "detected_at": "2026-12-10T00:00:00Z",
            },
            {
                "cve_id": "CVE-2026-31001",
                "repo": "COPUR/SmartDock",
                "component": "io.netty:netty-codec-http",
                "cvss": 8.1,
                "epss": 0.10,  # enriched to 0.68 from EPSS feed!
                "kev": False,
                "detected_at": "2026-12-10T00:00:00Z",
            },
            {
                "cve_id": "CVE-2026-24400",
                "repo": "COPUR/khala-game_v01",
                "component": "org.assertj:assertj-core",
                "cvss": 7.5,
                "epss": 0.20,  # enriched to 0.912 from EPSS feed and matched in CISA KEV catalog!
                "kev": False,
                "detected_at": "2026-12-10T00:00:00Z",
            },
            {
                "cve_id": "CVE-2026-40002",
                "repo": "COPUR/chief-orchestrator",
                "component": "urllib3",
                "cvss": 7.4,
                "epss": 0.12,
                "kev": False,
                "detected_at": "2026-12-10T00:00:00Z",
            },
            {
                "cve_id": "CVE-2026-50003",
                "repo": "COPUR/chief-orchestrator",
                "component": "jinja2",
                "cvss": 5.3,
                "epss": 0.02,
                "kev": False,
                "detected_at": "2026-12-10T00:00:00Z",
            },
            {
                "cve_id": "CVE-2026-60004",
                "repo": "COPUR/chief-orchestrator",
                "component": "pygments",
                "cvss": 2.8,
                "epss": 0.01,
                "kev": False,
                "detected_at": "2026-12-10T00:00:00Z",
            },
        ]
    )
    assert ingest.accepted is True
    assert ingest.violations == ()

    ranked = engine.rank_patch_queue()
    assert [item.cve_id for item in ranked] == [
        "CVE-2026-24400",  # P0: CISA KEV (CVSS 7.5 beats CVSS 9.8!) -> 48h
        "CVE-2026-31001",  # P1: High EPSS 0.68 (CVSS 8.1 beats CVSS 9.8 low-EPSS!) -> 72h
        "CVE-2026-11111",  # P2: Critical CVSS 9.8 (low EPSS 0.004) -> 168h
        "CVE-2026-40002",  # P3: High CVSS / elevated EPSS -> 336h
        "CVE-2026-50003",  # P4: Medium CVSS -> 720h
        "CVE-2026-60004",  # P5: Low CVSS -> 2160h
    ]
    assert ranked[0].in_kev is True
    assert ranked[0].sla_hours == 48
    assert ranked[0].priority_tier == "P0_KEV"
    assert ranked[0].due_at == "2026-12-12T00:00:00+00:00"
    assert ranked[1].sla_hours == 72
    assert ranked[1].priority_tier == "P1_HIGH_EPSS"
    assert ranked[2].sla_hours == 168
    assert ranked[2].priority_tier == "P2_CRITICAL_CVSS"
    assert ranked[3].sla_hours == 336
    assert ranked[4].sla_hours == 720
    assert ranked[5].sla_hours == 2160

    # Patch the KEV finding within 30 hours (<= 48h SLA) -> KPI kev_findings_patched_within_sla_pct == 100.0!
    patch_res = engine.record_patch_applied(
        repo="COPUR/khala-game_v01",
        component="org.assertj:assertj-core",
        cve_id="CVE-2026-24400",
        patched_at="2026-12-11T06:00:00Z",
        pr_ref="https://github.com/COPUR/khala-game_v01/pull/14",
    )
    assert patch_res.recorded is True
    assert patch_res.within_sla is True

    kpi = engine.evaluate_patch_sla_kpis(as_of="2026-12-11T12:00:00Z")
    assert kpi.kpi_met is True
    assert kpi.kev_total == 1
    assert kpi.kev_patched_within_sla == 1
    assert kpi.kev_findings_patched_within_sla_pct == 100.0
    assert kpi.breached_finding_ids == ()
    assert engine.verify_audit_chain() == []


def test_negative_fail_closed_on_invalid_cve_scores_timestamps_disabled_policy_sla_breach_and_tampered_audit(tmp_path):
    from orchestrator import config, patch_sla_prioritizer as psp

    policy = psp.PatchSlaPolicy.from_env(config.patch_sla_prioritization_env({}))
    disabled_policy = psp.PatchSlaPolicy.from_env(
        config.patch_sla_prioritization_env({"CHIEF_PATCH_SLA_ENABLED": "false"})
    )

    # Disabled policy fails closed.
    dis_engine = psp.PatchSlaPrioritizer(policy=disabled_policy, audit_log_path=tmp_path / "dis.jsonl")
    dis_res = dis_engine.ingest_findings(
        [
            {
                "cve_id": "CVE-2026-24400",
                "repo": "COPUR/SmartDock",
                "component": "pkg",
                "cvss": 8.0,
                "epss": 0.5,
                "kev": True,
                "detected_at": "2026-12-10T00:00:00Z",
            }
        ]
    )
    assert dis_res.accepted is False
    assert dis_res.violations == ("PATCH_SLA_DISABLED_FAIL_CLOSED",)

    # Malformed KEV catalog & EPSS feeds fail closed.
    with pytest.raises(ValueError):
        psp.parse_cisa_kev_catalog('{"not_vulnerabilities": []}')
    with pytest.raises(ValueError):
        psp.parse_cisa_kev_catalog(json.dumps({"vulnerabilities": [{"cveID": "NOT-A-CVE"}]}))
    with pytest.raises(ValueError):
        psp.parse_epss_scores(json.dumps({"data": [{"cve": "CVE-2026-0001", "epss": "1.4"}]}))

    # Invalid findings fail closed atomically (no partial queue state written!).
    audit_path = tmp_path / "audit.jsonl"
    engine = psp.PatchSlaPrioritizer(policy=policy, audit_log_path=audit_path)
    for bad_finding, expected_code in (
        (
            {
                "cve_id": "BAD-ID",
                "repo": "COPUR/SmartDock",
                "component": "pkg",
                "cvss": 7.5,
                "epss": 0.1,
                "kev": False,
                "detected_at": "2026-12-10T00:00:00Z",
            },
            "PATCH_SLA_INVALID_CVE_ID",
        ),
        (
            {
                "cve_id": "CVE-2026-1000",
                "repo": "",
                "component": "pkg",
                "cvss": 7.5,
                "epss": 0.1,
                "kev": False,
                "detected_at": "2026-12-10T00:00:00Z",
            },
            "PATCH_SLA_COMPONENT_REQUIRED",
        ),
        (
            {
                "cve_id": "CVE-2026-1000",
                "repo": "COPUR/SmartDock",
                "component": "pkg",
                "cvss": 11.2,
                "epss": 0.1,
                "kev": False,
                "detected_at": "2026-12-10T00:00:00Z",
            },
            "PATCH_SLA_INVALID_CVSS",
        ),
        (
            {
                "cve_id": "CVE-2026-1000",
                "repo": "COPUR/SmartDock",
                "component": "pkg",
                "cvss": 7.5,
                "epss": -0.1,
                "kev": False,
                "detected_at": "2026-12-10T00:00:00Z",
            },
            "PATCH_SLA_INVALID_EPSS",
        ),
        (
            {
                "cve_id": "CVE-2026-1000",
                "repo": "COPUR/SmartDock",
                "component": "pkg",
                "cvss": 7.5,
                "epss": 0.1,
                "kev": False,
                "detected_at": "not-a-timestamp",
            },
            "PATCH_SLA_INVALID_TIMESTAMP",
        ),
    ):
        bad_res = engine.ingest_findings([bad_finding])
        assert bad_res.accepted is False
        assert any(expected_code in v for v in bad_res.violations)
        assert engine.rank_patch_queue() == []

    # Ingest a KEV finding and breach its 48h SLA -> KPI fails closed (< 100.0)!
    ok = engine.ingest_findings(
        [
            {
                "cve_id": "CVE-2026-9999",
                "repo": "COPUR/SmartDock",
                "component": "openssl",
                "cvss": 8.8,
                "epss": 0.85,
                "kev": True,
                "detected_at": "2026-12-01T00:00:00Z",
            }
        ]
    )
    assert ok.accepted is True

    # Recording a patch before detected_at or for an unknown finding fails closed.
    bad_patch = engine.record_patch_applied(
        repo="COPUR/SmartDock",
        component="openssl",
        cve_id="CVE-2026-9999",
        patched_at="2026-11-30T23:00:00Z",
        pr_ref="pr-1",
    )
    assert bad_patch.recorded is False
    assert "PATCH_SLA_PATCH_BEFORE_DETECTION" in bad_patch.violations

    unk_patch = engine.record_patch_applied(
        repo="COPUR/SmartDock",
        component="unknown",
        cve_id="CVE-2026-0000",
        patched_at="2026-12-01T01:00:00Z",
        pr_ref="pr-2",
    )
    assert unk_patch.recorded is False
    assert "PATCH_SLA_UNKNOWN_FINDING" in unk_patch.violations

    # Unpatched KEV past 48h deadline -> KPI fails!
    overdue_kpi = engine.evaluate_patch_sla_kpis(as_of="2026-12-04T00:00:00Z")
    assert overdue_kpi.kpi_met is False
    assert overdue_kpi.kev_findings_patched_within_sla_pct == 0.0
    assert "CVE-2026-9999" in overdue_kpi.breached_finding_ids

    # Late patch (after 48h deadline) records within_sla=False and still fails KPI!
    late = engine.record_patch_applied(
        repo="COPUR/SmartDock",
        component="openssl",
        cve_id="CVE-2026-9999",
        patched_at="2026-12-05T00:00:00Z",
        pr_ref="pr-late",
    )
    assert late.recorded is True and late.within_sla is False
    assert engine.evaluate_patch_sla_kpis(as_of="2026-12-05T01:00:00Z").kpi_met is False

    # Tamper with hash-chained audit log -> verify_audit_chain detects tamper!
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    audit_path.write_text(lines[0].replace("openssl", "tampered-pkg") + "\n", encoding="utf-8")
    assert any("HASH_MISMATCH" in err for err in engine.verify_audit_chain())


def test_idempotent_queue_reingestion_cvedetector_bridge_and_markdown_anonymity(tmp_path):
    from orchestrator import config, cvedetector as cd, patch_sla_prioritizer as psp

    policy = psp.PatchSlaPolicy.from_env(config.patch_sla_prioritization_env({}))
    engine = psp.PatchSlaPrioritizer(policy=policy, audit_log_path=tmp_path / "idemp-audit.jsonl")

    raw_cvedetector_page = json.dumps(
        {
            "items": [
                {
                    "id": "CVE-2026-7777",
                    "product": "nginx",
                    "severity": "high",
                    "kev": True,
                    "epss": 0.89,
                    "fixable": True,
                    "images": 2,
                },
                {
                    "id": "CVE-2026-8888",
                    "product": "glibc",
                    "severity": "critical",
                    "kev": False,
                    "epss": 0.03,
                    "fixable": True,
                    "images": 2,
                },
            ]
        }
    )
    cd_items = cd.parse_cves(raw_cvedetector_page)
    bridged = psp.findings_from_cvedetector_items(
        cd_items,
        repo="COPUR/chief-orchestrator",
        detected_at="2026-12-15T00:00:00Z",
    )

    assert engine.ingest_findings(bridged).accepted is True
    q1 = engine.rank_patch_queue()
    # Re-ingesting identical findings does not duplicate records or mutate deadlines!
    assert engine.ingest_findings(bridged).accepted is True
    q2 = engine.rank_patch_queue()
    assert q1 == q2
    assert len(q2) == 2
    assert q2[0].cve_id == "CVE-2026-7777" and q2[0].in_kev is True

    p1 = engine.record_patch_applied(
        repo="COPUR/chief-orchestrator",
        component="nginx",
        cve_id="CVE-2026-7777",
        patched_at="2026-12-15T12:00:00Z",
        pr_ref="pr-101",
    )
    p2 = engine.record_patch_applied(
        repo="COPUR/chief-orchestrator",
        component="nginx",
        cve_id="CVE-2026-7777",
        patched_at="2026-12-15T12:00:00Z",
        pr_ref="pr-101",
    )
    assert p1.recorded is True and p1.already_patched is False
    assert p2.recorded is True and p2.already_patched is True

    # Canonical PLT-131 dossier completeness & strict anonymity.
    assert DOC_PATH.is_file(), f"missing canonical PLT-131 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert psp.validate_patch_sla_markdown(doc_text) == []
    assert psp.validate_patch_sla_markdown("# Missing sections\n") != []
    assert any(
        "anonymity" in err
        for err in psp.validate_patch_sla_markdown(doc_text + "\nContact: person@gmail.com\n")
    )
