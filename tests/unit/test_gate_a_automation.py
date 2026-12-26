"""TDD tests for PLT-169 / UC-PLT-65: Automated Gate A + Provider-Agnostic Role Adapters."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator.gate_a_adapters import (
    SubprocessProviderAdapter,
    _default_subprocess_runner,
    build_adapter_registry_from_config,
)
from orchestrator.gate_a_automation import (
    AdapterRegistry,
    CardDraft,
    GateAAutomationWorkflow,
    GateAChecklistInput,
    HumanDecisionItem,
    RepoRegistry,
    RoleModelConfig,
    RolesConfig,
    StaleCardCandidate,
    StubProviderAdapter,
    build_workflow_id,
    check_separation_of_duties,
    format_turkish_human_decision_message,
    load_roles_config_from_yaml,
    order_drafting_topological,
    reconcile_stale_card,
    run_gate_a_activity,
    send_daily_human_decision_telegram,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FEATURE_FILES = [
    "98_gate_a_checklist_automation.feature",
    "100_dependency_ordered_drafting.feature",
    "101_repo_registry_lint.feature",
    "102_stale_card_reconcile.feature",
    "103_daily_human_decision_telegram.feature",
    "104_provider_agnostic_role_adapters.feature",
]


class TestGateAFeaturesAndStaticScan(TestCase):
    def test_all_6_gherkin_files_and_24_scenarios_exist(self) -> None:
        base = REPO_ROOT / "tests/acceptance/features/plt"
        total = 0
        for name in FEATURE_FILES:
            text = (base / name).read_text(encoding="utf-8")
            count = len(re.findall(r"^\s*Scenario(?: Outline)?:", text, flags=re.M))
            self.assertEqual(count, 4, f"{name} must have 4 scenarios")
            total += count
        self.assertEqual(total, 24)

    def test_zero_hardcoded_model_or_provider_names_in_gate_a_module(self) -> None:
        src = (REPO_ROOT / "src/orchestrator/gate_a_automation.py").read_text(encoding="utf-8").lower()
        forbidden = ["gemini", "gpt-", "claude", "grok", "openai", "anthropic", "xai"]
        found = [tok for tok in forbidden if tok in src]
        self.assertEqual(found, [], f"Hard-coded model/provider tokens found: {found}")

    def test_workflow_id_pattern(self) -> None:
        wf_id = build_workflow_id("gate-a-checklist-automation", "run-gate-a")
        self.assertEqual(
            wf_id,
            "/plt/gate-a-automation/automated-gate-a-governance/mvp-1/gate-a-checklist-automation/v01/run-gate-a",
        )


class TestRolesAndSeparationOfDuties(TestCase):
    def test_load_roles_from_orchestrator_yaml(self) -> None:
        roles = load_roles_config_from_yaml(REPO_ROOT / "config/orchestrator.yaml")
        self.assertIsInstance(roles.drafter, RoleModelConfig)
        self.assertIsInstance(roles.gate_a_checker, RoleModelConfig)
        self.assertIsInstance(roles.subagent_worker, RoleModelConfig)
        self.assertIsNone(check_separation_of_duties(roles))

    def test_separation_of_duties_violation_same_provider_and_model(self) -> None:
        roles = RolesConfig(
            drafter=RoleModelConfig(provider="prov-a", model="model-x", effort="low"),
            gate_a_checker=RoleModelConfig(provider="prov-a", model="model-x", effort="high"),
            subagent_worker=RoleModelConfig(provider="prov-b", model="model-y", effort="medium"),
        )
        self.assertEqual(check_separation_of_duties(roles), "separation_of_duties_violation")

    def test_separation_of_duties_allows_same_effort_when_model_differs(self) -> None:
        roles = RolesConfig(
            drafter=RoleModelConfig(provider="prov-a", model="model-1", effort="high"),
            gate_a_checker=RoleModelConfig(provider="prov-a", model="model-2", effort="high"),
            subagent_worker=RoleModelConfig(provider="prov-b", model="model-3", effort="medium"),
        )
        self.assertIsNone(check_separation_of_duties(roles))


class TestDependencyOrderingAndRepoRegistry(TestCase):
    def test_topological_order_deferred_and_cycle(self) -> None:
        res = order_drafting_topological(
            cards={"B": ["A"], "C": ["B"], "D": ["E"]},
            done_keys={"A"},
        )
        self.assertEqual(res["ready_order"], ["B", "C"])
        self.assertEqual(res["deferred"], {"D": ["E"]})

        with self.assertRaises(ValueError) as ctx:
            order_drafting_topological(cards={"X": ["Y"], "Y": ["X"]}, done_keys=set())
        self.assertIn("cycle", str(ctx.exception).lower())

    def test_repo_registry_canonical_and_config_and_fail_closed(self) -> None:
        reg = RepoRegistry.from_orchestrator_yaml(REPO_ROOT / "config/orchestrator.yaml")
        self.assertTrue(reg.validate("LP-10", "LP", "COPUR/LoanPayment_POC")[0])
        self.assertTrue(reg.validate("ELMS-5", "ELMS", "COPUR/enhanced-loan-management")[0])
        self.assertTrue(reg.validate("CBDC-2", "CBDC", "COPUR/enterprise-loan-management-system")[0])
        self.assertTrue(reg.validate("OPF-9", "OPF", "COPUR/OPF_Agentive_Platform_V4")[0])
        self.assertTrue(reg.validate("PLT-169", "PLT", "COPUR/chief-orchestrator")[0])
        self.assertTrue(reg.validate("CON-1", "CON", "COPUR/EV_PnC_Consent_decision")[0])

        ok, reason = reg.validate("LP-10", "LP", "COPUR/enhanced-loan-management")
        self.assertFalse(ok)
        self.assertIn("COPUR/LoanPayment_POC", reason)

        ok_unk, reason_unk = reg.validate("ZZZ-1", "ZZZ", "COPUR/anything")
        self.assertFalse(ok_unk)
        self.assertIn("unknown", reason_unk.lower())


class TestStaleCardReconcileAndDailyTelegram(TestCase):
    def test_reconcile_with_main_commit_or_closed_source_and_refuse_without_evidence(self) -> None:
        comments: list[tuple[str, str]] = []
        r1 = reconcile_stale_card(
            StaleCardCandidate(card_key="PLT-50", on_main=True, evidence_ref="https://github.com/COPUR/chief-orchestrator/commit/abc123"),
            kaneo_comment=lambda k, c: comments.append((k, c)),
        )
        self.assertEqual(r1["action"], "closed")
        self.assertEqual(len(comments), 1)

        r2 = reconcile_stale_card(
            StaleCardCandidate(card_key="PLT-51", source_closed=True, evidence_ref="github#12"),
            kaneo_comment=lambda k, c: comments.append((k, c)),
        )
        self.assertEqual(r2["action"], "closed")
        self.assertEqual(len(comments), 2)

        r3 = reconcile_stale_card(
            StaleCardCandidate(card_key="PLT-52", on_main=True, evidence_ref=""),
            kaneo_comment=lambda k, c: comments.append((k, c)),
        )
        self.assertEqual(r3["action"], "kept_open")
        self.assertEqual(r3["reason"], "missing_verifiable_evidence")

    def test_daily_turkish_telegram_once_per_day_human_only(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "tg_state.json"
            env_path = Path(tmp) / "telegram.env"
            env_path.write_text("TELEGRAM_BOT_TOKEN=stub-tok\nTELEGRAM_CHAT_ID=12345\n", encoding="utf-8")

            items = [
                HumanDecisionItem(card_key="PLT-12", title="PO/hukuk onayi", requires_human_decision=True),
                HumanDecisionItem(card_key="PLT-169", title="Gate A otomatik", requires_human_decision=False),
            ]
            msg = format_turkish_human_decision_message(items)
            self.assertIn("PLT-12", msg)
            self.assertNotIn("PLT-169", msg)

            sent: list[tuple[str, str, str]] = []
            res1 = send_daily_human_decision_telegram(
                items=items,
                today="2026-12-25",
                state_path=state_path,
                env_path=env_path,
                sender=lambda tok, cid, text: sent.append((tok, cid, text)),
            )
            self.assertTrue(res1["sent"])
            self.assertEqual(len(sent), 1)

            # Second call same day must be suppressed
            res2 = send_daily_human_decision_telegram(
                items=items,
                today="2026-12-25",
                state_path=state_path,
                env_path=env_path,
                sender=lambda tok, cid, text: sent.append((tok, cid, text)),
            )
            self.assertFalse(res2["sent"])
            self.assertEqual(res2["reason"], "already_sent_today")

            # Empty human-decision list skips send
            res3 = send_daily_human_decision_telegram(
                items=[HumanDecisionItem(card_key="PLT-169", title="Auto", requires_human_decision=False)],
                today="2026-12-26",
                state_path=state_path,
                env_path=env_path,
                sender=lambda tok, cid, text: sent.append((tok, cid, text)),
            )
            self.assertFalse(res3["sent"])
            self.assertEqual(res3["reason"], "no_human_decision_items")


class TestGateAWorkflowTemporal(IsolatedAsyncioTestCase):
    async def test_gate_a_stub_swap_pass_subagent_retry_fail_and_sod(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            approvals_path = Path(tmp) / "order-approvals.json"
            report_path = Path(tmp) / "ali-report.jsonl"
            feature_path = Path(tmp) / "98_test.feature"
            feature_path.write_text("Feature: Test\n", encoding="utf-8")

            roles = RolesConfig(
                drafter=RoleModelConfig(provider="stub", model="drafter-v1", effort="medium"),
                gate_a_checker=RoleModelConfig(provider="stub", model="checker-v1", effort="high"),
                subagent_worker=RoleModelConfig(provider="stub", model="worker-v1", effort="medium"),
            )
            from orchestrator.gate_a_automation import clear_gate_a_runtime_hooks, set_gate_a_runtime_hooks

            registry = AdapterRegistry()
            registry.register("stub", StubProviderAdapter())
            clear_gate_a_runtime_hooks()
            set_gate_a_runtime_hooks(registry=registry)
            self.addCleanup(clear_gate_a_runtime_hooks)

            async with await WorkflowEnvironment.start_time_skipping() as env:
                async with Worker(
                    env.client,
                    task_queue="chief-plt",
                    workflows=[GateAAutomationWorkflow],
                    activities=[run_gate_a_activity],
                ):
                    # 1. Direct pass with stub adapter swap -> writes order-approvals.json
                    draft_ok = CardDraft(
                        card_key="PLT-169",
                        family="PLT",
                        target_repo="COPUR/chief-orchestrator",
                        order_sha256="a" * 64,
                        feature_path=str(feature_path),
                        aidlc_required=True,
                        aidlc_evidence_present=True,
                        dependencies=["PLT-162"],
                        done_dependencies=["PLT-162"],
                        mapping_chain_complete=True,
                    )
                    res_pass = await env.client.execute_workflow(
                        GateAAutomationWorkflow.run,
                        GateAChecklistInput(
                            draft=draft_ok,
                            roles=roles,
                            approvals_path=str(approvals_path),
                            report_path=str(report_path),
                            max_retries=2,
                        ),
                        id=build_workflow_id("provider-agnostic-role-adapters", "stub-swap"),
                        task_queue="chief-plt",
                    )
                    self.assertEqual(res_pass["status"], "APPROVED")
                    approvals = json.loads(approvals_path.read_text(encoding="utf-8"))
                    self.assertEqual(approvals["PLT-169"]["approved_by"], "orchestrator-gate-a")
                    self.assertEqual(approvals["PLT-169"]["order_sha256"], "a" * 64)

                    # 2. Missing feature -> subagent_worker fixes on retry -> APPROVED
                    missing_feature = Path(tmp) / "generated.feature"
                    draft_gap = CardDraft(
                        card_key="PLT-170",
                        family="PLT",
                        target_repo="COPUR/chief-orchestrator",
                        order_sha256="b" * 64,
                        feature_path=str(missing_feature),
                        aidlc_required=False,
                        aidlc_evidence_present=False,
                        dependencies=[],
                        done_dependencies=[],
                        mapping_chain_complete=True,
                    )
                    res_retry = await env.client.execute_workflow(
                        GateAAutomationWorkflow.run,
                        GateAChecklistInput(
                            draft=draft_gap,
                            roles=roles,
                            approvals_path=str(approvals_path),
                            report_path=str(report_path),
                            max_retries=2,
                        ),
                        id=build_workflow_id("gate-a-checklist-automation", "retry-fix"),
                        task_queue="chief-plt",
                    )
                    self.assertEqual(res_retry["status"], "APPROVED")
                    self.assertTrue(missing_feature.exists())

                    # 3. Unresolvable dependency gap -> BLOCKED, no approval
                    draft_blocked = CardDraft(
                        card_key="PLT-171",
                        family="PLT",
                        target_repo="COPUR/chief-orchestrator",
                        order_sha256="c" * 64,
                        feature_path=str(feature_path),
                        aidlc_required=False,
                        aidlc_evidence_present=False,
                        dependencies=["PLT-999"],
                        done_dependencies=[],
                        mapping_chain_complete=True,
                    )
                    res_blocked = await env.client.execute_workflow(
                        GateAAutomationWorkflow.run,
                        GateAChecklistInput(
                            draft=draft_blocked,
                            roles=roles,
                            approvals_path=str(approvals_path),
                            report_path=str(report_path),
                            max_retries=1,
                        ),
                        id=build_workflow_id("gate-a-checklist-automation", "blocked"),
                        task_queue="chief-plt",
                    )
                    self.assertEqual(res_blocked["status"], "BLOCKED")
                    approvals_after = json.loads(approvals_path.read_text(encoding="utf-8"))
                    self.assertNotIn("PLT-171", approvals_after)

                    # 4. Separation of duties violation -> refused
                    bad_roles = RolesConfig(
                        drafter=RoleModelConfig(provider="stub", model="same-m", effort="low"),
                        gate_a_checker=RoleModelConfig(provider="stub", model="same-m", effort="high"),
                        subagent_worker=RoleModelConfig(provider="stub", model="worker-v1", effort="medium"),
                    )
                    res_sod = await env.client.execute_workflow(
                        GateAAutomationWorkflow.run,
                        GateAChecklistInput(
                            draft=draft_ok,
                            roles=bad_roles,
                            approvals_path=str(approvals_path),
                            report_path=str(report_path),
                            max_retries=1,
                        ),
                        id=build_workflow_id("gate-a-checklist-automation", "sod-violation"),
                        task_queue="chief-plt",
                    )
                    self.assertEqual(res_sod["status"], "REFUSED")
                    self.assertEqual(res_sod["reason"], "separation_of_duties_violation")


class TestSubprocessProviderAdapter(TestCase):
    def test_adapter_registry_and_subprocess_paths(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "ok.feature"
            fp.write_text("Feature: OK\n", encoding="utf-8")
            draft = CardDraft("PLT-169", "PLT", "COPUR/chief-orchestrator", "a" * 64, str(fp), False, False, [], [], True)
            role = RoleModelConfig("agy", "m1", "high")

            reg = build_adapter_registry_from_config(
                {"gate_a": {"allow_stub": True, "providers": {"agy": {"command": ["agy", "--model", "{model}"]}}}},
                runner=lambda cmd, prompt, t: (0, '{"gaps": ["extra_gap"]}', ""),
            )
            self.assertEqual(reg.resolve("agy").run_checklist(role, draft), ["extra_gap"])
            with self.assertRaises(KeyError):
                reg.resolve("unknown-prov")

            timeout_ad = SubprocessProviderAdapter(command_template=["cli", "{model}"], runner=lambda c, p, t: (124, "", "timeout"))
            self.assertIn("provider_timeout", timeout_ad.run_checklist(role, draft))

            err_ad = SubprocessProviderAdapter(command_template=["cli", "{model}"], runner=lambda c, p, t: (2, "", "err"))
            self.assertIn("provider_exit_2", err_ad.run_checklist(role, draft))

            bad_shape = SubprocessProviderAdapter(command_template=["cli", "{model}"], runner=lambda c, p, t: (0, '{"gaps": "not-list"}', ""))
            self.assertIn("provider_invalid_json", bad_shape.run_checklist(role, draft))

            rem_ok = SubprocessProviderAdapter(command_template=["cli", "{model}"], runner=lambda c, p, t: (0, '{"fixed": true}', ""))
            self.assertTrue(rem_ok.remediate_gap(role, draft, "missing_gherkin_feature"))
            rem_fail = SubprocessProviderAdapter(command_template=["cli", "{model}"], runner=lambda c, p, t: (1, "", "err"))
            self.assertFalse(rem_fail.remediate_gap(role, draft, "missing_gherkin_feature"))
            rem_bad = SubprocessProviderAdapter(command_template=["cli", "{model}"], runner=lambda c, p, t: (0, "not-json", ""))
            self.assertFalse(rem_bad.remediate_gap(role, draft, "missing_gherkin_feature"))

            # Real subprocess runner with python3 -c (shell=False)
            rc, out, _ = _default_subprocess_runner(["python3", "-c", "print('ok')"], "", 5)
            self.assertEqual(rc, 0)
            self.assertEqual(out.strip(), "ok")
            rc_to, _, _ = _default_subprocess_runner(["python3", "-c", "import time; time.sleep(2)"], "", 1)
            self.assertEqual(rc_to, 124)

    def test_gate_a_worker_scan_edge_cases(self) -> None:
        import tempfile
        from orchestrator.gate_a_worker import compute_draft_sha256, scan_intake_folder_once

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            self.assertEqual(scan_intake_folder_once(t / "missing", t / "a.json", starter=lambda *_: None), [])
            orders = t / "orders"
            orders.mkdir()
            (orders / "plt-1.card.md").write_text("card", encoding="utf-8")
            (orders / "._mac.md").write_text("mac", encoding="utf-8")
            d1 = orders / "plt-1.md"
            d1.write_text("order 1", encoding="utf-8")
            approvals = t / "approvals.json"
            approvals.write_text(json.dumps({"PLT-1": {"order_sha256": compute_draft_sha256(d1)}}), encoding="utf-8")
            self.assertEqual(scan_intake_folder_once(orders, approvals, starter=lambda *_: None), [])
            approvals.write_text("{corrupt", encoding="utf-8")
            started: list[str] = []
            scan_intake_folder_once(orders, approvals, starter=lambda wf_id, _: started.append(wf_id))
            self.assertEqual(len(started), 1)

    def test_gate_a_worker_default_kaneo_helpers(self) -> None:
        import io
        import tempfile
        from unittest.mock import patch
        from orchestrator.gate_a_worker import _default_kaneo_comment, _load_kaneo_api_key

        with tempfile.TemporaryDirectory() as tmp:
            env_f = Path(tmp) / "kaneo.env"
            env_f.write_text("KANEO_API_KEY=from-file-key\n", encoding="utf-8")
            self.assertEqual(_load_kaneo_api_key({"kaneo_env_file": str(env_f)}), "from-file-key")
            self.assertEqual(_load_kaneo_api_key({"kaneo_api_key": "direct-key"}), "direct-key")
            self.assertEqual(_load_kaneo_api_key({"kaneo_env_file": str(Path(tmp) / "none")}), "")

            class _FakeResp:
                def __init__(self, payload: bytes) -> None:
                    self._buf = io.BytesIO(payload)
                def read(self) -> bytes:
                    return self._buf.read()
                def __enter__(self) -> "_FakeResp":
                    return self
                def __exit__(self, *a: object) -> None:
                    pass

            calls: list[str] = []
            def _fake_urlopen(req: object, timeout: int = 15) -> _FakeResp:
                url = getattr(req, "full_url", "")
                calls.append(url)
                if "/tasks" in url:
                    return _FakeResp(b'[{"id": "task-plt-900", "number": 900}]')
                return _FakeResp(b'{"id": "c1"}')

            with patch("orchestrator.config.gate_a_runtime_env", return_value={
                "kaneo_api_url": "http://127.0.0.1:5173",
                "kaneo_api_key": "k-1",
                "kaneo_env_file": "",
                "config_path": "",
            }):
                with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                    _default_kaneo_comment("PLT-900", "Gate A approved")
            self.assertEqual(len(calls), 2)

            # Test real /api/task/tasks/<projectId> resolution via kaneo.expected_owners + redaction filter
            import logging
            from orchestrator.gate_a_worker import _RedactingFilter, _resolve_kaneo_task_id, redact_log_text
            cfg_f = Path(tmp) / "cfg.yaml"
            cfg_f.write_text("kaneo:\n  expected_owners:\n    pid-1:\n      project: PLT\n", encoding="utf-8")

            def _fake_cols(req: object, timeout: int = 15) -> _FakeResp:
                return _FakeResp(b'{"data": {"columns": [{"tasks": [{"id": "tid-900", "number": 900}]}]}}')

            with patch("urllib.request.urlopen", side_effect=_fake_cols):
                self.assertEqual(_resolve_kaneo_task_id("http://127.0.0.1:5173", "k", "PLT-900", str(cfg_f)), "tid-900")

            # Multi-page lookup (found on page 4) and miss failure
            def _fake_paginated(req: object, timeout: int = 15) -> _FakeResp:
                url = getattr(req, "full_url", "")
                if "page=4" in url:
                    return _FakeResp(b'{"data": {"columns": [{"tasks": [{"id": "tid-169", "number": 169}]}]}, "pagination": {"page": 4, "totalPages": 4}}')
                return _FakeResp(b'{"data": {"columns": [{"tasks": [{"id": "tid-1", "number": 1}]}]}, "pagination": {"page": 1, "totalPages": 4}}')

            with patch("urllib.request.urlopen", side_effect=_fake_paginated):
                self.assertEqual(_resolve_kaneo_task_id("http://127.0.0.1:5173", "k", "PLT-169", str(cfg_f)), "tid-169")
                with self.assertRaises(RuntimeError):
                    _resolve_kaneo_task_id("http://127.0.0.1:5173", "k", "PLT-9999", str(cfg_f))
            rec = logging.LogRecord("t", logging.INFO, "", 1, "err in /opt/a/b", (), None)
            self.assertTrue(_RedactingFilter().filter(rec))
            self.assertNotIn("/opt/a/b", rec.msg)
            self.assertNotIn("/etc/secret/path", redact_log_text("bad /etc/secret/path"))

            from orchestrator.gate_a_worker import _RedactingFormatter, _redacting_excepthook, _redacting_thread_excepthook
            fmt = _RedactingFormatter("%(message)s")
            self.assertNotIn("/opt/x/y", fmt.format(logging.LogRecord("t", logging.ERROR, "", 1, "boom /opt/x/y", (), None)))
            buf = io.StringIO()
            with patch("sys.stderr", buf):
                _redacting_excepthook(RuntimeError, RuntimeError("fail /opt/x/y"), None)
            self.assertNotIn("/opt/x/y", buf.getvalue())


class TestGateARetryPolicyTemporal(IsolatedAsyncioTestCase):
    async def test_transient_error_stops_at_max_attempts_and_permanent_errors_never_retry(self) -> None:
        import tempfile
        import urllib.error
        from temporalio.client import WorkflowFailureError
        from orchestrator.gate_a_automation import (
            GATE_A_ACTIVITY_RETRY_POLICY,
            clear_gate_a_runtime_hooks,
            set_gate_a_runtime_hooks,
        )

        self.assertEqual(GATE_A_ACTIVITY_RETRY_POLICY.maximum_attempts, 3)
        self.assertIn("PermissionError", GATE_A_ACTIVITY_RETRY_POLICY.non_retryable_error_types or [])
        self.assertIn("KaneoAuthError", GATE_A_ACTIVITY_RETRY_POLICY.non_retryable_error_types or [])

        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "ok.feature"
            fp.write_text("Feature: OK\n", encoding="utf-8")
            roles = RolesConfig(
                drafter=RoleModelConfig("stub", "d1", "medium"),
                gate_a_checker=RoleModelConfig("stub", "c1", "high"),
                subagent_worker=RoleModelConfig("stub", "w1", "medium"),
            )
            draft = CardDraft("PLT-169", "PLT", "COPUR/chief-orchestrator", "a" * 64, str(fp), False, False, [], [], True)

            async with await WorkflowEnvironment.start_time_skipping() as env:
                async with Worker(
                    env.client,
                    task_queue="gate-a-retry-test",
                    workflows=[GateAAutomationWorkflow],
                    activities=[run_gate_a_activity],
                ):
                    # (a) Transient RuntimeError retries up to maximum_attempts (3) then fails workflow
                    transient_attempts = 0
                    def _transient_writer(*_a: object) -> None:
                        nonlocal transient_attempts
                        transient_attempts += 1
                        raise RuntimeError("transient glitch")

                    clear_gate_a_runtime_hooks()
                    set_gate_a_runtime_hooks(registry=AdapterRegistry(allow_stub=True), approval_writer=_transient_writer)
                    try:
                        with self.assertRaises(WorkflowFailureError):
                            await env.client.execute_workflow(
                                GateAAutomationWorkflow.run,
                                GateAChecklistInput(draft, roles, str(Path(tmp) / "a.json"), "", 1),
                                id="wf-transient-retry",
                                task_queue="gate-a-retry-test",
                            )
                        self.assertEqual(transient_attempts, 3)

                        # (b) PermissionError is non-retryable (attempts == 1) and posts Kaneo comment once
                        perm_attempts = 0
                        comments: list[str] = []
                        def _perm_writer(*_a: object) -> None:
                            nonlocal perm_attempts
                            perm_attempts += 1
                            raise PermissionError("root-only file")

                        set_gate_a_runtime_hooks(approval_writer=_perm_writer, kaneo_comment=lambda k, c: comments.append(c))
                        with self.assertRaises(WorkflowFailureError):
                            await env.client.execute_workflow(
                                GateAAutomationWorkflow.run,
                                GateAChecklistInput(draft, roles, str(Path(tmp) / "a.json"), "", 1),
                                id="wf-perm-nonretry",
                                task_queue="gate-a-retry-test",
                            )
                        self.assertEqual(perm_attempts, 1)
                        self.assertEqual(len(comments), 1)

                        # (c) Kaneo HTTP 401/403 is non-retryable (attempts == 1)
                        auth_attempts = 0
                        def _auth_writer(*_a: object) -> None:
                            nonlocal auth_attempts
                            auth_attempts += 1
                            raise urllib.error.HTTPError("http://127.0.0.1", 401, "Unauthorized", {}, None)

                        set_gate_a_runtime_hooks(approval_writer=_auth_writer)
                        with self.assertRaises(WorkflowFailureError):
                            await env.client.execute_workflow(
                                GateAAutomationWorkflow.run,
                                GateAChecklistInput(draft, roles, str(Path(tmp) / "a.json"), "", 1),
                                id="wf-401-nonretry",
                                task_queue="gate-a-retry-test",
                            )
                        self.assertEqual(auth_attempts, 1)
                    finally:
                        clear_gate_a_runtime_hooks()


class TestGateAGracefulShutdown(TestCase):
    def test_systemd_unit_defines_stop_timeout_and_kill_mode(self) -> None:
        unit = (REPO_ROOT / "deploy/vm/chief-orch-worker@gate-a.service").read_text(encoding="utf-8")
        self.assertIn("TimeoutStopSec=", unit)
        self.assertIn("KillMode=mixed", unit)
        self.assertIn("KillSignal=SIGTERM", unit)

    def test_worker_exits_zero_promptly_on_sigterm(self) -> None:
        import os
        import signal
        import subprocess
        import sys
        import tempfile
        import time
        import yaml

        loop = asyncio.new_event_loop()
        env = loop.run_until_complete(WorkflowEnvironment.start_local(namespace="agentops"))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                t = Path(tmp)
                intake = t / "intake"
                intake.mkdir()
                cfg = t / "cfg.yaml"
                cfg.write_text(
                    yaml.safe_dump({
                        "temporal": {"target": env.client.service_client.config.target_host, "namespace": "agentops"},
                        "gate_a": {
                            "allow_stub": True,
                            "roles": {
                                "drafter": {"provider": "stub", "model": "d1", "effort": "medium"},
                                "gate_a_checker": {"provider": "stub", "model": "c1", "effort": "high"},
                                "subagent_worker": {"provider": "stub", "model": "w1", "effort": "high"},
                            },
                        },
                    }),
                    encoding="utf-8",
                )
                envp = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"), CHIEF_CONFIG=str(cfg), GATE_A_INTAKE_DIR=str(intake), GATE_A_APPROVALS_PATH=str(t / "a.json"))
                proc = subprocess.Popen([sys.executable, "-m", "orchestrator.gate_a_worker"], cwd=str(REPO_ROOT), env=envp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                time.sleep(2)
                self.assertIsNone(proc.poll())
                proc.send_signal(signal.SIGTERM)
                rc = proc.wait(timeout=15)
                self.assertEqual(rc, 0)
        finally:
            loop.run_until_complete(env.shutdown())
            loop.close()
