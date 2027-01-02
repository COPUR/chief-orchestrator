"""Red-first TDD unit, local Git worktree, & Temporal journey tests for PLT-209:
PR conflict detection and resolution agent.

Trace: PLT-209 / UC-PLT-93 / PLT-FS-44 / PLT-F138 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-209
Gherkin: features/backlog/plt_209.feature & tests/acceptance/features/plt/144_pr_conflict_resolution.feature
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import pathlib
import subprocess
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_209.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "144_pr_conflict_resolution.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-209-pr-conflict-resolution.md"


def _git(cwd: pathlib.Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _create_conflicting_git_fixture(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str, str]:
    """Create a local bare remote with conflicting `main` and `feat/conflict` branches."""
    remote = tmp_path / "remote.git"
    remote.mkdir()
    _git(remote, "init", "--bare", "-b", "main")

    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(remote), str(seed))
    _git(seed, "config", "user.name", "Test Bot")
    _git(seed, "config", "user.email", "bot@example.invalid")

    (seed / "manifest.txt").write_text("alpha\n", encoding="utf-8")
    (seed / "tests").mkdir()
    (seed / "tests" / "test_app.py").write_text(
        "def test_alpha():\n    assert 1 + 1 == 2\n    assert 2 * 2 == 4\n",
        encoding="utf-8",
    )
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "chore: initial base")
    _git(seed, "push", "origin", "main")

    # Feature branch modifies manifest.txt
    _git(seed, "checkout", "-b", "feat/conflict")
    (seed / "manifest.txt").write_text("alpha\nfeature-entry\n", encoding="utf-8")
    _git(seed, "add", "manifest.txt")
    _git(seed, "commit", "-m", "feat: add feature-entry")
    _git(seed, "push", "origin", "feat/conflict")
    pr_head = _git(seed, "rev-parse", "HEAD")

    # Main advances with a conflicting line on manifest.txt
    _git(seed, "checkout", "main")
    (seed / "manifest.txt").write_text("alpha\nmain-entry\n", encoding="utf-8")
    _git(seed, "add", "manifest.txt")
    _git(seed, "commit", "-m", "feat: add main-entry")
    _git(seed, "push", "origin", "main")
    base_sha = _git(seed, "rev-parse", "HEAD")

    return remote, pr_head, base_sha


def test_plt_209_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@UC-PLT-93", "@PLT-FS-44", "@PLT-F138", "@mvp-1"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_pr_conflict_resolution_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.pr_conflict_resolution_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-209"
    assert defaults["base_branch"] == "main"
    assert defaults["max_agent_calls_per_pair"] == 1
    assert defaults["test_timeout_seconds"] == 120
    assert defaults["comment_marker_prefix"] == "chief-pr-conflict"
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/pull-request-conflict-handling/conflict-resolution-agent/mvp-1/resolve-conflicting-pull-request/v01/resolve-conflict"
    )

    over = config.pr_conflict_resolution_env(
        {
            "CHIEF_PR_CONFLICT_ENABLED": "false",
            "CHIEF_PR_CONFLICT_BASE_BRANCH": "develop",
            "CHIEF_PR_CONFLICT_TEST_TIMEOUT_S": "60",
            "CHIEF_PR_CONFLICT_MARKER_PREFIX": "custom-conflict-marker",
        }
    )
    assert over["enabled"] is False
    assert over["base_branch"] == "develop"
    assert over["test_timeout_seconds"] == 60
    assert over["comment_marker_prefix"] == "custom-conflict-marker"

    for bad_env in (
        {"CHIEF_PR_CONFLICT_ENABLED": "maybe"},
        {"CHIEF_PR_CONFLICT_BASE_BRANCH": "bad branch"},
        {"CHIEF_PR_CONFLICT_TEST_TIMEOUT_S": "0"},
        {"CHIEF_PR_CONFLICT_TEST_TIMEOUT_S": "abc"},
        {"CHIEF_PR_CONFLICT_MARKER_PREFIX": "BAD MARKER!"},
        {"CHIEF_PR_CONFLICT_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.pr_conflict_resolution_env(bad_env)


def test_clean_conflict_resolution_in_local_git_worktree_fast_forwards_via_trusted_publisher_and_caches_pair(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, pr_conflict_resolution as pcr

    remote, pr_head, base_sha = _create_conflicting_git_fixture(tmp_path)
    policy = pcr.PrConflictPolicy.from_env(config.pr_conflict_resolution_env({}))
    state = pcr.PrConflictStateStore(tmp_path / "state.json")
    pr_comments = pcr.InMemoryCommentSink()
    kaneo_comments = pcr.InMemoryCommentSink()

    seen_agent_envs: list[dict[str, str]] = []

    def clean_resolver(worktree: pathlib.Path, env: dict[str, str]) -> None:
        seen_agent_envs.append(dict(env))
        # Combine both entries cleanly without conflict markers and leave tests untouched
        (worktree / "manifest.txt").write_text("alpha\nmain-entry\nfeature-entry\n", encoding="utf-8")

    os.environ["GH_TOKEN"] = "ghp_" + "AmbientStub12345"
    try:
        engine = pcr.PrConflictResolutionEngine(
            policy=policy,
            state_store=state,
            pr_comments=pr_comments,
            kaneo_comments=kaneo_comments,
            worktree_root=tmp_path / "worktrees",
            audit_log_path=tmp_path / "audit.jsonl",
        )
        req = pcr.ConflictingPrRequest(
            pr_number=91,
            card_key="PLT-301",
            repository="COPUR/chief-orchestrator",
            remote_url=str(remote),
            pr_branch="feat/conflict",
            base_branch="main",
            expected_pr_head=pr_head,
            target_base_sha=base_sha,
            has_conflict=True,
        )
        # Deterministic run ID collapses duplicates
        assert req.deterministic_run_id() == req.deterministic_run_id()

        res = engine.resolve_pull_request(
            req,
            agent_resolver=clean_resolver,
            build_check=lambda wt: (True, "build ok"),
            test_check=lambda wt: (True, "tests ok"),
        )
    finally:
        os.environ.pop("GH_TOKEN", None)

    assert res.ok is True
    assert res.action == "pushed_fast_forward"
    assert res.agent_calls == 1
    assert res.new_head_sha is not None and res.new_head_sha != pr_head
    # Credential-free worktree check
    assert "GH_TOKEN" not in seen_agent_envs[0]
    assert "GITHUB_TOKEN" not in seen_agent_envs[0]
    # Worktree was cleaned up
    assert list((tmp_path / "worktrees").glob("*")) == []
    # Remote branch fast-forwarded cleanly and includes both entries
    verify_clone = tmp_path / "verify_clone"
    _git(tmp_path, "clone", "-b", "feat/conflict", str(remote), str(verify_clone))
    assert _git(verify_clone, "rev-parse", "HEAD") == res.new_head_sha
    assert (verify_clone / "manifest.txt").read_text(encoding="utf-8") == "alpha\nmain-entry\nfeature-entry\n"
    # Second run on same (expected_pr_head, target_base_sha) is cached with 0 repeat agent calls
    res_cached = engine.resolve_pull_request(
        req,
        agent_resolver=lambda *a: pytest.fail("cached pair must not invoke agent again"),
        build_check=lambda wt: (True, "ok"),
        test_check=lambda wt: (True, "ok"),
    )
    assert res_cached.ok is True
    assert res_cached.action == "cached_pair_noop"
    assert res_cached.agent_calls == 0
    assert engine.verify_audit_chain() == []


def test_resolution_that_deletes_skips_or_weakens_a_test_is_blocked_and_posts_masked_report(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, pr_conflict_resolution as pcr

    remote, pr_head, base_sha = _create_conflicting_git_fixture(tmp_path)
    policy = pcr.PrConflictPolicy.from_env(config.pr_conflict_resolution_env({}))
    pr_comments = pcr.InMemoryCommentSink()
    kaneo_comments = pcr.InMemoryCommentSink()
    engine = pcr.PrConflictResolutionEngine(
        policy=policy,
        state_store=pcr.PrConflictStateStore(tmp_path / "state.json"),
        pr_comments=pr_comments,
        kaneo_comments=kaneo_comments,
        worktree_root=tmp_path / "worktrees",
        audit_log_path=tmp_path / "audit.jsonl",
    )

    raw_token = "ghp_" + "SecretDiagStub999"

    def weakening_resolver(worktree: pathlib.Path, env: dict[str, str]) -> None:
        (worktree / "manifest.txt").write_text("alpha\nmain-entry\nfeature-entry\n", encoding="utf-8")
        # Weakens test_alpha by dropping one assert!
        (worktree / "tests" / "test_app.py").write_text(
            "def test_alpha():\n    assert 1 + 1 == 2\n",
            encoding="utf-8",
        )

    req = pcr.ConflictingPrRequest(
        pr_number=92,
        card_key="PLT-302",
        repository="COPUR/chief-orchestrator",
        remote_url=str(remote),
        pr_branch="feat/conflict",
        base_branch="main",
        expected_pr_head=pr_head,
        target_base_sha=base_sha,
        has_conflict=True,
    )
    res = engine.resolve_pull_request(
        req,
        agent_resolver=weakening_resolver,
        build_check=lambda wt: (True, "build ok"),
        test_check=lambda wt: (True, f"ran with token={raw_token}"),
    )
    assert res.ok is False
    assert res.action == "aborted_test_integrity"
    assert any("TEST_INTEGRITY" in v for v in res.violations)
    # Remote head untouched
    assert _git(remote, "rev-parse", "refs/heads/feat/conflict") == pr_head
    # Masked report posted on PR 92 and card PLT-302
    assert len(pr_comments.items["92"]) == 1
    assert len(kaneo_comments.items["PLT-302"]) == 1
    for body in (pr_comments.items["92"][0]["body"], kaneo_comments.items["PLT-302"][0]["body"]):
        assert "TEST_INTEGRITY" in body
        assert raw_token not in body

    # Direct unit verification of deleted and skipped test detection as well
    before = {"tests/test_x.py": "def test_one():\n    assert True\ndef test_two():\n    assert True\n"}
    deleted = {"tests/test_x.py": "def test_one():\n    assert True\n"}
    skipped = {
        "tests/test_x.py": "import pytest\n@pytest.mark.skip\ndef test_one():\n    assert True\ndef test_two():\n    assert True\n"
    }
    assert any("DELETED" in v for v in pcr.verify_test_integrity(before, deleted))
    assert any("SKIPPED" in v for v in pcr.verify_test_integrity(before, skipped))


def test_remaining_conflict_markers_or_failing_build_or_tests_abort_and_report(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, pr_conflict_resolution as pcr

    remote, pr_head, base_sha = _create_conflicting_git_fixture(tmp_path)
    policy = pcr.PrConflictPolicy.from_env(config.pr_conflict_resolution_env({}))
    pr_comments = pcr.InMemoryCommentSink()
    kaneo_comments = pcr.InMemoryCommentSink()
    engine = pcr.PrConflictResolutionEngine(
        policy=policy,
        state_store=pcr.PrConflictStateStore(tmp_path / "state.json"),
        pr_comments=pr_comments,
        kaneo_comments=kaneo_comments,
        worktree_root=tmp_path / "worktrees",
        audit_log_path=tmp_path / "audit.jsonl",
    )

    req93 = pcr.ConflictingPrRequest(
        pr_number=93,
        card_key="PLT-303",
        repository="COPUR/chief-orchestrator",
        remote_url=str(remote),
        pr_branch="feat/conflict",
        base_branch="main",
        expected_pr_head=pr_head,
        target_base_sha=base_sha,
        has_conflict=True,
    )

    # 1. Conflict markers left in tracked file -> aborts
    res_markers = engine.resolve_pull_request(
        req93,
        agent_resolver=lambda wt, env: None,  # leaves git conflict markers in manifest.txt!
        build_check=lambda wt: (True, "ok"),
        test_check=lambda wt: (True, "ok"),
    )
    assert res_markers.ok is False
    assert res_markers.action == "aborted_conflict_markers"
    assert _git(remote, "rev-parse", "refs/heads/feat/conflict") == pr_head
    assert len(pr_comments.items["93"]) == 1
    assert len(kaneo_comments.items["PLT-303"]) == 1

    # 2. Clean markers, but test suite fails -> aborts and updates comment in place (still 1 comment!)
    req93_retry = pcr.ConflictingPrRequest(
        pr_number=93,
        card_key="PLT-303",
        repository="COPUR/chief-orchestrator",
        remote_url=str(remote),
        pr_branch="feat/conflict",
        base_branch="main",
        expected_pr_head=pr_head,
        target_base_sha=base_sha,
        has_conflict=True,
        force_recompute=True,
    )
    res_fail_test = engine.resolve_pull_request(
        req93_retry,
        agent_resolver=lambda wt, env: (wt / "manifest.txt").write_text(
            "alpha\nmain-entry\nfeature-entry\n", encoding="utf-8"
        ),
        build_check=lambda wt: (True, "ok"),
        test_check=lambda wt: (False, "pytest exited 1 on postgresql://u:secret@10.1.2.3:5432/db"),
    )
    assert res_fail_test.ok is False
    assert res_fail_test.action == "aborted_verification_failed"
    assert len(pr_comments.items["93"]) == 1
    assert "[REDACTED]" in pr_comments.items["93"][0]["body"]
    assert "10.1.2.3" not in pr_comments.items["93"][0]["body"]


def test_stale_pull_request_head_aborts_without_overwriting_new_commits_in_temporal(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import config, pr_conflict_resolution as pcr

    remote, pr_head, base_sha = _create_conflicting_git_fixture(tmp_path)
    policy = pcr.PrConflictPolicy.from_env(config.pr_conflict_resolution_env({}))
    pr_comments = pcr.InMemoryCommentSink()
    kaneo_comments = pcr.InMemoryCommentSink()

    def resolver_while_remote_moves(worktree: pathlib.Path, env: dict[str, str]) -> None:
        (worktree / "manifest.txt").write_text("alpha\nmain-entry\nfeature-entry\n", encoding="utf-8")
        # Simulate another contributor pushing a new commit to origin/feat/conflict concurrently!
        concurrent = tmp_path / "concurrent_pusher"
        _git(tmp_path, "clone", "-b", "feat/conflict", str(remote), str(concurrent))
        _git(concurrent, "config", "user.name", "Concurrent Dev")
        _git(concurrent, "config", "user.email", "dev@example.invalid")
        (concurrent / "extra.txt").write_text("newer commit\n", encoding="utf-8")
        _git(concurrent, "add", "extra.txt")
        _git(concurrent, "commit", "-m", "feat: concurrent update on PR")
        _git(concurrent, "push", "origin", "feat/conflict")

    engine = pcr.PrConflictResolutionEngine(
        policy=policy,
        state_store=pcr.PrConflictStateStore(tmp_path / "state.json"),
        pr_comments=pr_comments,
        kaneo_comments=kaneo_comments,
        worktree_root=tmp_path / "worktrees",
        audit_log_path=tmp_path / "audit.jsonl",
        default_agent_resolver=resolver_while_remote_moves,
        default_build_check=lambda wt: (True, "ok"),
        default_test_check=lambda wt: (True, "ok"),
    )

    req94 = pcr.ConflictingPrRequest(
        pr_number=94,
        card_key="PLT-304",
        repository="COPUR/chief-orchestrator",
        remote_url=str(remote),
        pr_branch="feat/conflict",
        base_branch="main",
        expected_pr_head=pr_head,
        target_base_sha=base_sha,
        has_conflict=True,
    )

    async def _run_temporal():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            activities = pcr.PrConflictResolutionActivities(engine)
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[pcr.PrConflictResolutionWorkflow],
                activities=[activities.resolve_conflicting_pr],
            ):
                return await asyncio.wait_for(
                    env.client.execute_workflow(
                        pcr.PrConflictResolutionWorkflow.run,
                        req94.to_dict(),
                        id=policy.workflow_id_pattern,
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )

    wf_res = asyncio.run(_run_temporal())
    assert wf_res["ok"] is False
    assert wf_res["action"] == "aborted_stale_head"
    assert any("STALE_HEAD" in v for v in wf_res["violations"])
    # Remote still has the concurrent contributor's commit (not overwritten!)
    remote_now = _git(remote, "rev-parse", "refs/heads/feat/conflict")
    assert remote_now != pr_head
    assert "STALE_HEAD" in pr_comments.items["94"][0]["body"]
    assert "STALE_HEAD" in kaneo_comments.items["PLT-304"][0]["body"]


def test_negative_fail_closed_disabled_policy_non_conflicting_noop_tampered_audit_and_markdown(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, pr_conflict_resolution as pcr

    disabled = pcr.PrConflictPolicy.from_env(
        config.pr_conflict_resolution_env({"CHIEF_PR_CONFLICT_ENABLED": "false"})
    )
    engine_dis = pcr.PrConflictResolutionEngine(
        policy=disabled,
        state_store=pcr.PrConflictStateStore(tmp_path / "s1.json"),
        pr_comments=pcr.InMemoryCommentSink(),
        kaneo_comments=pcr.InMemoryCommentSink(),
        worktree_root=tmp_path / "wt1",
        audit_log_path=tmp_path / "audit1.jsonl",
    )
    sample = pcr.ConflictingPrRequest(
        pr_number=95,
        card_key="PLT-305",
        repository="COPUR/chief-orchestrator",
        remote_url=str(tmp_path),
        pr_branch="feat/x",
        base_branch="main",
        expected_pr_head="a1b2c3d",
        target_base_sha="e5f6a7b",
        has_conflict=True,
    )
    res_dis = engine_dis.resolve_pull_request(sample)
    assert res_dis.ok is False and "PR_CONFLICT_DISABLED_FAIL_CLOSED" in res_dis.violations

    enabled = pcr.PrConflictPolicy.from_env(config.pr_conflict_resolution_env({}))
    engine_ok = pcr.PrConflictResolutionEngine(
        policy=enabled,
        state_store=pcr.PrConflictStateStore(tmp_path / "s2.json"),
        pr_comments=pcr.InMemoryCommentSink(),
        kaneo_comments=pcr.InMemoryCommentSink(),
        worktree_root=tmp_path / "wt2",
        audit_log_path=tmp_path / "audit2.jsonl",
    )
    # Non-conflicting PR makes 0 model calls
    clean_pr = dataclasses.replace(sample, has_conflict=False) if hasattr(pcr, "dataclasses") else pcr.ConflictingPrRequest(
        pr_number=95,
        card_key="PLT-305",
        repository="COPUR/chief-orchestrator",
        remote_url=str(tmp_path),
        pr_branch="feat/x",
        base_branch="main",
        expected_pr_head="a1b2c3d",
        target_base_sha="e5f6a7b",
        has_conflict=False,
    )
    res_noop = engine_ok.resolve_pull_request(clean_pr)
    assert res_noop.ok is True and res_noop.action == "noop_no_conflict" and res_noop.agent_calls == 0

    # Invalid card / repo fails closed
    bad_req = pcr.ConflictingPrRequest(
        pr_number=0,
        card_key="",
        repository="bad-repo",
        remote_url="",
        pr_branch="",
        base_branch="main",
        expected_pr_head="",
        target_base_sha="",
        has_conflict=True,
    )
    res_bad = engine_ok.resolve_pull_request(bad_req)
    assert res_bad.ok is False and len(res_bad.violations) >= 2

    # Tampered audit chain detected
    audit_file = tmp_path / "audit2.jsonl"
    audit_file.write_text(
        json.dumps({"action": "forged", "prev_hash": "0" * 64, "entry_hash": "bad"}) + "\n",
        encoding="utf-8",
    )
    assert any("AUDIT_ENTRY_HASH_MISMATCH" in e for e in engine_ok.verify_audit_chain())

    # Canonical adoption dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-209 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert pcr.validate_pr_conflict_markdown(doc_text) == []
    assert pcr.validate_pr_conflict_markdown("# Incomplete\n") != []
    assert any("anonymity" in e for e in pcr.validate_pr_conflict_markdown(doc_text + "\nleak@gmail.com\n"))
