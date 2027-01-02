"""TDD unit + Temporal time-skipping tests for PLT-168 / UC-PLT-64 / PLT-FS-15 / PLT-F97."""
from __future__ import annotations

import asyncio
import concurrent.futures
import pathlib

import pytest

from orchestrator import dependency_adoption_gate as DAG, mergegates as MG

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _opf_pr87_diffs() -> list[dict]:
    poms = [
        "pom.xml",
        "services/consent/pom.xml",
        "services/payments/pom.xml",
        "services/accounts/pom.xml",
        "services/gateway/pom.xml",
    ]
    return [
        {
            "path": p,
            "patch": (
                " <parent>\n"
                "   <artifactId>spring-boot-starter-parent</artifactId>\n"
                "-  <version>4.1.3</version>\n"
                "+  <version>4.2.1</version>\n"
                " </parent>\n"
            ),
        }
        for p in poms
    ]


def test_scenario1_2_3_multi_ecosystem_detector_and_opf_pr87_fixture():
    diffs = [
        {"path": "pom.xml", "patch": "-<version>4.1.3</version>\n+<version>4.2.1</version>\n"},
        {"path": "gradle/libs.versions.toml", "patch": '-springBoot = "4.1.3"\n+springBoot = "4.2.1"\n'},
        {"path": "web/package.json", "patch": '-  "react": "18.3.0",\n+  "react": "19.0.0",\n'},
        {"path": "requirements.txt", "patch": "-pytest==8.3.0\n+pytest==9.0.0\n"},
        {"path": "Dockerfile", "patch": "-FROM eclipse-temurin:25.0.0-jre\n+FROM eclipse-temurin:25.0.1-jre\n"},
        {"path": ".github/workflows/ci.yml", "patch": "-uses: actions/checkout@v4\n+uses: actions/checkout@v5\n"},
    ]
    changes = DAG.detect_dependency_changes(diffs)
    ecosystems = {c["ecosystem"] for c in changes}
    assert ecosystems == {"maven", "gradle", "npm", "pip", "docker", "github-actions"}

    # NOT_APPLICABLE when no dependency version changed
    no_dep = DAG.validate_adoption_evidence(DAG.detect_dependency_changes([{"path": "src/app.py", "patch": "+x = 1\n"}]), {})
    assert no_dep["status"] == "NOT_APPLICABLE" and no_dep["ok"] is True

    # OPF PR #87 reference fixture (5 pom.xml files, 4.1.3 -> 4.2.1)
    opf_changes = DAG.detect_dependency_changes(_opf_pr87_diffs())
    assert len(opf_changes) == 5
    assert all(c["old_version"] == "4.1.3" and c["new_version"] == "4.2.1" for c in opf_changes)


def test_scenarios_4_5_6_7_evidence_validator_green_and_red_cases():
    changes = DAG.detect_dependency_changes([{"path": "pom.xml", "patch": "-<version>4.1.3</version>\n+<version>4.2.1</version>\n"}])

    good_evidence = {
        "release_notes_diff": {
            "breaking_changes": [{"item": "changed default X", "used": False, "file_path": "pom.xml"}],
            "deprecations": [{"item": "old API Y", "used": True, "file_path": "src/Main.java"}],
            "removed_apis": [],
            "new_features": [{"item": "HTTP interface client groups", "used": False, "file_path": "src/Client.java"}],
        },
        "adoption_cards": [
            {"card_key": "OPF-90", "UseCaseId": "UC-OPF-10", "FeatureSetId": "OPF-FS-02", "FeatureId": "OPF-F12", "Gherkin": "opf/12_sb42.feature"}
        ],
        "pr_comment_published": True,
        "kaneo_card_published": True,
    }
    assert DAG.validate_adoption_evidence(changes, good_evidence)["status"] == "GREEN"

    # Justified no-adoption record -> GREEN
    no_adopt = {**good_evidence, "adoption_cards": [], "no_adoption_reason": "No new 4.2 features apply to this service."}
    assert DAG.validate_adoption_evidence(changes, no_adopt)["status"] == "GREEN"

    # Missing file_path -> RED
    bad_fp = {**good_evidence, "release_notes_diff": {**good_evidence["release_notes_diff"], "deprecations": [{"item": "Y", "used": True}]}}
    r_fp = DAG.validate_adoption_evidence(changes, bad_fp)
    assert r_fp["status"] == "RED" and r_fp["ok"] is False

    # Unmapped adoption card -> RED
    bad_card = {**good_evidence, "adoption_cards": [{"card_key": "OPF-90"}]}
    r_card = DAG.validate_adoption_evidence(changes, bad_card)
    assert r_card["status"] == "RED" and r_card["ok"] is False


