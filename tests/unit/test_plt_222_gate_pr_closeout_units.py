"""Red-first TDD unit, local Git worktree, & Temporal journey tests for PLT-222:
Close out the gate features still in open PRs.

Trace: PLT-222 / UC-PLT-106 / PLT-FS-57 / PLT-F151 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-222
Gherkin: features/backlog/plt_222.feature & tests/acceptance/features/plt/157_close_out_open_gate_prs.feature

Per Requirement 5 of PLT-222:
- Invent NO readiness sequencer, helper module, or new feature in `src/orchestrator/`;
- Verify landed governance gate modules (`PR #56`, `PR #83`, `PR #53`, `PLT-275`) run deterministically
  well under the 20-minute CI cap with zero skipped, deleted, or weakened tests;
- Verify conflict mismatch or red CI check stops Gate B handoff with a secret-masked update, zero chief
  merges, and zero weakened rules or tests (`PrConflictResolutionWorkflow`);
- Verify the canonical close-out dossier records the live conflict-confirmed disposition of all 9 PRs
  (`83`, `69`, `56`, `54`, `76`, `65`, `53`, `84`, `58`) under strict anonymity.
"""

from __future__ import annotations

import asyncio
import pathlib
import re
import subprocess
import time
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_222.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "157_close_out_open_gate_prs.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-222-open-gate-prs-closeout.md"

LISTED_GATE_PRS = ("83", "69", "56", "54", "76", "65", "53", "84", "58")
FORBIDDEN_HELPER_MODULES = (
    "gate_pr_sequencer.py",
    "readiness_sequencer.py",
    "close_out_open_gate_prs.py",
    "open_gate_pr_closeout.py",
    "gate_pr_closeout.py",
)


def _git(cwd: pathlib.Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _create_conflicting_gate_branch_fixture(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str, str]:
    """Create a local bare remote modelling an open gate PR conflicting against evolved `main`."""
    remote = tmp_path / "gate-remote.git"
    remote.mkdir(parents=True, exist_ok=True)
    _git(remote, "init", "--bare", "-b", "main")

    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(remote), str(seed))
    _git(seed, "config", "user.name", "PLT Verifier")
    _git(seed, "config", "user.email", "verifier@example.invalid")

    (seed / "src").mkdir(parents=True, exist_ok=True)
    (seed / "src" / "gate_module.py").write_text("GATE_MODE = 'baseline'\n", encoding="utf-8")
    (seed / "tests").mkdir(parents=True, exist_ok=True)
    (seed / "tests" / "test_gate_module.py").write_text(
        "def test_gate_rule_intact():\n"
        "    assert 2 + 2 == 4\n"
        "    assert 'BLOCKER' != 'IGNORED'\n",
        encoding="utf-8",
    )
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "chore: initial baseline")
    _git(seed, "push", "origin", "main")

    # Open gate branch modifies gate_module.py
    _git(seed, "checkout", "-b", "feat/plt-169-gate-a-automation")
    (seed / "src" / "gate_module.py").write_text("GATE_MODE = 'legacy-open-branch'\n", encoding="utf-8")
    _git(seed, "add", "src/gate_module.py")
    _git(seed, "commit", "-m", "feat: legacy gate branch change")
    _git(seed, "push", "origin", "feat/plt-169-gate-a-automation")
    pr_head = _git(seed, "rev-parse", "HEAD")

    # Predecessor lands on main and evolves gate_module.py incompatibly
    _git(seed, "checkout", "main")
    (seed / "src" / "gate_module.py").write_text("GATE_MODE = 'evolved-main-gate'\n", encoding="utf-8")
    _git(seed, "add", "src/gate_module.py")
    _git(seed, "commit", "-m", "feat: evolved gate on main")
    _git(seed, "push", "origin", "main")
    base_sha = _git(seed, "rev-parse", "HEAD")

    return remote, pr_head, base_sha


def test_plt_222_gherkin_features_parse_without_boilerplate_and_invent_no_sequencer():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@PLT-222", "@UC-PLT-106", "@PLT-FS-57", "@PLT-F151", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "PR 83 test job finishes under 20 minutes with all tests intact" in scenarios
        assert "PR 69 security finding is fixed without weakening scanner rules" in scenarios
        assert "Listed PR branches update in confirmed order and hand off to Gate B" in scenarios
        assert "Conflict mismatch or red CI blocks Gate B handoff" in scenarios
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw

    # Requirement 5: Invent NO readiness sequencer, helper module, or new feature in src/orchestrator/
    orch_dir = ROOT / "src" / "orchestrator"
    for forbidden in FORBIDDEN_HELPER_MODULES:
        assert not (orch_dir / forbidden).exists(), f"Requirement 5 violation: {forbidden} must not be invented"


