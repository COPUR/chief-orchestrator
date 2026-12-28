"""Unit tests for PLT-244 reactive exception-handler agent (CI coverage >= 85%)."""

from __future__ import annotations

import asyncio
import sys

import pytest

from orchestrator import config as C, exception_handler as EH


def test_exception_handler_env_and_classification(tmp_path):
    cfg = C.exception_handler_env(
        {
            "EXCEPTION_HANDLER_STATE_DIR": str(tmp_path),
            "EXCEPTION_HANDLER_FAMILY_REPOS": "DEN=COPUR/custom-den",
        }
    )
    assert cfg["schedule_id"] == "exception-handler-15m"
    assert cfg["interval_s"] == 900
    assert cfg["overlap_policy"] == "SKIP"
    assert cfg["family_repos"]["DEN"] == "COPUR/custom-den"

    assert EH.classify_event({"task_queue": "stub-1", "message": "boom"}) == "test-pollution"
    assert EH.classify_event({"message": "HTTP 429 Retry-After: 5"}) == "transient"
    assert EH.classify_event({"message": "No space left on device"}) == "infra/resource"
    assert EH.classify_event({"message": "UnparseableCardIdError"}) == "input/spec defect"
    assert EH.classify_event({"message": "KeyError: foo"}) == "code defect"


def test_pre_provider_ok_path_and_subprocess_ok_path():
    called = {"n": 0}
    res = EH.run_with_pre_provider_card_check(
        card_key="PLT-244",
        card_exists=lambda ck: True,
        provider_fn=lambda: called.__setitem__("n", called["n"] + 1) or "done",
    )
    assert res["status"] == "ok" and res["model_calls"] == 1 and called["n"] == 1

    out = asyncio.run(
        EH.run_subprocess_with_heartbeat(
            [sys.executable, "-c", "print('ok')"],
            timeout_s=5.0,
            heartbeat_interval_s=0.5,
        )
    )
    assert out["returncode"] == 0 and "ok" in out["stdout"]

    assert EH.decide_rework_escalation(gate_failed=False, input_spec_sound=True, current_role="std")["action"] == "none"
    with pytest.raises(ValueError):
        EH.mark_signature_fixed(EH.ErrorRegistry(tmp_path := __import__("pathlib").Path("/tmp/unused")), tmp_path, signature="s", regression_test_id="", test_passed=False)


def test_exception_handler_unit_coverage_for_ci_bundle(tmp_path, monkeypatch):
    monkeypatch.setenv("EXCEPTION_HANDLER_STATE_DIR", str(tmp_path))

    class _FakeGH:
        def __init__(self):
            self.opened = []
            self.comments = []

        def find_open_issue(self, repo, sig):
            return None

        def create_issue(self, repo, title, body, labels, sig):
            ref = f"{repo}#1"
            self.opened.append((repo, title, body, labels, sig))
            return ref

        def comment_issue(self, ref, body):
            self.comments.append((ref, body))

    gh = _FakeGH()
    reg = EH.ErrorRegistry(tmp_path / "r.json")
    wm = EH.WatermarkStore(tmp_path / "w.json")
    r1 = EH.analyze_window(
        window_id="w1",
        events=[{"family": "PLT", "error_type": "KeyError", "message": "missing x", "site": "a.py", "ts": "2026-12-28T06:00Z"}],
        registry=reg,
        watermark=wm,
        github_adapter=gh,
    )
    assert r1["issues_opened"] == 1
    assert EH.analyze_window(window_id="w1", events=[], registry=reg, watermark=wm, github_adapter=gh)["skipped_duplicate_window"] is True
    r2 = EH.analyze_window(
        window_id="w2",
        events=[{"family": "PLT", "error_type": "KeyError", "message": "missing x", "site": "a.py", "ts": "2026-12-28T06:15Z"}],
        registry=reg,
        watermark=wm,
        github_adapter=gh,
    )
    assert r2["issues_updated"] == 1
    # Reload persisted registry + watermark
    reg2 = EH.ErrorRegistry(tmp_path / "r.json")
    wm2 = EH.WatermarkStore(tmp_path / "w.json")
    assert wm2.is_processed("w1") and reg2.get(r1["signatures"][0]["signature"])["count"] == 2

    # Activity entrypoint + Turkish summary + hygiene + fixed-error gate
    act_res = EH.exception_handler_analyze_tick({"window_id": "w3", "events": []})
    assert act_res["window_id"] == "w3"
    assert "Günlük İstisna Özeti" in EH.render_turkish_daily_summary(r1)
    assert "Gate A kontrolü" in EH.render_status_report_hygiene(
        journal_lines=["WARN low disk", "ERROR failed"],
        active_processes=[{"name": "gate-a", "role": "gate_a_child"}, {"name": "worker", "role": "worker"}],
    )
    manifest = tmp_path / "fixed.json"
    assert EH.evaluate_fixed_error_gate(reg2, manifest)["ok"] is True
    sig = r1["signatures"][0]["signature"]
    EH.mark_signature_fixed(reg2, manifest, signature=sig, regression_test_id="t::1", test_passed=True)
    assert EH.evaluate_fixed_error_gate(reg2, manifest)["ok"] is True
    reg2.record(signature=sig, error_class="code defect", family="PLT", ts="2026-12-28T07:00Z", count=1)
    assert EH.evaluate_fixed_error_gate(reg2, manifest)["ok"] is False

    # Reconcile schedule + search attrs
    class _Adm:
        async def register_search_attributes(self, ns, attrs):
            pass

        async def create_schedule(self, sid, sched):
            pass

    rec = asyncio.run(EH.reconcile_exception_handler_resources(_Adm()))
    assert rec["schedule_id"] == "exception-handler-15m"

    # Pre-schedule invalid key
    with pytest.raises(EH.PreScheduleValidationError):
        EH.validate_card_key_pre_schedule("PLT-TBD")
