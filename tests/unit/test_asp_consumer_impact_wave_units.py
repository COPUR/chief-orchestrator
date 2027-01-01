"""Red-first TDD unit & acceptance tests for PLT-78:
[EL-2.9] Api-Souq-Plus consumer-impact check (329 integrations) + fleet rollout plan by wave.

Trace: PLT-78 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-78 / UC-PLT-45 / PLT-FS-10 / PLT-F60
Gherkin: features/backlog/plt_78.feature
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_78.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-78-asp-consumer-impact-wave-rollout.md"


def _build_329_edge_catalog_and_lineage():
    num_services = 24
    interfaces: dict[tuple[str, str], dict] = {}
    edges: list[dict] = []
    for i in range(num_services):
        svc = f"svc-{i:02d}"
        cid = f"{svc}-api"
        interfaces[(svc, cid)] = {
            "serviceId": svc,
            "contractId": cid,
            "lifecycle": "active",
            "ownerSquad": f"squad-{i % 6}",
            "repository": f"COPUR/EV_PNC_{svc.replace('-', '_')}",
        }
    for s in range(num_services):
        for t in range(num_services):
            if s == t:
                continue
            if len(edges) >= 329:
                break
            src = f"svc-{s:02d}"
            dst = f"svc-{t:02d}"
            edges.append(
                {
                    "consumerServiceId": src,
                    "consumerRepository": f"COPUR/EV_PNC_{src.replace('-', '_')}",
                    "consumerOwnerSquad": f"squad-{s % 6}",
                    "targetServiceId": dst,
                    "targetContractId": f"{dst}-api",
                    "transport": "https" if (s + t) % 2 == 0 else "kafka",
                    "versionRange": "^1.0.0",
                }
            )
        if len(edges) >= 329:
            break
    assert len(edges) == 329
    return interfaces, edges


def test_plt_78_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_78.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-78",
        "@EL-2.9",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-78",
        "@UC-PLT-45",
        "@PLT-FS-10",
        "@PLT-F60",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_asp_consumer_impact_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.asp_consumer_impact_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-78"
    assert defaults["registry_repo"] == "COPUR/Api-Souq-Plus"
    assert defaults["owner_push_approved"] is False
    assert defaults["baseline_api_count"] == 771
    assert defaults["baseline_integration_count"] == 329
    assert defaults["baseline_mcp_count"] == 23
    assert defaults["max_products_per_wave"] == 4
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/asp-contract-ci-gate/api-souq-plus-registry/mvp-1/consumer-impact-rollout/v01/check-consumer-impact"
    )

    over = config.asp_consumer_impact_env(
        {
            "CHIEF_ASP_IMPACT_ENABLED": "false",
            "CHIEF_ASP_REPO_PUSH_APPROVED": "true",
            "CHIEF_ASP_MAX_PRODUCTS_PER_WAVE": "3",
        }
    )
    assert over["enabled"] is False
    assert over["owner_push_approved"] is True
    assert over["max_products_per_wave"] == 3

    for bad_env in (
        {"CHIEF_ASP_IMPACT_ENABLED": "maybe"},
        {"CHIEF_ASP_REPO_PUSH_APPROVED": "maybe"},
        {"CHIEF_ASP_MAX_PRODUCTS_PER_WAVE": "0"},
        {"CHIEF_ASP_MAX_PRODUCTS_PER_WAVE": "12"},
        {"CHIEF_ASP_MAX_PRODUCTS_PER_WAVE": "abc"},
        {"CHIEF_ASP_IMPACT_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.asp_consumer_impact_env(bad_env)


def test_consumer_impact_329_edges_twelve_product_wave_plan_and_100pct_parity_idempotency():
    from orchestrator import config, asp_consumer_impact as ci

    policy = ci.AspConsumerImpactPolicy.from_env(config.asp_consumer_impact_env({}))
    interfaces, edges = _build_329_edge_catalog_and_lineage()

    # AC(1): Breaking change on svc-01/svc-01-api resolves all 329 consumes[] targets as active/non-deprecated
    # and reports every impacted consumer in a deterministic PR markdown comment!
    res1 = ci.analyze_consumer_impact(
        interfaces=interfaces,
        edges=edges,
        changed_service_id="svc-01",
        changed_contract_id="svc-01-api",
        is_breaking_change=True,
        policy=policy,
    )
    res2 = ci.analyze_consumer_impact(
        interfaces=interfaces,
        edges=list(reversed(edges)),
        changed_service_id="svc-01",
        changed_contract_id="svc-01-api",
        is_breaking_change=True,
        policy=policy,
    )
    assert res1.ok is True, f"unexpected violations: {res1.violations}"
    assert res1.total_edges_checked == 329
    assert len(res1.impacted_consumers) >= 13
    assert "Breaking Change Consumer Impact" in res1.pr_comment_markdown
    assert "svc-01" in res1.pr_comment_markdown
    assert res1.pr_comment_markdown == res2.pr_comment_markdown
    assert res1.impacted_consumers == res2.impacted_consumers

    # AC(2): 12-product wave rollout plan with owners and exit criteria (multi-wave, never bulk push).
    waves = ci.build_twelve_product_wave_plan(policy)
    assert len(waves) == 4
    wave_errors = ci.validate_wave_rollout_plan(waves, policy)
    assert wave_errors == []

    # AC(3): 100% parity report (771 APIs / 329 integrations / 23 MCP servers) authorizes retirement readiness!
    old_apis = {f"api-{i:04d}" for i in range(771)}
    old_edges = {f"edge-{i:04d}" for i in range(329)}
    old_mcps = {f"mcp-{i:03d}" for i in range(23)}
    old_snap = ci.RegistrySnapshotCounts(apis=old_apis, integrations=old_edges, mcp_servers=old_mcps)
    new_snap = ci.RegistrySnapshotCounts(apis=set(old_apis), integrations=set(old_edges), mcp_servers=set(old_mcps))
    parity = ci.evaluate_migration_parity(old_snap, new_snap, policy)
    assert parity.retirement_ready is True
    assert parity.api_parity_pct == 100.0
    assert parity.integration_parity_pct == 100.0
    assert parity.mcp_parity_pct == 100.0
    assert "100.00%" in parity.markdown_report


def test_negative_deprecated_or_missing_consumes_bulk_wave_sub100_parity_go_blueprint_and_markdown(tmp_path):
    from orchestrator import config, asp_consumer_impact as ci

    policy = ci.AspConsumerImpactPolicy.from_env(config.asp_consumer_impact_env({}))
    disabled_policy = ci.AspConsumerImpactPolicy.from_env(
        config.asp_consumer_impact_env({"CHIEF_ASP_IMPACT_ENABLED": "false"})
    )
    interfaces, edges = _build_329_edge_catalog_and_lineage()

    # Disabled policy fails closed.
    assert ci.analyze_consumer_impact(
        interfaces=interfaces,
        edges=edges,
        changed_service_id="svc-01",
        changed_contract_id="svc-01-api",
        is_breaking_change=True,
        policy=disabled_policy,
    ).violations == ("ASP_IMPACT_DISABLED_FAIL_CLOSED",)

    # Live push before owner approval fails closed.
    r_live = ci.analyze_consumer_impact(
        interfaces=interfaces,
        edges=edges,
        changed_service_id="svc-01",
        changed_contract_id="svc-01-api",
        is_breaking_change=False,
        policy=policy,
        trigger_live_push=True,
    )
    assert not r_live.ok and "ASP_OWNER_PUSH_APPROVAL_PENDING" in r_live.violations

    # Deprecated target and missing target in consumes[] fail closed!
    bad_ifaces = dict(interfaces)
    bad_ifaces[("svc-02", "svc-02-api")] = {**bad_ifaces[("svc-02", "svc-02-api")], "lifecycle": "deprecated"}
    bad_edges = list(edges) + [
        {
            "consumerServiceId": "svc-00",
            "consumerRepository": "COPUR/EV_PNC_svc_00",
            "consumerOwnerSquad": "squad-0",
            "targetServiceId": "ghost-svc",
            "targetContractId": "ghost-api",
            "transport": "https",
            "versionRange": "^1.0.0",
        }
    ]
    r_bad = ci.analyze_consumer_impact(
        interfaces=bad_ifaces,
        edges=bad_edges,
        changed_service_id="svc-01",
        changed_contract_id="svc-01-api",
        is_breaking_change=True,
        policy=policy,
    )
    assert not r_bad.ok
    assert any("ASP_CONSUMES_TARGET_DEPRECATED_OR_RETIRED" in v for v in r_bad.violations)
    assert any("ASP_CONSUMES_TARGET_MISSING" in v for v in r_bad.violations)

    # Single-wave bulk push / missing product / missing owner / missing exit criteria fail closed!
    bulk_wave = (
        ci.RolloutWave(
            wave_number=1,
            name="Bulk All",
            products=tuple(
                ci.ProductWaveTarget(product=p, owner_role="", exit_criteria=())
                for p in ci.GOVERNED_PRODUCTS[:10]
            ),
        ),
    )
    w_errs = ci.validate_wave_rollout_plan(bulk_wave, policy)
    assert any("ASP_WAVE_BULK_PUSH_FORBIDDEN" in e for e in w_errs)
    assert any("ASP_WAVE_MISSING_PRODUCTS" in e for e in w_errs)
    assert any("ASP_WAVE_MISSING_OWNER" in e for e in w_errs)
    assert any("ASP_WAVE_MISSING_EXIT_CRITERIA" in e for e in w_errs)

    # Sub-100% migration parity blocks legacy retirement!
    old_snap = ci.RegistrySnapshotCounts(
        apis={"a1", "a2"},
        integrations={"e1", "e2"},
        mcp_servers={"m1", "m2"},
    )
    partial_new = ci.RegistrySnapshotCounts(apis={"a1"}, integrations={"e1"}, mcp_servers={"m1"})
    p_bad = ci.evaluate_migration_parity(old_snap, partial_new, policy)
    assert p_bad.retirement_ready is False
    assert p_bad.api_parity_pct == 50.0
    assert any("ASP_PARITY_BELOW_100_PCT" in v for v in p_bad.violations)

    # Canonical PLT-78 dossier completeness & strict anonymity.
    assert DOC_PATH.is_file(), f"missing canonical PLT-78 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert ci.validate_asp_consumer_impact_markdown(doc_text) == []
    assert ci.validate_asp_consumer_impact_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in ci.validate_asp_consumer_impact_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )

    # Pure-Go 1.27 one-time migration tool blueprint compiles and passes `go test`!
    go_files = ci.render_go_migration_tool_source()
    assert "go.mod" in go_files and "migrator.go" in go_files and "migrator_test.go" in go_files
    go_dir = tmp_path / "go-migrator-verify"
    go_dir.mkdir(parents=True, exist_ok=True)
    for rel_name, content in go_files.items():
        target = go_dir / rel_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    go_bin = shutil.which("go") or str(pathlib.Path.home() / ".local" / "bin" / "go")
    proc = subprocess.run(
        [go_bin, "test", "-v", "./..."],
        cwd=str(go_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"Go migration tool failed go test:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