def test_plt_222_landed_gate_modules_from_prs_56_83_53_execute_under_budget_with_rules_intact(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, dependency_adoption_gate as dag, golden_principles as gp

    start = time.monotonic()

    # PR #56 (PLT-171) + PR #83 (PLT-195): Golden Principles traceability & BLOCKER enforcement under 20m cap
    gp_feature = ROOT / "tests" / "acceptance" / "features" / "plt" / "131_golden_principles_gap_addition.feature"
    assert gp_feature.is_file()
    policy_dir = ROOT / "policy" / "golden-principles"
    trace_errors = gp.validate_traceability(policy_dir)
    assert trace_errors == [], f"Golden Principles traceability drift: {trace_errors}"

    skills = gp.resolve_skill_set("gate_b_reviewer", ["src/main/java/App.java"], policy_dir=policy_dir)
    assert "golden-core" in skills
    assert any("10-db-jpa" in s for s in skills)
    assert any("40-security-oidc-k8s" in s for s in skills)

    # PR #53 (PLT-168): Dependency Adoption Gate blocks unmapped dependency changes & passes valid evidence
    diffs = [
        {
            "path": "requirements.txt",
            "patch": "-temporalio==1.7.0\n+temporalio==1.8.0\n",
        }
    ]
    changes = dag.detect_dependency_changes(diffs)
    assert len(changes) == 1
    red_verdict = dag.validate_adoption_evidence(changes, {})
    assert red_verdict["ok"] is False
    assert red_verdict["status"] == "RED"

    # Gate B configuration contract via single loader (config-only switch via GATE_B_MERGE_PAUSED)
    gb_cfg = config.gate_b_prod_env({"GATE_B_MERGE_PAUSED": "true"})
    assert gb_cfg["paused"] is True
    gb_live = config.gate_b_prod_env({"GATE_B_MERGE_PAUSED": "false"})
    assert gb_live["paused"] is False

    elapsed_s = time.monotonic() - start
    assert elapsed_s < 15.0, f"Journey/verification budget exceeded 15s (20m CI cap): {elapsed_s:.2f}s"


def test_plt_222_conflict_mismatch_or_red_ci_stops_gate_b_handoff_with_masked_update_and_zero_merges(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import config, gate_b_prod as gbp, pr_conflict_resolution as pcr

    # Gate B merge-blocking contract refuses conflicted ("not_mergeable") and red CI ("ci_failed") PRs
    assert {"ci_failed", "ci_pending", "not_mergeable"} <= gbp.MERGE_BLOCKING_REASONS

    remote, pr_head, base_sha = _create_conflicting_gate_branch_fixture(tmp_path)
    policy = pcr.PrConflictPolicy.from_env(config.pr_conflict_resolution_env({}))
    state = pcr.PrConflictStateStore(tmp_path / "conflict-state.json")
    pr_comments = pcr.InMemoryCommentSink()
    kaneo_comments = pcr.InMemoryCommentSink()

    synthetic_pat = "ghp_" + "BlockedBranchToken123456"

    # Case A: Real conflicts remain unresolved (e.g. PR #54 / #76 / #58 against evolved main) -> stops cleanly
    def unresolved_conflict_agent(_wt: pathlib.Path, _env: dict[str, str]) -> None:
        return None

    engine_conflict = pcr.PrConflictResolutionEngine(
        policy=policy,
        state_store=state,
        pr_comments=pr_comments,
        kaneo_comments=kaneo_comments,
        worktree_root=tmp_path / "wt-conflict",
        audit_log_path=tmp_path / "audit-conflict.jsonl",
        default_agent_resolver=unresolved_conflict_agent,
        default_build_check=lambda _wt: (True, "build ok"),
        default_test_check=lambda _wt: (False, f"ci check failed token={synthetic_pat} host=10.24.8.19:5432"),
    )

    req54 = pcr.ConflictingPrRequest(
        pr_number=54,
        card_key="PLT-222",
        repository="COPUR/chief-orchestrator",
        remote_url=str(remote),
        pr_branch="feat/plt-169-gate-a-automation",
        base_branch="main",
        expected_pr_head=pr_head,
        target_base_sha=base_sha,
        has_conflict=True,
    )

    async def _run_temporal_conflict_stop() -> dict[str, object]:
        activities = pcr.PrConflictResolutionActivities(engine_conflict)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[pcr.PrConflictResolutionWorkflow],
                activities=[activities.resolve_conflicting_pr],
            ):
                return await asyncio.wait_for(
                    env.client.execute_workflow(
                        pcr.PrConflictResolutionWorkflow.run,
                        req54.to_dict(),
                        id="/plt/gate-rollout/close-out-open-gate-prs/mvp-1/prepare-gate-prs-for-merge/v01/verify-and-sequence-gate-pr",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )

    res_conflict = asyncio.run(_run_temporal_conflict_stop())
    assert res_conflict["ok"] is False
    assert res_conflict["action"] == "aborted_conflict_markers"
    assert res_conflict["new_head_sha"] is None
    # Remote PR branch and main are completely untouched (zero chief merges, zero forced overwrites)
    assert _git(remote, "rev-parse", "refs/heads/feat/plt-169-gate-a-automation") == pr_head
    assert _git(remote, "rev-parse", "refs/heads/main") == base_sha
    assert len(pr_comments.items["54"]) == 1
    assert len(kaneo_comments.items["PLT-222"]) == 1
    body_54 = pr_comments.items["54"][0]["body"]
    assert synthetic_pat not in body_54
    assert "10.24.8.19" not in body_54

    # Case B: Attempted test weakening during branch update is rejected by AST test-integrity guard
    def weakening_agent(wt: pathlib.Path, _env: dict[str, str]) -> None:
        (wt / "src" / "gate_module.py").write_text("GATE_MODE = 'reconciled'\n", encoding="utf-8")
        (wt / "tests" / "test_gate_module.py").write_text(
            "def test_gate_rule_intact():\n    assert 2 + 2 == 4\n",
            encoding="utf-8",
        )

    engine_weaken = pcr.PrConflictResolutionEngine(
        policy=policy,
        state_store=pcr.PrConflictStateStore(tmp_path / "weaken-state.json"),
        pr_comments=pr_comments,
        kaneo_comments=kaneo_comments,
        worktree_root=tmp_path / "wt-weaken",
        audit_log_path=tmp_path / "audit-weaken.jsonl",
    )
    req58 = pcr.ConflictingPrRequest(
        pr_number=58,
        card_key="PLT-222",
        repository="COPUR/chief-orchestrator",
        remote_url=str(remote),
        pr_branch="feat/plt-169-gate-a-automation",
        base_branch="main",
        expected_pr_head=pr_head,
        target_base_sha=base_sha,
        has_conflict=True,
    )
    res_weaken = engine_weaken.resolve_pull_request(
        req58,
        agent_resolver=weakening_agent,
        build_check=lambda _wt: (True, "build ok"),
        test_check=lambda _wt: (True, f"ran with token={synthetic_pat}"),
    )
    assert res_weaken.ok is False
    assert res_weaken.action == "aborted_test_integrity"
    assert _git(remote, "rev-parse", "refs/heads/feat/plt-169-gate-a-automation") == pr_head
    assert synthetic_pat not in pr_comments.items["58"][0]["body"]


def test_plt_222_canonical_closeout_dossier_records_all_9_prs_and_passes_strict_anonymity():
    from orchestrator import pr_conflict_resolution as pcr

    assert DOC_PATH.is_file(), f"missing canonical PLT-222 close-out dossier: {DOC_PATH}"
    text = DOC_PATH.read_text(encoding="utf-8")

    required_markers = (
        "PLT-222",
        "UC-PLT-106",
        "PLT-FS-57",
        "PLT-F151",
        "/plt/gate-rollout/close-out-open-gate-prs/mvp-1/prepare-gate-prs-for-merge/v01/verify-and-sequence-gate-pr",
        "PLT-735",
        "PLT-752",
        "PLT-275",
        "zero chief merges",
    )
    for marker in required_markers:
        assert marker in text, f"missing required PLT-222 dossier marker: {marker}"

    for pr_num in LISTED_GATE_PRS:
        assert re.search(rf"(?:#|\bPR\s+){pr_num}\b", text), f"listed gate PR #{pr_num} missing from dossier"

    # Strict anonymity & secret-free checks
    assert not pcr.EMAIL_LEAK_RE.search(text), "personal email detected in PLT-222 dossier"
    assert "/Users/" not in text and "/home/" not in text, "host path detected in PLT-222 dossier"
    for pat in pcr.REDACT_PATTERNS[:4]:
        assert not pat.search(text), "token or DSN pattern detected in PLT-222 dossier"
