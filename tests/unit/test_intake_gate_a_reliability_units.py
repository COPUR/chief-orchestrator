"""TDD unit tests for PLT-254 (UC-PLT-137 / PLT-FS-88 / PLT-F187).

Covers all 3 reliability bugs offline with fakes/mocks:
1. Gate A worker fault isolation & quarantine (no 404 fallback on unknown project, no crash on WorkflowFailureError).
2. Logical card_key deduplication before drafting in intake/bridge.py.
3. Language-specific rules line (Java 25/BIAN/Spring only for Java repos, generic for Python/non-Java).
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any
from unittest.mock import MagicMock

import pytest

from orchestrator import gate_a_worker as GAW
from orchestrator.intake import bridge as IB


def test_bug1_unknown_project_raises_without_404_fallback_and_quarantines(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text("kaneo:\n  expected_owners:\n    proj-plt-1:\n      project: PLT\n", encoding="utf-8")

    # Must raise UnknownProjectError without making any HTTP call (no /api/project/AOUI/tasks 404)
    http_called = False

    def _boom(*a, **kw):
        nonlocal http_called
        http_called = True
        raise AssertionError("HTTP 404 fallback must not be called for unknown project")

    monkeypatch.setattr("urllib.request.urlopen", _boom)
    with pytest.raises(GAW.UnknownProjectError):
        GAW._resolve_kaneo_task_id("http://127.0.0.1:5173", "k", "AOUI-12", cfg_path=str(cfg))
    assert http_called is False

    # Isolate failing order in process_intake_once, quarantine against tight-loop retries, continue remaining
    intake_dir = tmp_path / "intake"
    intake_dir.mkdir()
    (intake_dir / "plt-260-aaa.md").write_text("ORDERS v2\nCard: PLT-260\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    (intake_dir / "plt-261-bbb.md").write_text("ORDERS v2\nCard: PLT-261\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")
    quarantine_file = tmp_path / "quarantine.json"

    started: list[str] = []

    class _FakeClient:
        async def execute_workflow(self, wf, arg, **kw):
            ck = arg.draft.card_key if hasattr(arg, "draft") else arg.get("card_key", "")
            started.append(ck)
            if ck == "PLT-260":
                raise RuntimeError("WorkflowFailureError: terminated")
            return MagicMock()

        async def start_workflow(self, wf, arg, **kw):
            return await self.execute_workflow(wf, arg, **kw)

    r1 = asyncio.run(
        GAW.process_intake_once(
            _FakeClient(),
            intake_dir=intake_dir,
            approvals_path=approvals,
            quarantine_path=quarantine_file,
        )
    )
    assert "PLT-260" in started and "PLT-261" in started
    assert r1["quarantined"] >= 1

    # Second poll must NOT retry quarantined PLT-260
    started.clear()
    asyncio.run(
        GAW.process_intake_once(
            _FakeClient(),
            intake_dir=intake_dir,
            approvals_path=approvals,
            quarantine_path=quarantine_file,
        )
    )
    assert "PLT-260" not in started


def test_bug2_bridge_dedupes_by_logical_card_key_before_drafting(tmp_path):
    approvals = tmp_path / "order-approvals.json"
    approvals.write_text(
        json.dumps(
            {
                "PLT-249": {"approved": True, "order_sha256": "aaa"},
                "deadbeef1234": {"approved": True, "card_key": "PLT-250", "order_sha256": "deadbeef1234"},
            }
        ),
        encoding="utf-8",
    )
    enqueued = {"PLT-251"}

    assert IB.card_has_existing_approval_or_active_order("PLT-249", approvals_path=approvals, active_card_keys=enqueued) is True
    assert IB.card_has_existing_approval_or_active_order("PLT-250", approvals_path=approvals, active_card_keys=enqueued) is True
    assert IB.card_has_existing_approval_or_active_order("PLT-251", approvals_path=approvals, active_card_keys=enqueued) is True
    assert IB.card_has_existing_approval_or_active_order("PLT-254", approvals_path=approvals, active_card_keys=enqueued) is False


def test_bug3_bridge_rules_line_is_language_specific_java_vs_non_java():
    py_line = IB.rules_line_for_repo("COPUR/chief-orchestrator")
    assert "Java 25" not in py_line
    assert "BIAN/Spring" not in py_line
    assert "coverage >= 85%" in py_line

    java_line = IB.rules_line_for_repo("COPUR/EV_PNC_payments", repo_language="java")
    assert "Java 25, BIAN/Spring transaction rules" in java_line


def test_poll_once_skips_drafter_when_approved_or_active_even_with_order_sha_key(tmp_path):
    approvals = tmp_path / "approvals.json"
    approvals.write_text(
        json.dumps({"deadbeef1234": {"approved": True, "card_key": "PLT-250", "order_sha256": "deadbeef1234"}}),
        encoding="utf-8",
    )
    dedupe = tmp_path / "enqueued.json"
    dedupe.write_text(json.dumps({"PLT-251:abc": {"card_key": "PLT-251"}}), encoding="utf-8")
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    drafter_calls: list[str] = []

    def _fake_drafter(prompt, order_path, timeout):
        drafter_calls.append(str(order_path))
        order_path.write_text("ORDERS v2\nCard: PLT-254\nUseCaseId: UC-1\nFeatureSetId: FS-1\nFeatureId: F-1\n", encoding="utf-8")
        return "ok"

    cfg = {
        "worker": {"queue": "chief-plt"},
        "intake": {"colocate_on": "chief-plt"},
        "kaneo": {"expected_owners": {"proj-plt-1": {"project": "PLT"}}},
        "repos": [{"slug": "plt", "repo": "COPUR/chief-orchestrator"}],
    }
    desc = "Repository: COPUR/chief-orchestrator\n## Use-case mapping\n- UseCaseId: UC-1\n- FeatureSetId: FS-1\n- FeatureId: F-1\n- Gherkin: plt/1.feature\n"
    cards = [
        {"card_key": "PLT-250", "id": "t1", "description": desc},
        {"card_key": "PLT-251", "id": "t2", "description": desc},
    ]
    res = IB.poll_once(
        cfg,
        kaneo_list_fn=lambda _p: cards,
        agy_runner=_fake_drafter,
        active_agy_fn=lambda: 0,
        signaller=lambda *a, **kw: None,
        approvals_file=approvals,
        dedupe_file=dedupe,
        failures_file=tmp_path / "fails.json",
        orders_dir=orders_dir,
    )
    assert res["polled"] is True
    assert drafter_calls == []
    actions = {r["card_key"]: r["action"] for r in res["results"]}
    assert actions["PLT-250"] == "skipped_already_approved_or_active"
    assert actions["PLT-251"] == "skipped_already_approved_or_active"


def test_draft_order_for_card_uses_rules_line_for_repo_inferred_by_repo(tmp_path):
    # Infer Java vs non-Java directly from repo name (no repo_language kwarg)
    assert "Java 25" in IB.rules_line_for_repo("COPUR/EV_PNC_payments")
    assert "Java 25" not in IB.rules_line_for_repo("COPUR/chief-orchestrator")

    mapping = {"UseCaseId": "UC-1", "FeatureSetId": "FS-1", "FeatureId": "F-1", "Gherkin": "plt/1.feature"}
    spec = {"chief": "chief-plt", "default_repo": "COPUR/chief-orchestrator"}

    def _writer_for(ck: str):
        def _w(_prompt, order_path, _timeout):
            order_path.write_text(f"ORDERS v2\nCard: {ck}\nUseCaseId: UC-1\nFeatureSetId: FS-1\nFeatureId: F-1\n", encoding="utf-8")
            return "ok"
        return _w

    dr_py = IB.draft_order_for_card(
        card={"card_key": "PLT-254", "description": "Repository: COPUR/chief-orchestrator\n"},
        family_spec=spec,
        mapping=mapping,
        orders_dir=tmp_path / "o1",
        failures_file=tmp_path / "f1.json",
        agy_runner=_writer_for("PLT-254"),
        active_agy_fn=lambda: 0,
    )
    py_text = pathlib.Path(dr_py["order_path"]).read_text(encoding="utf-8")
    assert "Java 25" not in py_text
    assert IB.GENERIC_RULES_LINE in py_text

    dr_java = IB.draft_order_for_card(
        card={"card_key": "PAY-10", "description": "Repository: COPUR/EV_PNC_payments\n"},
        family_spec={"chief": "chief-pay", "default_repo": "COPUR/EV_PNC_payments"},
        mapping=mapping,
        orders_dir=tmp_path / "o2",
        failures_file=tmp_path / "f2.json",
        agy_runner=_writer_for("PAY-10"),
        active_agy_fn=lambda: 0,
    )
    java_text = pathlib.Path(dr_java["order_path"]).read_text(encoding="utf-8")
    assert IB.JAVA_RULES_LINE in java_text


_ROLES_YAML = (
    "kaneo:\n  expected_owners:\n    proj-plt-1:\n      project: PLT\n"
    "gate_a:\n  roles:\n"
    "    drafter: {provider: p1, model: m1, effort: medium}\n"
    "    gate_a_checker: {provider: p2, model: m2, effort: high}\n"
    "    subagent_worker: {provider: p3, model: m3, effort: low}\n"
)


def test_expected_owners_slug_matching_and_parse_draft_fail_closed_quarantine(tmp_path):
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(_ROLES_YAML, encoding="utf-8")

    # _parse_draft_file must fail closed on PLT-0 and missing Card
    bad_zero = tmp_path / "bad_zero.md"
    bad_zero.write_text("ORDERS v2\nCard: PLT-0\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    with pytest.raises(GAW.UnparseableCardIdError):
        GAW._parse_draft_file(bad_zero, "a" * 64)

    bad_missing = tmp_path / "no_card_here.md"
    bad_missing.write_text("ORDERS v2\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    with pytest.raises(GAW.UnparseableCardIdError):
        GAW._parse_draft_file(bad_missing, "b" * 64)

    # process_intake_once matches expected_owners[id]["project"] slugs; quarantines AOUI & PLT-0 without workflow start
    intake_dir = tmp_path / "intake"
    intake_dir.mkdir()
    (intake_dir / "aoui-12.md").write_text("ORDERS v2\nCard: AOUI-12\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    (intake_dir / "plt-0.md").write_text("ORDERS v2\nCard: PLT-0\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    (intake_dir / "plt-262.md").write_text("ORDERS v2\nCard: PLT-262\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")
    qpath = tmp_path / "quarantine.json"

    executed: list[str] = []

    class _Client:
        async def execute_workflow(self, wf, arg, **kw):
            ck = arg.draft.card_key if hasattr(arg, "draft") else arg.get("card_key", "")
            executed.append(ck)
            return {"status": "approved"}

        async def start_workflow(self, wf, arg, **kw):
            return await self.execute_workflow(wf, arg, **kw)

    r1 = asyncio.run(
        GAW.process_intake_once(
            _Client(),
            intake_dir=intake_dir,
            approvals_path=approvals,
            config_path=cfg,
            quarantine_path=qpath,
            wait=True,
        )
    )
    assert executed == ["PLT-262"]
    assert r1["quarantined"] == 2
    assert len(json.loads(qpath.read_text(encoding="utf-8"))) == 2


def test_watch_intake_passes_quarantine_path_and_persists_across_polls(tmp_path):
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(_ROLES_YAML, encoding="utf-8")
    intake_dir = tmp_path / "intake"
    intake_dir.mkdir()
    (intake_dir / "aoui-99.md").write_text("ORDERS v2\nCard: AOUI-99\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")
    qpath = tmp_path / "quarantine.json"

    class _Client:
        async def execute_workflow(self, *a, **kw):
            raise AssertionError("must not start workflow for unknown project")

        async def start_workflow(self, *a, **kw):
            raise AssertionError("must not start workflow for unknown project")

    async def _run():
        stop = asyncio.Event()

        async def _stop_soon():
            await asyncio.sleep(0.05)
            stop.set()

        await asyncio.gather(
            GAW.watch_intake(
                _Client(),
                intake_dir=intake_dir,
                approvals_path=approvals,
                config_path=cfg,
                quarantine_path=qpath,
                poll_interval_s=0.01,
                stop_event=stop,
            ),
            _stop_soon(),
        )

    asyncio.run(_run())
    assert qpath.exists()
    qdata = json.loads(qpath.read_text(encoding="utf-8"))
    assert len(qdata) == 1
    assert "unknown_project:AOUI" in next(iter(qdata.values()))


def test_gate_a_worker_real_imports_execute_workflow_and_helpers_coverage(tmp_path, monkeypatch):
    # Real gate_a_automation and gate_a_adapters must be importable (no stubs)
    from orchestrator import gate_a_adapters, gate_a_automation

    assert GAW.GateAAutomationWorkflow is gate_a_automation.GateAAutomationWorkflow
    assert GAW.build_adapter_registry_from_config is gate_a_adapters.build_adapter_registry_from_config

    spec = GAW.build_gate_a_worker_spec()
    assert spec["task_queue"] == "gate-a"
    assert spec["max_concurrent_activities"] == 2

    # Redaction helpers
    assert "[REDACTED]" in GAW.redact_log_text("path /home/user/secret in Istanbul")
    rec = GAW.logging.LogRecord("t", GAW.logging.INFO, "f", 1, "/var/tmp/x", (), None)
    assert GAW._RedactingFilter().filter(rec) is True
    assert "[REDACTED]" in str(rec.msg)
    fmt = GAW._RedactingFormatter("%(message)s")
    assert "[REDACTED]" in fmt.format(rec)

    # _load_kaneo_api_key & compute_gate_a_activity_timeout_s
    assert GAW._load_kaneo_api_key({"kaneo_api_key": "k1"}) == "k1"
    env_f = tmp_path / "kaneo.env"
    env_f.write_text('KANEO_API_KEY="k2"\n', encoding="utf-8")
    assert GAW._load_kaneo_api_key({"kaneo_env_file": str(env_f)}) == "k2"
    assert GAW.compute_gate_a_activity_timeout_s({"gate_a": {"providers": {"p": {"timeout_s": 180}}}}) == 180

    # _resolve_kaneo_task_id happy path & not found
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text("kaneo:\n  expected_owners:\n    proj-plt-1:\n      project: PLT\n", encoding="utf-8")

    class _Resp:
        def __init__(self, body: bytes):
            self._b = body

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=15: _Resp(json.dumps({"data": {"columns": [{"tasks": [{"number": 42, "id": "task-42"}]}]}, "pagination": {"totalPages": 1}}).encode()),
    )
    assert GAW._resolve_kaneo_task_id("http://127.0.0.1:5173", "k", "PLT-42", cfg_path=str(cfg)) == "task-42"
    with pytest.raises(GAW.KaneoCardNotFoundError):
        GAW._resolve_kaneo_task_id("http://127.0.0.1:5173", "k", "PLT-999", cfg_path=str(cfg))

    # _make_cmd_writer & scan_intake_folder_once
    app_p = tmp_path / "app.json"
    app_p.write_text("{}", encoding="utf-8")
    called_cmd: list[list[str]] = []
    monkeypatch.setattr("subprocess.run", lambda cmd, **kw: called_cmd.append(cmd))
    GAW._make_cmd_writer(["echo"])(app_p, "PLT-1", "a" * 64)
    assert called_cmd and called_cmd[0][0] == "echo"

    idir = tmp_path / "scan"
    idir.mkdir()
    (idir / "plt-1.md").write_text("ORDERS v2\nCard: PLT-1\n", encoding="utf-8")
    (idir / "plt-1.card.md").write_text("ignore", encoding="utf-8")
    seen: list[str] = []
    started = GAW.scan_intake_folder_once(idir, app_p, starter=lambda sha, p: seen.append(sha))
    assert len(started) == 1 and len(seen) == 1
    assert GAW.scan_intake_folder_once(tmp_path / "missing_dir", app_p, starter=lambda s, p: None) == []

    # _approved_shas, _load_quarantine error handling, _default_kaneo_comment, build_gate_a_worker, wait=False, WorkflowAlreadyStartedError
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    assert GAW._approved_shas(bad_json) == set()
    assert GAW._load_quarantine(bad_json) == {}

    monkeypatch.setattr(GAW._cfg_mod, "gate_a_runtime_env", lambda: {"kaneo_api_url": "http://127.0.0.1:5173", "kaneo_api_key": "k", "config_path": str(cfg)}, raising=False)
    GAW._default_kaneo_comment("PLT-42", "ok /home/x")

    class _WClient:
        async def start_workflow(self, wf, arg, **kw):
            raise GAW.WorkflowAlreadyStartedError("id", "run")

    r_wait_false = asyncio.run(
        GAW.process_intake_once(
            _WClient(),
            intake_dir=idir,
            approvals_path=app_p,
            quarantine_path=tmp_path / "q2.json",
            wait=False,
        )
    )
    assert r_wait_false["results"][0]["status"] == "already_started"

    # _parse_draft_file non-order returns None; numbered filename without ^Card: fails closed (no filename fallback)
    non_order = tmp_path / "readme.md"
    non_order.write_text("just notes\n", encoding="utf-8")
    assert GAW._parse_draft_file(non_order, "c" * 64) is None

    fn_no_card = tmp_path / "plt-254-abcdef123456.md"
    fn_no_card.write_text("ORDERS v2\nFamily: PLT\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    with pytest.raises(GAW.UnparseableCardIdError):
        GAW._parse_draft_file(fn_no_card, "d" * 64)

    fn_with_card = tmp_path / "plt-254-abcdef999999.md"
    fn_with_card.write_text("ORDERS v2\nCard: PLT-254\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    parsed_ok = GAW._parse_draft_file(fn_with_card, "e" * 64)
    assert parsed_ok is not None and parsed_ok.card_key == "PLT-254"


def test_quarantine_unwritable_dir_survives_without_crash_and_uses_runtime_state_dir(tmp_path, monkeypatch, caplog):
    # Unwritable quarantine path must log redacted warning and never crash
    ro_dir = tmp_path / "ro_approvals"
    ro_dir.mkdir()
    q_ro = ro_dir / "gate-a-quarantine.json"

    def _deny_write(self, *a, **kw):
        raise PermissionError("Permission denied: /var/lib/approvals/gate-a-quarantine.json")

    monkeypatch.setattr(pathlib.Path, "write_text", _deny_write)
    with caplog.at_level("WARNING"):
        GAW._save_quarantine(q_ro, {"sha1": "unknown_project:AOUI"})
    assert any("quarantine" in r.message.lower() for r in caplog.records)
    assert all("/var/lib/approvals" not in r.message for r in caplog.records)

    # Default quarantine path must NOT be inside approvals_path.parent (which may be read-only)
    default_q = GAW.default_quarantine_path(tmp_path / "ro_approvals" / "order-approvals.json")
    assert default_q.parent != (tmp_path / "ro_approvals")
