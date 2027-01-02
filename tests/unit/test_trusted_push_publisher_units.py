"""Red-first TDD unit, local bare Git, & Temporal journey tests for PLT-219:
Agents hold no long-lived GitHub credentials; trusted push step.

Trace: PLT-219 / UC-PLT-103 / PLT-FS-54 / PLT-F148 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-219
Gherkin: features/backlog/plt_219.feature & tests/acceptance/features/plt/154_credential_free_agents_trusted_push.feature
"""

from __future__ import annotations

import asyncio
import base64
import json
import pathlib
import subprocess
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_219.feature"
PLT_FEATURE = (
    ROOT / "tests" / "acceptance" / "features" / "plt" / "154_credential_free_agents_trusted_push.feature"
)
DOC_PATH = ROOT / "docs" / "adoption" / "plt-219-trusted-push-publisher.md"


def _git(cwd: pathlib.Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _create_sandbox_git_fixture(tmp_path: pathlib.Path, branch_name: str) -> tuple[pathlib.Path, pathlib.Path, str]:
    """Create a local bare remote (`remote.git`) and a sandbox clone checked out on `branch_name`."""
    remote = tmp_path / "remote.git"
    remote.mkdir(parents=True, exist_ok=True)
    _git(remote, "init", "--bare", "-b", "main")

    sandbox = tmp_path / "sandbox_repo"
    _git(tmp_path, "clone", str(remote), str(sandbox))
    _git(sandbox, "config", "user.name", "Sandbox Agent")
    _git(sandbox, "config", "user.email", "sandbox@example.invalid")

    (sandbox / "src").mkdir()
    (sandbox / "src" / "service.py").write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (sandbox / "tests").mkdir()
    (sandbox / "tests" / "test_service.py").write_text(
        "def test_compute():\n    assert 1 + 1 == 2\n    assert 2 + 1 == 3\n",
        encoding="utf-8",
    )
    (sandbox / ".github" / "workflows").mkdir(parents=True)
    (sandbox / ".github" / "workflows" / "ci.yml").write_text("name: ci\non: [pull_request]\n", encoding="utf-8")

    _git(sandbox, "add", ".")
    _git(sandbox, "commit", "-m", "chore: base commit")
    _git(sandbox, "push", "origin", "main")
    base_sha = _git(sandbox, "rev-parse", "HEAD")

    _git(sandbox, "checkout", "-b", branch_name)
    return remote, sandbox, base_sha


def test_plt_219_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@UC-PLT-103", "@PLT-FS-54", "@PLT-F148", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_trusted_push_publisher_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.trusted_push_publisher_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-219"
    assert defaults["allowed_branch_prefixes"] == ("feat/", "fix/", "chore/", "docs/")
    assert ".github/workflows/" in defaults["protected_ci_paths"]
    assert defaults["token_ttl_max_seconds"] == 300
    assert defaults["comment_marker_prefix"] == "chief-trusted-push"
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/credential-isolation/trusted-push-publisher/mvp-1/publish-validated-commits/v01/validate-and-push"
    )

    over = config.trusted_push_publisher_env(
        {
            "CHIEF_TRUSTED_PUSH_ENABLED": "false",
            "CHIEF_TRUSTED_PUSH_BRANCH_PREFIXES": "feat/,hotfix/",
            "CHIEF_TRUSTED_PUSH_PROTECTED_CI_PATHS": ".github/workflows/,policy/",
            "CHIEF_TRUSTED_PUSH_TOKEN_TTL_MAX_S": "120",
            "CHIEF_TRUSTED_PUSH_MARKER_PREFIX": "custom-trusted-push",
        }
    )
    assert over["enabled"] is False
    assert over["allowed_branch_prefixes"] == ("feat/", "hotfix/")
    assert over["protected_ci_paths"] == (".github/workflows/", "policy/")
    assert over["token_ttl_max_seconds"] == 120
    assert over["comment_marker_prefix"] == "custom-trusted-push"

    for bad_env in (
        {"CHIEF_TRUSTED_PUSH_ENABLED": "maybe"},
        {"CHIEF_TRUSTED_PUSH_BRANCH_PREFIXES": " , "},
        {"CHIEF_TRUSTED_PUSH_PROTECTED_CI_PATHS": " , "},
        {"CHIEF_TRUSTED_PUSH_TOKEN_TTL_MAX_S": "10"},
        {"CHIEF_TRUSTED_PUSH_TOKEN_TTL_MAX_S": "99999"},
        {"CHIEF_TRUSTED_PUSH_MARKER_PREFIX": "BAD MARKER!"},
        {"CHIEF_TRUSTED_PUSH_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.trusted_push_publisher_env(bad_env)


def test_sandbox_preflight_strips_and_aborts_on_any_ambient_github_or_ssh_credential(
    tmp_path: pathlib.Path,
):
    from orchestrator import trusted_push_publisher as tpp

    leaked_token = "ghp_" + "RuntimeLeakedTokenStub99"
    dirty_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "GH_TOKEN": leaked_token,
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
    }

    # Scenario 2: Preflight check detects ambient credential and aborts fail-closed with masked error
    preflight = tpp.assert_sandbox_credential_free(
        card_key="PLT-321",
        env_map=dirty_env,
        credential_files=(tmp_path / ".git-credentials",),
    )
    assert preflight.ok is False
    assert any("SANDBOX_CREDENTIAL_LEAK_DETECTED:GH_TOKEN" in v for v in preflight.violations)
    assert any("SANDBOX_CREDENTIAL_LEAK_DETECTED:SSH_AUTH_SOCK" in v for v in preflight.violations)
    assert leaked_token not in json.dumps(preflight.to_dict())

    # Credential store file on disk also triggers fail-closed preflight abort
    cred_file = tmp_path / ".git-credentials"
    cred_file.write_text(f"https://x-access-token:{leaked_token}@github.com\n", encoding="utf-8")
    cleaned_env = tpp.strip_sandbox_credentials(dirty_env)
    assert "GH_TOKEN" not in cleaned_env and "SSH_AUTH_SOCK" not in cleaned_env

    preflight_file = tpp.assert_sandbox_credential_free(
        card_key="PLT-321",
        env_map=cleaned_env,
        credential_files=(cred_file,),
    )
    assert preflight_file.ok is False
    assert any("SANDBOX_CREDENTIAL_STORE_PRESENT" in v for v in preflight_file.violations)

    cred_file.unlink()
    preflight_clean = tpp.assert_sandbox_credential_free(
        card_key="PLT-320",
        env_map=cleaned_env,
        credential_files=(cred_file,),
    )
    assert preflight_clean.ok is True


def test_clean_sandbox_commits_pass_4_checks_push_fast_forward_discard_token_and_leave_zero_token_in_temporal_history(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker
    from orchestrator import config, trusted_push_publisher as tpp

    remote, sandbox, base_sha = _create_sandbox_git_fixture(tmp_path, "feat/plt_320-clean")
    (sandbox / "src" / "service.py").write_text(
        "def compute(x: int) -> int:\n    return (x + 1) * 2\n",
        encoding="utf-8",
    )
    _git(sandbox, "add", "src/service.py")
    _git(sandbox, "commit", "-m", "feat(plt-320): double incremented result")
    candidate_sha = _git(sandbox, "rev-parse", "HEAD")

    policy = tpp.TrustedPushPolicy.from_env(config.trusted_push_publisher_env({}))
    minted_secret = "ghs_" + "EphemeralInstallTokenStub77"
    token_provider = tpp.InMemoryGitHubAppTokenProvider(secret_value=minted_secret, ttl_seconds=180)
    pr_adapter = tpp.InMemoryTrustedPrAdapter()
    kaneo = tpp.InMemoryTrustedCardCommentAdapter()
    audit_path = tmp_path / "audit.jsonl"

    engine = tpp.TrustedPushPublisherEngine(
        policy=policy,
        token_provider=token_provider,
        pr_adapter=pr_adapter,
        kaneo=kaneo,
        audit_log_path=audit_path,
    )

    req = tpp.TrustedPublishRequest(
        card_key="PLT-320",
        repository="COPUR/chief-orchestrator",
        remote_url=str(remote),
        workspace_path=str(sandbox),
        branch="feat/plt_320-clean",
        base_sha=base_sha,
        allowed_path_prefixes=("src/", "tests/"),
        gate_b_authorization=None,
    )

    async def _run_temporal():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            acts = tpp.TrustedPushActivities(engine)
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[tpp.TrustedPushPublisherWorkflow],
                activities=[acts.validate_and_push_commits],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                handle = await env.client.start_workflow(
                    tpp.TrustedPushPublisherWorkflow.run,
                    req.to_dict(),
                    id=policy.workflow_id_pattern,
                    task_queue="chief-plt",
                )
                out = await asyncio.wait_for(handle.result(), timeout=30.0)
                hist = await handle.fetch_history()
                return out, hist.to_json_dict()

    res, hist_dict = asyncio.run(_run_temporal())
    assert res["ok"] is True
    assert res["action"] == "pushed_fast_forward"
    assert res["pushed_sha"] == candidate_sha
    assert res["pr_number"] is not None
    # Remote branch received the fast-forward commit
    assert _git(remote, "rev-parse", "refs/heads/feat/plt_320-clean") == candidate_sha
    # Short-lived token was minted once and immediately discarded
    assert token_provider.mint_count == 1
    assert token_provider.discard_count == 1
    assert token_provider.active_tokens == {}
    # Requirement 6: Zero installation token presence in Temporal history (plain or base64), result, or audit log!
    hist_raw = json.dumps(hist_dict)
    assert minted_secret not in hist_raw
    assert base64.b64encode(minted_secret.encode("utf-8")).decode("ascii") not in hist_raw
    assert minted_secret not in json.dumps(res)
    assert minted_secret not in audit_path.read_text(encoding="utf-8")
    assert engine.verify_audit_chain() == []

    # Idempotency: re-running when remote is already at candidate_sha succeeds with 0 new PRs
    res_dup = engine.validate_and_push(req)
    assert res_dup.ok is True
    assert len(pr_adapter.prs) == 1


def test_secret_or_weakened_test_and_unapproved_ci_workflow_edit_are_blocked_before_push(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, trusted_push_publisher as tpp

    policy = tpp.TrustedPushPolicy.from_env(config.trusted_push_publisher_env({}))
    token_provider = tpp.InMemoryGitHubAppTokenProvider(secret_value="ghs_" + "UnusedTokenStub11", ttl_seconds=120)
    pr_adapter = tpp.InMemoryTrustedPrAdapter()
    kaneo = tpp.InMemoryTrustedCardCommentAdapter()
    engine = tpp.TrustedPushPublisherEngine(
        policy=policy,
        token_provider=token_provider,
        pr_adapter=pr_adapter,
        kaneo=kaneo,
        audit_log_path=tmp_path / "audit.jsonl",
    )

    # Scenario 3: Commit introducing a secret AND weakening an existing test -> blocked before minting token or pushing!
    remote_s3, sandbox_s3, base_s3 = _create_sandbox_git_fixture(tmp_path / "s3", "feat/plt_322-bad")
    committed_secret = "ghp_" + "CommittedSecretStub54321"
    (sandbox_s3 / "src" / "service.py").write_text(
        f"API_TOKEN = '{committed_secret}'\n",
        encoding="utf-8",
    )
    # Also weakens test_compute from 2 asserts down to 1 assert
    (sandbox_s3 / "tests" / "test_service.py").write_text(
        "def test_compute():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    _git(sandbox_s3, "add", ".")
    _git(sandbox_s3, "commit", "-m", "feat(plt-322): bad commit")

    res_s3 = engine.validate_and_push(
        tpp.TrustedPublishRequest(
            card_key="PLT-322",
            repository="COPUR/chief-orchestrator",
            remote_url=str(remote_s3),
            workspace_path=str(sandbox_s3),
            branch="feat/plt_322-bad",
            base_sha=base_s3,
            allowed_path_prefixes=("src/", "tests/"),
        )
    )
    assert res_s3.ok is False
    assert any("SECRET_SCAN_VIOLATION" in v for v in res_s3.violations)
    assert any("TEST_INTEGRITY" in v for v in res_s3.violations)
    assert token_provider.mint_count == 0
    assert _git(remote_s3, "for-each-ref", "refs/heads/feat/plt_322-bad") == ""
    assert len(kaneo.comments["PLT-322"]) == 1
    assert committed_secret not in kaneo.comments["PLT-322"][0]["body"]

    # Scenario 4: Modifying `.github/workflows/ci.yml` without Gate B authorization -> blocked!
    remote_s4, sandbox_s4, base_s4 = _create_sandbox_git_fixture(tmp_path / "s4", "feat/plt_323-ci")
    (sandbox_s4 / ".github" / "workflows" / "ci.yml").write_text(
        "name: ci\non: [push]\n",
        encoding="utf-8",
    )
    _git(sandbox_s4, "add", ".github/workflows/ci.yml")
    _git(sandbox_s4, "commit", "-m", "chore(plt-323): touch ci workflow")

    res_s4_blocked = engine.validate_and_push(
        tpp.TrustedPublishRequest(
            card_key="PLT-323",
            repository="COPUR/chief-orchestrator",
            remote_url=str(remote_s4),
            workspace_path=str(sandbox_s4),
            branch="feat/plt_323-ci",
            base_sha=base_s4,
            allowed_path_prefixes=(".github/workflows/",),
            gate_b_authorization=None,
        )
    )
    assert res_s4_blocked.ok is False
    assert any("GATE_B_AUTHORIZATION_REQUIRED" in v for v in res_s4_blocked.violations)
    assert token_provider.mint_count == 0
    assert _git(remote_s4, "for-each-ref", "refs/heads/feat/plt_323-ci") == ""
    assert len(kaneo.comments["PLT-323"]) == 1
    assert "GATE_B_AUTHORIZATION_REQUIRED" in kaneo.comments["PLT-323"][0]["body"]

    # With explicit Gate B authorization from engineering-lead, workflow edit is permitted
    res_s4_approved = engine.validate_and_push(
        tpp.TrustedPublishRequest(
            card_key="PLT-323",
            repository="COPUR/chief-orchestrator",
            remote_url=str(remote_s4),
            workspace_path=str(sandbox_s4),
            branch="feat/plt_323-ci",
            base_sha=base_s4,
            allowed_path_prefixes=(".github/workflows/",),
            gate_b_authorization=tpp.GateBAuthorization(
                approval_id="gateb-2026-12-26-01",
                approver_role="engineering-lead",
                approved=True,
            ),
        )
    )
    assert res_s4_approved.ok is True
    assert res_s4_approved.action == "pushed_fast_forward"


def test_negative_fail_closed_disabled_policy_bad_branch_non_fast_forward_tampered_audit_and_markdown(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, trusted_push_publisher as tpp

    remote, sandbox, base_sha = _create_sandbox_git_fixture(tmp_path / "neg", "main-illegal-branch")
    (sandbox / "src" / "service.py").write_text("def compute(x: int) -> int:\n    return x\n", encoding="utf-8")
    _git(sandbox, "add", "src/service.py")
    _git(sandbox, "commit", "-m", "chore: edit on bad branch name")

    disabled = tpp.TrustedPushPolicy.from_env(
        config.trusted_push_publisher_env({"CHIEF_TRUSTED_PUSH_ENABLED": "false"})
    )
    eng_dis = tpp.TrustedPushPublisherEngine(
        policy=disabled,
        token_provider=tpp.InMemoryGitHubAppTokenProvider("ghs_" + "Stub00", 60),
        pr_adapter=tpp.InMemoryTrustedPrAdapter(),
        kaneo=tpp.InMemoryTrustedCardCommentAdapter(),
        audit_log_path=tmp_path / "audit_dis.jsonl",
    )
    res_dis = eng_dis.validate_and_push(
        tpp.TrustedPublishRequest(
            card_key="PLT-324",
            repository="COPUR/chief-orchestrator",
            remote_url=str(remote),
            workspace_path=str(sandbox),
            branch="main-illegal-branch",
            base_sha=base_sha,
        )
    )
    assert res_dis.ok is False and "TRUSTED_PUSH_DISABLED_FAIL_CLOSED" in res_dis.violations

    enabled = tpp.TrustedPushPolicy.from_env(config.trusted_push_publisher_env({}))
    eng_ok = tpp.TrustedPushPublisherEngine(
        policy=enabled,
        token_provider=tpp.InMemoryGitHubAppTokenProvider("ghs_" + "Stub01", 60),
        pr_adapter=tpp.InMemoryTrustedPrAdapter(),
        kaneo=tpp.InMemoryTrustedCardCommentAdapter(),
        audit_log_path=tmp_path / "audit_ok.jsonl",
    )
    res_bad_branch = eng_ok.validate_and_push(
        tpp.TrustedPublishRequest(
            card_key="PLT-324",
            repository="COPUR/chief-orchestrator",
            remote_url=str(remote),
            workspace_path=str(sandbox),
            branch="main-illegal-branch",
            base_sha=base_sha,
            allowed_path_prefixes=("docs/",),  # src/service.py is also out of scope!
        )
    )
    assert res_bad_branch.ok is False
    assert any("BRANCH_NAMING_VIOLATION" in v for v in res_bad_branch.violations)
    assert any("OUT_OF_SCOPE_PATH_VIOLATION" in v for v in res_bad_branch.violations)

    # Tampered audit chain detected
    bad_audit = tmp_path / "audit_ok.jsonl"
    bad_audit.write_text(
        json.dumps({"action": "forged", "prev_hash": "0" * 64, "entry_hash": "bad"}) + "\n",
        encoding="utf-8",
    )
    assert any("AUDIT_ENTRY_HASH_MISMATCH" in e for e in eng_ok.verify_audit_chain())

    # Canonical adoption dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-219 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert tpp.validate_trusted_push_markdown(doc_text) == []
    assert tpp.validate_trusted_push_markdown("# Incomplete\n") != []
    assert any("anonymity" in e for e in tpp.validate_trusted_push_markdown(doc_text + "\nleak@gmail.com\n"))