def test_scenarios_8_9_10_11_12_gate_execution_idempotency_workflow_and_portability(tmp_path):
    assert set(DAG.GOVERNED_REPOS.keys()) == {"den", "con", "opf", "msf", "lend", "cbdc", "plt", "chief-orchestrator"}

    store = DAG.DependencyGateStore(tmp_path / "dep-gate.json")
    pr_cmts, kaneo_cmts, routed = [], [], []
    res = DAG.evaluate_dependency_adoption_gate(
        repo="COPUR/OPF_Agentive_Platform_V4",
        pr_number=87,
        head_sha="opf87sha",
        card_key="OPF-59",
        diffs=_opf_pr87_diffs(),
        evidence={},  # missing evidence -> RED!
        store=store,
        pr_commenter=lambda r, p, m: pr_cmts.append((r, p, m)),
        kaneo_commenter=lambda c, m: kaneo_cmts.append((c, m)),
        chief_router=lambda q, o: routed.append((q, o)),
    )
    assert res["status"] == "RED"
    assert routed and routed[0][0] == "chief-opf"
    assert len(pr_cmts) == 1 and len(kaneo_cmts) == 1

    # Idempotent replay
    res2 = DAG.evaluate_dependency_adoption_gate(
        repo="COPUR/OPF_Agentive_Platform_V4",
        pr_number=87,
        head_sha="opf87sha",
        card_key="OPF-59",
        diffs=_opf_pr87_diffs(),
        evidence={},
        store=store,
        pr_commenter=lambda r, p, m: pr_cmts.append((r, p, m)),
        kaneo_commenter=lambda c, m: kaneo_cmts.append((c, m)),
        chief_router=lambda q, o: routed.append((q, o)),
    )
    assert res2["action"] == "idempotent_replay"
    assert len(pr_cmts) == 1

    # mergegates integration
    g = MG.merge_gates({"ok": True}, {"ok": True}, {"ok": True, "violations": [], "metrics": {"coverage_lines": 90.0}}, {"ok": True}, {"ok": True}, dependency_adoption_ok=False)
    assert "dependency_adoption_gate" in MG.blocking(g)

    # Temporal time-skipping workflow
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    async def go():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[DAG.DependencyAdoptionGateWorkflow],
                activities=[DAG.run_dependency_adoption_gate_activity],
                activity_executor=ex,
            ):
                out = await env.client.execute_workflow(
                    DAG.DependencyAdoptionGateWorkflow.run,
                    {"repo": "COPUR/chief-orchestrator", "pr_number": 1, "head_sha": "a1", "card_key": "PLT-168", "diffs": [], "evidence": {}},
                    id="dep-gate-test-1",
                    task_queue="chief-plt",
                )
                assert out["status"] == "NOT_APPLICABLE"
            ex.shutdown(wait=False)

    asyncio.run(go())

    # Portability
    text = (ROOT / "src" / "orchestrator" / "dependency_adoption_gate.py").read_text(encoding="utf-8")
    for forbidden in ("limactl", "/Users/", "keychain"):
        assert forbidden not in text
