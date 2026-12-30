"""End-to-end Temporal journey tests for PLT-735 independent verifier using the REAL default runner on a real fixture git repo.

Trace: PLT-735 / UC-PLT-735 / PLT-FS-735 / PLT-F735.
Uses Temporal time-skipping WorkflowEnvironment (zero live server), real git checkout in fresh ephemeral workspace,
real pytest+coverage execution, real HMAC-SHA256 signing, and production Gate B consumption.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import pathlib
import subprocess
import sys

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from orchestrator import config as C  # noqa: E402
from orchestrator import debt_escalation as DE  # noqa: E402
from orchestrator import gate_b as GB  # noqa: E402
from orchestrator import gate_b_prod as GBP  # noqa: E402


def _git(repo: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_fixture_repo(repo_dir: pathlib.Path) -> tuple[str, dict[str, str]]:
    """Create a real local Python git repository with base main and three realistic PR branches."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "linux-agent-host-pilot[bot]")
    _git(repo_dir, "config", "user.email", "373034877+linux-agent-host-pilot[bot]@users.noreply.github.com")

    (repo_dir / "src").mkdir()
    (repo_dir / "tests").mkdir()
    (repo_dir / "features").mkdir()
    (repo_dir / "pyproject.toml").write_text('[project]\nname = "fixture-pkg"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo_dir / "src" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_calc.py").write_text(
        "import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))\n"
        "import calc\n\ndef test_add():\n    assert calc.add(2, 3) == 5\n\ndef test_sub():\n    assert calc.sub(5, 2) == 3\n",
        encoding="utf-8",
    )
    (repo_dir / "features" / "calc.feature").write_text("Feature: Calc\n  Scenario: Add\n    Given 2 and 3\n", encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "chore: base fixture repo")
    base_sha = _git(repo_dir, "rev-parse", "HEAD")

    shas: dict[str, str] = {}

    # Branch 1: green PR (adds mul + full test coverage + feature)
    _git(repo_dir, "checkout", "-b", "feat/green-mul", base_sha)
    (repo_dir / "src" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
        "def sub(a: int, b: int) -> int:\n    return a - b\n\n"
        "def mul(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_calc.py").write_text(
        "import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))\n"
        "import calc\n\ndef test_add():\n    assert calc.add(2, 3) == 5\n\n"
        "def test_sub():\n    assert calc.sub(5, 2) == 3\n\n"
        "def test_mul():\n    assert calc.mul(3, 4) == 12\n",
        encoding="utf-8",
    )
    (repo_dir / "features" / "mul.feature").write_text("Feature: Mul\n  Scenario: Multiply\n    Given 3 and 4\n", encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "feat: add mul with tests")
    shas["green"] = _git(repo_dir, "rev-parse", "HEAD")

    # Branch 2: failing test PR
    _git(repo_dir, "checkout", "-b", "feat/failing-test", base_sha)
    (repo_dir / "src" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "feat: broken add")
    shas["failing"] = _git(repo_dir, "rev-parse", "HEAD")

    # Branch 3: integrity violation PR (deletes test_sub)
    _git(repo_dir, "checkout", "-b", "feat/deleted-test", base_sha)
    (repo_dir / "tests" / "test_calc.py").write_text(
        "import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))\n"
        "import calc\n\ndef test_add():\n    assert calc.add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "chore: remove test_sub")
    shas["deleted_test"] = _git(repo_dir, "rev-parse", "HEAD")

    _git(repo_dir, "checkout", "main")
    return base_sha, shas


def test_plt_735_temporal_journey_real_default_runner_posts_signed_verdicts_and_gate_b_merges(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenarios 1, 2, 3, 6, 7 end-to-end through Temporal IndependentVerifierSweepWorkflow + ChildWorkflow + REAL default runner + Gate B."""
    from orchestrator import independent_verifier as IV

    fixture_repo = tmp_path / "fixture-origin"
    base_sha, shas = _init_fixture_repo(fixture_repo)

    hmac_key_file = tmp_path / "verifier.key"
    hmac_key_file.write_text("journey-hmac-secret-key-for-plt-735\n", encoding="utf-8")
    hmac_key_file.chmod(0o600)
    v_ledger_path = tmp_path / "verifier-runs.jsonl"
    gb_ledger_path = tmp_path / "gate-b.jsonl"
    gb_store_path = tmp_path / "gate-b-decisions.json"
    debt_path = tmp_path / "debt.jsonl"

    monkeypatch.setenv("GATE_B_VERIFIER_HMAC_KEY_FILE", str(hmac_key_file))
    monkeypatch.setenv("INDEPENDENT_VERIFIER_LEDGER_PATH", str(v_ledger_path))
    monkeypatch.setenv("INDEPENDENT_VERIFIER_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("GATE_B_LEDGER_PATH", str(gb_ledger_path))
    monkeypatch.setenv("GATE_B_DECISION_STORE_PATH", str(gb_store_path))

    # Simulated GitHub PR store (conversation comments only)
    prs_by_repo: dict[str, list[dict]] = {
        "COPUR/fixture-green": [
            {
                "number": 101,
                "headRefOid": shas["green"],
                "baseRefOid": base_sha,
                "baseRefName": "main",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "author": {"login": "linux-agent-host-pilot[bot]"},
                "files": [{"path": "src/calc.py"}, {"path": "tests/test_calc.py"}, {"path": "features/mul.feature"}],
                "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                "comments": [],
                "clone_url": str(fixture_repo),
                "language": "python",
                "owning_chief": "PLT",
            },
            {
                "number": 102,
                "headRefOid": shas["failing"],
                "baseRefOid": base_sha,
                "baseRefName": "main",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "author": {"login": "linux-agent-host-pilot[bot]"},
                "files": [{"path": "src/calc.py"}, {"path": "features/calc.feature"}],
                "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                "comments": [],
                "clone_url": str(fixture_repo),
                "language": "python",
                "owning_chief": "DEN",
            },
            {
                "number": 103,
                "headRefOid": shas["deleted_test"],
                "baseRefOid": base_sha,
                "baseRefName": "main",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "author": {"login": "linux-agent-host-pilot[bot]"},
                "files": [{"path": "tests/test_calc.py"}, {"path": "features/calc.feature"}],
                "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                "comments": [],
                "clone_url": str(fixture_repo),
                "language": "python",
                "owning_chief": "OPF",
            },
        ],
        "COPUR/fixture-broken-runner": [
            {
                "number": 104,
                "headRefOid": "f" * 40,
                "baseRefOid": base_sha,
                "baseRefName": "main",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "author": {"login": "linux-agent-host-pilot[bot]"},
                "files": [{"path": "features/x.feature"}],
                "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                "comments": [],
                "clone_url": str(tmp_path / "does-not-exist-repo"),
                "language": "python",
                "owning_chief": "MSF",
            }
        ],
    }

    posted_comments: list[tuple[str, int, str]] = []
    debt_store = DE.DebtLedgerStore(debt_path)

    def pr_lister(repo: str) -> list[dict]:
        return [dict(p, comments=list(p["comments"])) for p in prs_by_repo.get(repo, [])]

    def pr_commenter(repo: str, pr_num: int, body: str) -> None:
        posted_comments.append((repo, pr_num, body))
        for p in prs_by_repo.get(repo, []):
            if p["number"] == pr_num:
                p["comments"].append({"author": {"login": "linux-agent-host-pilot[bot]"}, "body": body})

    IV.set_verifier_runtime_hooks(
        pr_lister=pr_lister,
        pr_commenter=pr_commenter,
        debt_store=debt_store,
        scan_repos=["COPUR/fixture-green", "COPUR/fixture-broken-runner"],
        python_bin=sys.executable,
    )
    try:
        async def _run_temporal_sweeps() -> tuple[dict, dict]:
            async with await WorkflowEnvironment.start_time_skipping() as env:
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                    async with Worker(
                        env.client,
                        task_queue="chief-plt",
                        workflows=[IV.IndependentVerifierSweepWorkflow, IV.IndependentVerifierChildWorkflow],
                        activities=[
                            IV.verifier_list_candidates_activity,
                            IV.verifier_execute_pr_head_activity,
                            IV.verifier_post_verdict_comment_activity,
                        ],
                        activity_executor=ex,
                    ):
                        first = await env.client.execute_workflow(
                            IV.IndependentVerifierSweepWorkflow.run,
                            {"paused": False},
                            id="/plt/independent-verifier/orchestrator/v01/sweep-1",
                            task_queue="chief-plt",
                        )
                        # Scenario 6: second sweep on same heads must post ZERO duplicate comments
                        second = await env.client.execute_workflow(
                            IV.IndependentVerifierSweepWorkflow.run,
                            {"paused": False},
                            id="/plt/independent-verifier/orchestrator/v01/sweep-2",
                            task_queue="chief-plt",
                        )
                        return first, second

        sweep1, sweep2 = asyncio.run(_run_temporal_sweeps())
    finally:
        IV.clear_verifier_runtime_hooks()

    # Scenario 7: broken repo recorded debt and did NOT stall green/other families
    assert sweep1["mode"] == "active"
    assert len(sweep1["results"]) == 4
    by_pr = {r["pr_number"]: r for r in sweep1["results"]}

    # Scenario 1: PR #101 green head -> real pytest+cov executed -> PASS verdict posted
    assert by_pr[101]["verdict"] == "PASS"
    assert by_pr[101]["checked_out_sha"] == shas["green"]
    assert by_pr[101]["bundle_cov"] >= 85.0
    assert by_pr[101]["min_module_cov"] >= 85.0
    assert by_pr[101]["integrity_ok"] is True
    assert by_pr[101]["comment_posted"] is True

    # Scenario 2: PR #102 failing test -> FAIL verdict posted & debt recorded for DEN
    assert by_pr[102]["verdict"] == "FAIL"
    assert by_pr[102]["comment_posted"] is True
    assert debt_store.open_debt_for(family="DEN")

    # Scenario 3: PR #103 deleted test method -> integrity_ok False -> FAIL verdict posted
    assert by_pr[103]["integrity_ok"] is False
    assert by_pr[103]["verdict"] == "FAIL"
    assert debt_store.open_debt_for(family="OPF")

    # Scenario 7: PR #104 broken checkout -> FAIL + debt recorded for MSF, pipeline continued
    assert by_pr[104]["verdict"] == "FAIL"
    assert debt_store.open_debt_for(family="MSF")

    # Scenario 6: second sweep skipped all 4 already-verified heads -> zero duplicate comments
    assert sweep2["candidates_count"] == 0
    assert len(posted_comments) == 4

    # Ephemeral workspaces were cleaned up (no leftover workspace dirs)
    ws_root = tmp_path / "workspaces"
    if ws_root.exists():
        assert list(ws_root.iterdir()) == []

    # Ledger recorded all 4 verifications with signed HMAC status
    ledger_rows = IV.IndependentVerifierLedger(v_ledger_path).read_all()
    assert len(ledger_rows) == 4
    assert all(r["signature_status"] == "signed_hmac_sha256" for r in ledger_rows)

    # Now run Production Gate B over PRs #101, #102, #103: #101 merges autonomously, #102 and #103 do NOT merge
    merged_prs: list[tuple[str, int, str]] = []
    gb_key = IV.load_verifier_hmac_key(C.independent_verifier_env())
    gate_b_inputs = [
        GBP.collect_pr_gate_inputs(
            "COPUR/fixture-green",
            raw_pr,
            owning_chief=raw_pr["owning_chief"],
            repo_language="python",
            verifier_hmac_key=gb_key,
        )
        for raw_pr in prs_by_repo["COPUR/fixture-green"]
    ]
    gb_res = GBP.run_gate_b_production_sweep(
        prs=gate_b_inputs,
        paused=False,
        store=GB.GateBDecisionStore(gb_store_path),
        ledger=GBP.GateBProductionLedger(gb_ledger_path),
        head_sha_fetcher=lambda r, n: {101: shas["green"], 102: shas["failing"], 103: shas["deleted_test"]}[n],
        merger=lambda r, n, s: (merged_prs.append((r, n, s)) or {"merge_sha": s}),
        held_prs=set(),
        debt_store=debt_store,
    )
    res_by_pr = {r["pr_number"]: r for r in gb_res["results"]}
    assert res_by_pr[101]["status"] == "merged"
    assert res_by_pr[102]["status"] != "merged"
    assert res_by_pr[103]["status"] != "merged"
    assert merged_prs == [("COPUR/fixture-green", 101, shas["green"])]
