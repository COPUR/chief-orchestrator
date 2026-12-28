"""Locked journey test for PLT-244 (UC-PLT-127 / PLT-FS-78 / PLT-F177).

Drives real schedule/search-attribute bootstrap, real analyzer workflow (Temporal time-skipping),
durable error registry, fixed-error regression gate, pre-schedule/pre-provider guards, async heartbeat
subprocess helper, mocked GitHub App issue filer, Turkish daily summary, and status-report hygiene.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import pathlib
import sys

import pytest
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/187_learning_exception_handler.feature"


def test_feature_187_parses_all_eleven_scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 11


def test_schedule_and_search_attributes_register_before_first_tick():
    from orchestrator import exception_handler as EH, worker as W

    assert EH.ExceptionHandlerWorkflow in W.WORKFLOWS
    assert EH.exception_handler_analyze_tick in W.ACTS

    events: list[tuple[str, object]] = []

    class _FakeAdmin:
        async def register_search_attributes(self, namespace: str, attrs: dict[str, str]) -> None:
            events.append(("search_attrs", (namespace, dict(attrs))))

        async def create_schedule(self, schedule_id: str, spec: object) -> None:
            events.append(("schedule", (schedule_id, spec)))

    res = asyncio.run(EH.reconcile_exception_handler_resources(_FakeAdmin()))
    assert events[0][0] == "search_attrs"
    assert events[1][0] == "schedule"
    assert set(res["search_attributes"].keys()) == {"ExceptionSignature", "ExceptionClass", "IncidentIssue"}
    assert res["schedule_id"] == "exception-handler-15m"
    assert res["namespace"] == "agentops"
    assert res["interval_s"] == 900
    assert res["overlap_policy"] == "SKIP"


def test_idempotent_window_dedupe_recurrence_linking_and_anonymised_family_issues(tmp_path):
    from orchestrator import exception_handler as EH

    opened: list[dict] = []
    comments: list[dict] = []
    owner_notifications: list[str] = []

    class _FakeGitHubApp:
        def find_open_issue(self, repo: str, signature: str) -> str | None:
            if repo == "COPUR/daily-ev-news-agent" and "trivy" in signature.lower():
                return f"{repo}#412"
            for it in opened:
                if it["repo"] == repo and it["signature"] == signature:
                    return it["ref"]
            return None

        def create_issue(self, repo: str, title: str, body: str, labels: list[str], signature: str) -> str:
            ref = f"{repo}#{100 + len(opened) + 1}"
            opened.append({"repo": repo, "title": title, "body": body, "labels": list(labels), "signature": signature, "ref": ref})
            return ref

        def comment_issue(self, issue_ref: str, body: str) -> None:
            comments.append({"ref": issue_ref, "body": body})

    gh = _FakeGitHubApp()
    registry = EH.ErrorRegistry(tmp_path / "error-registry.json")
    watermark = EH.WatermarkStore(tmp_path / "watermark.json")
    repo_map = {"PLT": "COPUR/chief-orchestrator", "DEN": "COPUR/daily-ev-news-agent"}

    # Window 1: 5 disk-full events across logs+quarantine, 4 DEN trivy events (already open #412),
    # 1 DEN code defect, 1 PLT code defect, 4 transient Retry-After, 12 test-pollution events
    w1_events = (
        [{"source": "journal", "family": "PLT", "error_type": "OSError", "message": "\x1b[31mNo space left on device /var/lib/data host=10.0.0.5:7233 wf=run-123\x1b[0m", "site": "worker.py", "ts": "2026-12-28T06:01Z"}] * 5
        + [{"source": "temporal", "family": "DEN", "error_type": "RuntimeError", "message": "trivy db missing in cache", "site": "security.py", "ts": "2026-12-28T06:02Z"}] * 4
        + [{"source": "temporal", "family": "DEN", "error_type": "TypeError", "message": "NoneType has no attribute split at /opt/app/den.py", "site": "den.py", "ts": "2026-12-28T06:03Z"}]
        + [{"source": "temporal", "family": "PLT", "error_type": "KeyError", "message": "missing key config_map on 127.0.0.1:8765", "site": "gate.py", "ts": "2026-12-28T06:04Z"}]
        + [{"source": "temporal", "family": "DEN", "error_type": "RateLimitError", "message": "HTTP 429 Retry-After: 30", "site": "sbom.py", "ts": "2026-12-28T06:05Z"}] * 4
        + [{"source": "temporal", "family": "PLT", "task_queue": "it-den-abc", "error_type": "RuntimeError", "message": "stub test boom", "site": "test.py", "ts": "2026-12-28T06:06Z"}] * 12
    )

    r1 = EH.analyze_window(
        window_id="2026-12-28T06:00Z..2026-12-28T06:15Z",
        events=w1_events,
        registry=registry,
        watermark=watermark,
        github_adapter=gh,
        family_repos=repo_map,
    )
    assert r1["skipped_duplicate_window"] is False
    # Opened exactly 3 new issues: 1 disk-full (not 5!), 1 DEN code defect, 1 PLT code defect (0 for transient, 0 for test-pollution, 0 for already-open trivy)
    assert len(opened) == 3
    assert len(comments) == 1 and comments[0]["ref"] == "COPUR/daily-ev-news-agent#412"
    assert r1["by_class"]["transient"] == 4
    assert r1["by_class"]["test-pollution"] == 12
    assert r1["owner_notifications"] == 0 and owner_notifications == []

    # Check family repo routing, labels, customer-readable sections, governance, and strict anonymity
    by_repo = {it["repo"]: it for it in opened}
    assert "COPUR/daily-ev-news-agent" in by_repo
    assert "COPUR/chief-orchestrator" in by_repo
    for it in opened:
        assert "exception-proposal" in it["labels"]
        assert any(lbl.startswith("family:") for lbl in it["labels"])
        body = it["body"]
        for sec in ("Problem summary", "Evidence", "Classification", "Proposed fix", "Acceptance criteria"):
            assert sec in body
        assert "pending Engineering Lead approval" in body
        for forbidden in ("/var/lib", "/opt/app", "10.0.0.5", "127.0.0.1:8765", "7233", "run-123"):
            assert forbidden not in body

    # Re-running the EXACT same window is strictly idempotent
    r1_dup = EH.analyze_window(
        window_id="2026-12-28T06:00Z..2026-12-28T06:15Z",
        events=w1_events,
        registry=registry,
        watermark=watermark,
        github_adapter=gh,
        family_repos=repo_map,
    )
    assert r1_dup["skipped_duplicate_window"] is True
    assert len(opened) == 3
    assert len(comments) == 1

    # Window 2: 3 more occurrences of the same disk-full signature -> 1 comment with total count 8, 0 new issues
    w2_events = [{"source": "quarantine", "family": "PLT", "error_type": "OSError", "message": "No space left on device /tmp/other", "site": "worker.py", "ts": "2026-12-28T06:20Z"}] * 3
    r2 = EH.analyze_window(
        window_id="2026-12-28T06:15Z..2026-12-28T06:30Z",
        events=w2_events,
        registry=registry,
        watermark=watermark,
        github_adapter=gh,
        family_repos=repo_map,
    )
    assert len(opened) == 3
    assert len(comments) == 2
    assert "8" in comments[-1]["body"]
    assert r2["issues_updated"] == 1

    # Turkish daily summary + status report hygiene
    summary_tr = EH.render_turkish_daily_summary(r1)
    assert "Özet" in summary_tr or "Sınıf" in summary_tr or "sorun" in summary_tr.lower()
    assert "/var/lib" not in summary_tr

    clean_report = EH.render_status_report_hygiene(
        journal_lines=["\x1b[33mWARN\x1b[0m disk pressure high", "\x1b[31mERROR\x1b[0m connection refused"],
        active_processes=[{"name": "gate-a-provider", "role": "gate_a_child"}],
    )
    assert "\x1b[" not in clean_report
    assert "Gate A kontrolü" in clean_report
    assert "kart okunamadı" not in clean_report


def test_rework_escalation_fixed_regression_gate_guards_and_async_heartbeat(tmp_path):
    from orchestrator import exception_handler as EH

    # Rework escalation: sound spec -> stronger role; input/spec defect -> refine spec first
    esc_cap = EH.decide_rework_escalation(gate_failed=True, input_spec_sound=True, current_role="standard-implementer")
    assert esc_cap["action"] == "escalate_role" and esc_cap["next_role"] != "standard-implementer"
    esc_spec = EH.decide_rework_escalation(gate_failed=True, input_spec_sound=False, current_role="standard-implementer")
    assert esc_spec["action"] == "refine_spec_first"

    # Fixed-error regression gate turns red on recurrence
    reg = EH.ErrorRegistry(tmp_path / "reg.json")
    manifest = tmp_path / "fixed-errors.json"
    sig = EH.compute_signature("KeyError", "missing key foo", "gate.py")
    reg.record(signature=sig, error_class="code defect", family="PLT", ts="2026-12-28T06:00Z", count=1)
    EH.mark_signature_fixed(reg, manifest, signature=sig, regression_test_id="tests/unit/test_x.py::test_sig", test_passed=True)
    assert EH.evaluate_fixed_error_gate(reg, manifest)["ok"] is True
    # Recurrence turns gate red
    reg.record(signature=sig, error_class="code defect", family="PLT", ts="2026-12-28T06:30Z", count=1)
    gate = EH.evaluate_fixed_error_gate(reg, manifest)
    assert gate["ok"] is False and sig in gate["regressed_signatures"]

    # Pre-schedule guard (PLT-0 rejected) & pre-provider card check (PLT-9999 quarantined with 0 model calls)
    with pytest.raises(EH.PreScheduleValidationError):
        EH.validate_card_key_pre_schedule("PLT-0")

    provider_calls = {"n": 0}
    res_missing = EH.run_with_pre_provider_card_check(
        card_key="PLT-9999",
        card_exists=lambda ck: False,
        provider_fn=lambda: provider_calls.__setitem__("n", provider_calls["n"] + 1),
    )
    assert res_missing["status"] == "quarantined" and res_missing["attempts"] == 1
    assert provider_calls["n"] == 0

    # Async heartbeat subprocess helper: sends heartbeats and kills child on timeout
    beats: list[str] = []
    with pytest.raises(TimeoutError):
        asyncio.run(
            EH.run_subprocess_with_heartbeat(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                timeout_s=0.35,
                heartbeat_interval_s=0.1,
                heartbeat_fn=lambda msg: beats.append(msg),
            )
        )
    assert len(beats) >= 1


def test_temporal_exception_handler_workflow_time_skipping(tmp_path, monkeypatch):
    from orchestrator import exception_handler as EH

    monkeypatch.setattr(EH.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setenv("EXCEPTION_HANDLER_STATE_DIR", str(tmp_path))

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            async with Worker(
                env.client,
                task_queue="exc-handler-test",
                workflows=[EH.ExceptionHandlerWorkflow],
                activities=[EH.exception_handler_analyze_tick],
                activity_executor=ex,
            ):
                res = await env.client.execute_workflow(
                    EH.ExceptionHandlerWorkflow.run,
                    {"window_id": "2026-12-28T07:00Z..2026-12-28T07:15Z", "events": []},
                    id="exception-handler-tick-20261228-0700",
                    task_queue="exc-handler-test",
                )
                assert res["window_id"] == "2026-12-28T07:00Z..2026-12-28T07:15Z"
                assert res["owner_notifications"] == 0

    asyncio.run(_run())
