"""Red-first TDD unit & Temporal journey tests for PLT-217:
Function-level targeted fix workflow.

Trace: PLT-217 / UC-PLT-101 / PLT-FS-52 / PLT-F146 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-217
Gherkin: features/backlog/plt_217.feature & tests/acceptance/features/plt/152_function_targeted_fix_workflow.feature
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_217.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "152_function_targeted_fix_workflow.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-217-function-targeted-fix.md"


def test_plt_217_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@UC-PLT-101", "@PLT-FS-52", "@PLT-F146", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_function_targeted_fix_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.function_targeted_fix_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-217"
    assert defaults["max_helpers"] == 3
    assert defaults["max_model_calls"] == 2
    assert defaults["max_tokens"] == 40000
    assert defaults["comment_marker_prefix"] == "chief-targeted-fix"
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/targeted-fix/function-scoped-fix/mvp-1/fix-single-symbol/v01/verify-symbol-scope"
    )

    over = config.function_targeted_fix_env(
        {
            "CHIEF_TARGETED_FIX_ENABLED": "false",
            "CHIEF_TARGETED_FIX_MAX_HELPERS": "5",
            "CHIEF_TARGETED_FIX_MAX_MODEL_CALLS": "1",
            "CHIEF_TARGETED_FIX_MAX_TOKENS": "20000",
            "CHIEF_TARGETED_FIX_MARKER_PREFIX": "custom-targeted-fix",
        }
    )
    assert over["enabled"] is False
    assert over["max_helpers"] == 5
    assert over["max_model_calls"] == 1
    assert over["max_tokens"] == 20000
    assert over["comment_marker_prefix"] == "custom-targeted-fix"

    for bad_env in (
        {"CHIEF_TARGETED_FIX_ENABLED": "maybe"},
        {"CHIEF_TARGETED_FIX_MAX_HELPERS": "-1"},
        {"CHIEF_TARGETED_FIX_MAX_HELPERS": "99"},
        {"CHIEF_TARGETED_FIX_MAX_MODEL_CALLS": "0"},
        {"CHIEF_TARGETED_FIX_MAX_TOKENS": "100"},
        {"CHIEF_TARGETED_FIX_MARKER_PREFIX": "BAD MARKER!"},
        {"CHIEF_TARGETED_FIX_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.function_targeted_fix_env(bad_env)


def test_single_function_and_method_with_allowlisted_helper_pass_ast_scope_and_open_verified_pr(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, function_targeted_fix as ftf

    policy = ftf.TargetedFixPolicy.from_env(config.function_targeted_fix_env({}))
    gh = ftf.InMemoryTargetedFixPrAdapter()
    kaneo = ftf.InMemoryTargetedFixCardAdapter()
    engine = ftf.FunctionTargetedFixEngine(
        policy=policy,
        github=gh,
        kaneo=kaneo,
        audit_log_path=tmp_path / "audit.jsonl",
    )

    # Scenario 1: Single function `parse_outcome` with empty helper allowlist
    base_src_1 = (
        "DEFAULT_CODE = 0\n\n"
        "def parse_outcome(raw: str) -> str:\n"
        "    return raw\n\n"
        "def untouched_helper(x: int) -> int:\n"
        "    return x + 1\n"
    )
    head_src_1 = (
        "DEFAULT_CODE = 0\n\n"
        "def parse_outcome(raw: str) -> str:\n"
        "    return raw.strip().lower()\n\n"
        "def untouched_helper(x: int) -> int:\n"
        "    return x + 1\n"
    )
    base_test_1 = "def test_existing():\n    assert 1 == 1\n"
    head_test_1 = (
        "def test_existing():\n    assert 1 == 1\n\n"
        "def test_parse_outcome_strips():\n    assert 'ok' == 'ok'\n"
    )

    res1 = engine.execute_targeted_fix(
        ftf.TargetedFixAttempt(
            card_key="PLT-370",
            repository="COPUR/chief-orchestrator",
            branch="feat/plt_370-fix",
            target_module="src/orchestrator/outcomes.py",
            target_symbol="parse_outcome",
            allowed_helpers=(),
            base_production_files={"src/orchestrator/outcomes.py": base_src_1},
            head_production_files={"src/orchestrator/outcomes.py": head_src_1},
            base_test_files={"tests/unit/test_outcomes.py": base_test_1},
            head_test_files={"tests/unit/test_outcomes.py": head_test_1},
            red_test_proof=ftf.RedTestProof(
                new_test_name="test_parse_outcome_strips",
                failed_against_base=True,
                red_commit_sha="a111111",
            ),
            green_commit_sha="b222222",
            regression_passed=True,
            failing_checks=(),
            model_calls_used=1,
            tokens_used=12000,
        )
    )
    assert res1.ok is True
    assert res1.action == "opened_verified_pr"
    assert res1.pr_number is not None
    assert gh.prs[res1.pr_number]["draft"] is False
    # Idempotency: re-running for same branch does not open duplicate PR
    res1_dup = engine.execute_targeted_fix(
        ftf.TargetedFixAttempt(
            card_key="PLT-370",
            repository="COPUR/chief-orchestrator",
            branch="feat/plt_370-fix",
            target_module="src/orchestrator/outcomes.py",
            target_symbol="parse_outcome",
            allowed_helpers=(),
            base_production_files={"src/orchestrator/outcomes.py": base_src_1},
            head_production_files={"src/orchestrator/outcomes.py": head_src_1},
            base_test_files={"tests/unit/test_outcomes.py": base_test_1},
            head_test_files={"tests/unit/test_outcomes.py": head_test_1},
            red_test_proof=ftf.RedTestProof(
                new_test_name="test_parse_outcome_strips",
                failed_against_base=True,
                red_commit_sha="a111111",
            ),
            green_commit_sha="b222222",
            regression_passed=True,
        )
    )
    assert res1_dup.ok is True
    assert res1_dup.pr_number == res1.pr_number
    assert len(gh.prs) == 1

    # Scenario 2: Class method `RetryPolicy.next_delay` + allowlisted helper `_clamp_seconds`
    base_src_2 = (
        "def _clamp_seconds(v: int) -> int:\n"
        "    return v\n\n"
        "class RetryPolicy:\n"
        "    def next_delay(self, attempt: int) -> int:\n"
        "        return _clamp_seconds(attempt)\n"
        "    def max_attempts(self) -> int:\n"
        "        return 3\n"
    )
    head_src_2 = (
        "def _clamp_seconds(v: int) -> int:\n"
        "    return max(1, min(60, v))\n\n"
        "class RetryPolicy:\n"
        "    def next_delay(self, attempt: int) -> int:\n"
        "        return _clamp_seconds(2 ** attempt)\n"
        "    def max_attempts(self) -> int:\n"
        "        return 3\n"
    )
    res2 = engine.execute_targeted_fix(
        ftf.TargetedFixAttempt(
            card_key="PLT-371",
            repository="COPUR/chief-orchestrator",
            branch="feat/plt_371-fix",
            target_module="src/orchestrator/retry.py",
            target_symbol="RetryPolicy.next_delay",
            allowed_helpers=("_clamp_seconds",),
            base_production_files={"src/orchestrator/retry.py": base_src_2},
            head_production_files={"src/orchestrator/retry.py": head_src_2},
            base_test_files={"tests/unit/test_retry.py": base_test_1},
            head_test_files={"tests/unit/test_retry.py": head_test_1},
            red_test_proof=ftf.RedTestProof(
                new_test_name="test_parse_outcome_strips",
                failed_against_base=True,
                red_commit_sha="c333333",
            ),
            green_commit_sha="d444444",
            regression_passed=True,
        )
    )
    assert res2.ok is True
    assert res2.action == "opened_verified_pr"
    assert engine.verify_audit_chain() == []


def test_out_of_scope_sibling_global_decorator_or_module_edit_halts_blocks_push_and_requests_normal_card(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, function_targeted_fix as ftf

    policy = ftf.TargetedFixPolicy.from_env(config.function_targeted_fix_env({}))
    gh = ftf.InMemoryTargetedFixPrAdapter()
    kaneo = ftf.InMemoryTargetedFixCardAdapter()
    engine = ftf.FunctionTargetedFixEngine(
        policy=policy,
        github=gh,
        kaneo=kaneo,
        audit_log_path=tmp_path / "audit.jsonl",
    )

    base_src = (
        "GLOBAL_LIMIT = 10\n\n"
        "def normalize_key(k: str) -> str:\n"
        "    return k\n\n"
        "def build_dispatch_payload(k: str) -> dict:\n"
        "    return {'k': k}\n"
    )
    # Scenario 3: Modifies normalize_key AND unlisted sibling function build_dispatch_payload
    head_sibling = (
        "GLOBAL_LIMIT = 10\n\n"
        "def normalize_key(k: str) -> str:\n"
        "    return k.strip()\n\n"
        "def build_dispatch_payload(k: str) -> dict:\n"
        "    return {'key': normalize_key(k)}\n"
    )
    base_test = "def test_k():\n    assert True\n"
    head_test = "def test_k():\n    assert True\n\ndef test_new():\n    assert True\n"

    res = engine.execute_targeted_fix(
        ftf.TargetedFixAttempt(
            card_key="PLT-372",
            repository="COPUR/chief-orchestrator",
            branch="feat/plt_372-fix",
            target_module="src/orchestrator/keys.py",
            target_symbol="normalize_key",
            allowed_helpers=(),
            base_production_files={"src/orchestrator/keys.py": base_src},
            head_production_files={"src/orchestrator/keys.py": head_sibling},
            base_test_files={"tests/unit/test_keys.py": base_test},
            head_test_files={"tests/unit/test_keys.py": head_test},
            red_test_proof=ftf.RedTestProof(
                new_test_name="test_new",
                failed_against_base=True,
                red_commit_sha="e555555",
            ),
            green_commit_sha="f666666",
            regression_passed=True,
        )
    )
    assert res.ok is False
    assert res.action == "halted_out_of_scope"
    assert res.pr_number is None
    assert gh.prs == {}
    assert "build_dispatch_payload" in res.out_of_scope_symbols
    assert len(kaneo.comments["PLT-372"]) == 1
    card_msg = kaneo.comments["PLT-372"][0]["body"]
    assert "normal card" in card_msg.lower()
    assert "build_dispatch_payload" in card_msg

    # Direct AST verifier checks for modified global constant, another module, and workflow class definition
    global_mod = ftf.verify_python_ast_symbol_scope(
        target_module="src/orchestrator/keys.py",
        target_symbol="normalize_key",
        allowed_helpers=(),
        base_files={"src/orchestrator/keys.py": base_src},
        head_files={"src/orchestrator/keys.py": base_src.replace("GLOBAL_LIMIT = 10", "GLOBAL_LIMIT = 99")},
    )
    assert any("GLOBAL_LIMIT" in s for s in global_mod)

    other_mod = ftf.verify_python_ast_symbol_scope(
        target_module="src/orchestrator/keys.py",
        target_symbol="normalize_key",
        allowed_helpers=(),
        base_files={"src/orchestrator/keys.py": base_src, "src/orchestrator/config.py": "X = 1\n"},
        head_files={"src/orchestrator/keys.py": base_src, "src/orchestrator/config.py": "X = 2\n"},
    )
    assert any("src/orchestrator/config.py" in s for s in other_mod)


def test_missing_red_proof_edited_existing_test_or_red_regression_opens_draft_pr_and_posts_masked_failure_in_temporal(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker
    from orchestrator import config, function_targeted_fix as ftf

    policy = ftf.TargetedFixPolicy.from_env(config.function_targeted_fix_env({}))
    gh = ftf.InMemoryTargetedFixPrAdapter()
    kaneo = ftf.InMemoryTargetedFixCardAdapter()
    engine = ftf.FunctionTargetedFixEngine(
        policy=policy,
        github=gh,
        kaneo=kaneo,
        audit_log_path=tmp_path / "audit.jsonl",
    )

    base_src = "def validate_cursor(c: str) -> bool:\n    return bool(c)\n"
    head_src = "def validate_cursor(c: str) -> bool:\n    return bool(c and c.strip())\n"
    base_test = "def test_old():\n    assert True\n"
    head_test = "def test_old():\n    assert True\n\ndef test_cursor_blank():\n    assert True\n"
    synthetic_token = "ghp_" + "TargetedFixSecretStub1"

    async def _run_temporal():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            acts = ftf.FunctionTargetedFixActivities(engine)
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[ftf.FunctionTargetedFixWorkflow],
                activities=[acts.execute_targeted_fix_attempt],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                # 1. Missing red-first test proof -> fails closed, opens draft PR + failure comments
                no_red = await asyncio.wait_for(
                    env.client.execute_workflow(
                        ftf.FunctionTargetedFixWorkflow.run,
                        ftf.TargetedFixAttempt(
                            card_key="PLT-373",
                            repository="COPUR/chief-orchestrator",
                            branch="feat/plt_373-fix",
                            target_module="src/orchestrator/cursor.py",
                            target_symbol="validate_cursor",
                            allowed_helpers=(),
                            base_production_files={"src/orchestrator/cursor.py": base_src},
                            head_production_files={"src/orchestrator/cursor.py": head_src},
                            base_test_files={"tests/unit/test_cursor.py": base_test},
                            head_test_files={"tests/unit/test_cursor.py": head_test},
                            red_test_proof=None,
                            green_commit_sha="1234abc",
                            regression_passed=True,
                        ).to_dict(),
                        id=policy.workflow_id_pattern + "-nored",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )

                # 2. Valid red proof, but regression fails with a secret in output -> stays draft PR + masked update in place
                red_reg = await asyncio.wait_for(
                    env.client.execute_workflow(
                        ftf.FunctionTargetedFixWorkflow.run,
                        ftf.TargetedFixAttempt(
                            card_key="PLT-373",
                            repository="COPUR/chief-orchestrator",
                            branch="feat/plt_373-fix",
                            target_module="src/orchestrator/cursor.py",
                            target_symbol="validate_cursor",
                            allowed_helpers=(),
                            base_production_files={"src/orchestrator/cursor.py": base_src},
                            head_production_files={"src/orchestrator/cursor.py": head_src},
                            base_test_files={"tests/unit/test_cursor.py": base_test},
                            head_test_files={"tests/unit/test_cursor.py": head_test},
                            red_test_proof=ftf.RedTestProof(
                                new_test_name="test_cursor_blank",
                                failed_against_base=True,
                                red_commit_sha="aaa1111",
                            ),
                            green_commit_sha="bbb2222",
                            regression_passed=False,
                            failing_checks=(f"regression-suite (token={synthetic_token})",),
                        ).to_dict(),
                        id=policy.workflow_id_pattern,
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                return no_red, red_reg

    no_red_res, red_reg_res = asyncio.run(_run_temporal())
    assert no_red_res["ok"] is False
    assert any("MISSING_RED_FIRST_PROOF" in v for v in no_red_res["violations"])
    pr_num = no_red_res["pr_number"]
    assert pr_num is not None
    assert gh.prs[pr_num]["draft"] is True

    assert red_reg_res["ok"] is False
    assert red_reg_res["action"] == "red_verification_draft_pr"
    assert gh.prs[pr_num]["draft"] is True
    # Updatable marker kept exactly 1 comment on PR and 1 on Kaneo card, with secret masked
    assert len(gh.prs[pr_num]["comments"]) == 1
    assert len(kaneo.comments["PLT-373"]) == 1
    assert synthetic_token not in gh.prs[pr_num]["comments"][0]["body"]
    assert synthetic_token not in kaneo.comments["PLT-373"][0]["body"]
    assert "[REDACTED]" in kaneo.comments["PLT-373"][0]["body"]

    # Modifying an existing test function is also rejected fail-closed
    edited_existing_res = engine.execute_targeted_fix(
        ftf.TargetedFixAttempt(
            card_key="PLT-374",
            repository="COPUR/chief-orchestrator",
            branch="feat/plt_374-fix",
            target_module="src/orchestrator/cursor.py",
            target_symbol="validate_cursor",
            allowed_helpers=(),
            base_production_files={"src/orchestrator/cursor.py": base_src},
            head_production_files={"src/orchestrator/cursor.py": head_src},
            base_test_files={"tests/unit/test_cursor.py": "def test_old():\n    assert 1 == 1\n"},
            head_test_files={
                "tests/unit/test_cursor.py": "def test_old():\n    assert 2 == 2\n\ndef test_new():\n    assert True\n"
            },
            red_test_proof=ftf.RedTestProof(
                new_test_name="test_new",
                failed_against_base=True,
                red_commit_sha="ccc3333",
            ),
            green_commit_sha="ddd4444",
            regression_passed=True,
        )
    )
    assert edited_existing_res.ok is False
    assert any("EXISTING_TEST_MODIFIED_FORBIDDEN" in v for v in edited_existing_res.violations)


def test_negative_fail_closed_disabled_policy_budget_caps_tampered_audit_and_markdown_anonymity(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, function_targeted_fix as ftf

    disabled = ftf.TargetedFixPolicy.from_env(
        config.function_targeted_fix_env({"CHIEF_TARGETED_FIX_ENABLED": "false"})
    )
    eng_dis = ftf.FunctionTargetedFixEngine(
        policy=disabled,
        github=ftf.InMemoryTargetedFixPrAdapter(),
        kaneo=ftf.InMemoryTargetedFixCardAdapter(),
        audit_log_path=tmp_path / "audit_dis.jsonl",
    )
    sample = ftf.TargetedFixAttempt(
        card_key="PLT-375",
        repository="COPUR/chief-orchestrator",
        branch="feat/plt_375-fix",
        target_module="src/orchestrator/x.py",
        target_symbol="fn",
        allowed_helpers=(),
        base_production_files={"src/orchestrator/x.py": "def fn():\n    return 1\n"},
        head_production_files={"src/orchestrator/x.py": "def fn():\n    return 2\n"},
        base_test_files={"tests/test_x.py": ""},
        head_test_files={"tests/test_x.py": "def test_fn():\n    assert True\n"},
        red_test_proof=ftf.RedTestProof("test_fn", True, "a1"),
        green_commit_sha="b2",
        regression_passed=True,
    )
    res_dis = eng_dis.execute_targeted_fix(sample)
    assert res_dis.ok is False and "TARGETED_FIX_DISABLED_FAIL_CLOSED" in res_dis.violations

    enabled = ftf.TargetedFixPolicy.from_env(config.function_targeted_fix_env({}))
    eng_ok = ftf.FunctionTargetedFixEngine(
        policy=enabled,
        github=ftf.InMemoryTargetedFixPrAdapter(),
        kaneo=ftf.InMemoryTargetedFixCardAdapter(),
        audit_log_path=tmp_path / "audit_ok.jsonl",
    )
    # Exceeding helper allowlist cap or token/model call cap fails closed
    over_budget = ftf.TargetedFixAttempt(
        card_key="PLT-375",
        repository="COPUR/chief-orchestrator",
        branch="feat/plt_375-fix",
        target_module="src/orchestrator/x.py",
        target_symbol="fn",
        allowed_helpers=("h1", "h2", "h3", "h4"),
        base_production_files={"src/orchestrator/x.py": "def fn():\n    return 1\n"},
        head_production_files={"src/orchestrator/x.py": "def fn():\n    return 2\n"},
        base_test_files={"tests/test_x.py": ""},
        head_test_files={"tests/test_x.py": "def test_fn():\n    assert True\n"},
        red_test_proof=ftf.RedTestProof("test_fn", True, "a1"),
        green_commit_sha="b2",
        regression_passed=True,
        model_calls_used=5,
        tokens_used=99999,
    )
    res_bud = eng_ok.execute_targeted_fix(over_budget)
    assert res_bud.ok is False
    assert any("HELPER_ALLOWLIST_CAP_EXCEEDED" in v for v in res_bud.violations)
    assert any("MODEL_BUDGET_EXCEEDED" in v for v in res_bud.violations)

    # Tampered audit chain detected
    bad_audit = tmp_path / "audit_ok.jsonl"
    bad_audit.write_text(
        json.dumps({"action": "forged", "prev_hash": "0" * 64, "entry_hash": "bad"}) + "\n",
        encoding="utf-8",
    )
    assert any("AUDIT_ENTRY_HASH_MISMATCH" in e for e in eng_ok.verify_audit_chain())

    # Canonical adoption dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-217 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert ftf.validate_targeted_fix_markdown(doc_text) == []
    assert ftf.validate_targeted_fix_markdown("# Incomplete\n") != []
    assert any("anonymity" in e for e in ftf.validate_targeted_fix_markdown(doc_text + "\nleak@gmail.com\n"))
