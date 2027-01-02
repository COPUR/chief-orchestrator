from __future__ import annotations

import ast
import copy
import json
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from orchestrator import vm_dispatch as vm
from orchestrator.conversation_rotation import MAX_SUMMARY_CHARS, RotationError, RotationService, build_summary
from orchestrator.conversation_rotation_adapters import FileConversations, PgHandoffStore
from test_agy_dispatch_effort_flag_and_stale_conversation import calls, env  # noqa: F401


class MemoryStore:
    def __init__(self):
        self.rows = {}
        self.fail = False

    def load(self, family):
        return copy.deepcopy(self.rows.get(family))

    def save(self, h):
        if self.fail:
            raise RuntimeError("database unavailable")
        self.rows[h.family] = copy.deepcopy(h)

    def delivered(self, family, new_conversation):
        self.rows[family].delivered = True
        self.rows[family].new_conversation = new_conversation


def setup(tmp_path, state=None, brain=None):
    state = state or tmp_path / "state"
    brain = brain or tmp_path / "brain"
    state.mkdir(parents=True, exist_ok=True)
    files = FileConversations(state, brain)
    store = MemoryStore()
    return files, store, RotationService(files, store, limit=100_000)


def conversation(files, family, cid, size):
    (files.state_dir / f"{family}.conversation").write_text(cid)
    p = files.brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"type": "USER_INPUT", "content": "Order for X chief: read /orders/backlog-opf-opf_1.md and execute it. Your isolated Git workspace is /ws (branch feat/opf_1)."},
        {"type": "PLANNER_RESPONSE", "input_tokens": 100, "cache_read_tokens": size - 100, "output_tokens": 0,
         "content": "Implementation started.", "tool_calls": [
             {"name": "write_file", "args": {"Path": json.dumps("src/feature.py"), "Content": "large content"}},
             {"name": "update_steps", "args": {"steps": json.dumps([{"status": "done", "title": "Write tests"}, {"status": "pending", "title": "Push branch"}])}},
         ]},
        {"type": "USER_INPUT", "content": "ORDERS v2\nCard: OPF-10\nFamily: OPF\nRepository: example/product\n"},
        {"type": "PLANNER_RESPONSE", "input_tokens": 100, "cache_read_tokens": size - 100, "output_tokens": 0,
         "tool_calls": [{"name": "finish", "args": {"status": '"done"', "summary": '"Finished OPF-10"'}}]},
    ]
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))


@pytest.mark.parametrize("family", ["PLT", "PLT-BA", "OPF", "CBDC", "DEN", "LEND", "CON", "MSF", "ORCH", "XBF", "SMD", "AOUI", "ELMS", "BDAT-BA", "GATE-A"])
def test_every_family_rotates_oversized_context_and_keeps_work(tmp_path, family):
    files, store, svc = setup(tmp_path)
    conversation(files, family, "old", 350_000)
    plan = svc.prepare(family, conversation_id="old", card_key="OPF-1", workflow_id="wf", run_id="run")
    assert plan.fresh and plan.conversation_id is None
    assert plan.context_tokens == 350_000
    assert files.current(family) == ""
    h = store.rows[family]
    assert h.workflow_id == "wf" and h.run_id == "run" and not h.delivered
    assert plan.summary.splitlines()[1].endswith("backlog-opf-opf_1.md")
    assert "feat/opf_1" in plan.summary
    assert "Push branch" in plan.summary and "src/feature.py" in plan.summary
    assert "large content" not in plan.summary
    assert (files.brain_dir / "old").is_dir()


def test_small_conversation_and_no_conversation_are_unchanged(tmp_path):
    files, store, svc = setup(tmp_path)
    assert not svc.prepare("PLT").fresh
    conversation(files, "PLT", "small", 100_000)
    plan = svc.prepare("PLT")
    assert not plan.fresh and files.current("PLT") == "small"
    assert not store.rows


def test_database_failure_keeps_previous_conversation(tmp_path):
    files, store, svc = setup(tmp_path)
    conversation(files, "PLT", "old", 200_000)
    store.fail = True
    with pytest.raises(RotationError):
        svc.prepare("PLT")
    assert files.current("PLT") == "old"


def test_pending_handoff_survives_crash_and_new_conversation_is_reused(tmp_path):
    files, store, svc = setup(tmp_path)
    conversation(files, "OPF", "old", 200_000)
    first = svc.prepare("OPF")
    retry = svc.prepare("OPF")
    assert retry.fresh and retry.summary == first.summary
    conversation(files, "OPF", "new", 28_000)
    assert not svc.prepare("OPF").fresh
    assert store.rows["OPF"].delivered
    assert store.rows["OPF"].new_conversation == "new"
    # An explicit request cannot resume the oversized old conversation.
    assert svc.prepare("OPF", conversation_id="old").fresh


def test_manually_moved_conversation_still_delivers_summary_once(tmp_path):
    files, store, svc = setup(tmp_path)
    conversation(files, "CBDC", "old", 300_000)
    p = files.state_dir / "CBDC.conversation"
    backup = files.state_dir / "CBDC.conversation.bloated-context-20261231"
    p.rename(backup)
    plan = svc.prepare("CBDC")
    assert plan.fresh and plan.old_conversation == "old" and backup.exists()
    conversation(files, "CBDC", "new", 28_000)
    svc.complete("CBDC", plan, "new")
    assert not svc.prepare("CBDC").fresh
    p.unlink()
    assert not svc.prepare("CBDC").fresh


def test_summary_is_bounded():
    rows = []
    for i in range(100):
        rows += [
            {"type": "USER_INPUT", "content": f"Card: X-{i}\nRepository: example/product"},
            {"type": "PLANNER_RESPONSE", "content": "word " * 2000},
        ]
    assert len(build_summary(rows, card_key="X-1")) <= MAX_SUMMARY_CHARS


def test_domain_has_no_infrastructure_imports():
    tree = ast.parse((ROOT / "src/orchestrator/conversation_rotation.py").read_text())
    imports = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imports.update(a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            imports.add((n.module or "").split(".")[0])
    assert imports <= {"__future__", "json", "re", "dataclasses", "typing"}


def test_postgres_adapter_roundtrip_and_schema():
    class DB:
        schema = "agent_economics"

        def __init__(self):
            self.calls = []
            self.data = None

        def _psql(self, sql, variables=None):
            self.calls.append((sql, variables))
            if sql.startswith("SELECT"):
                return json.dumps(self.data) if self.data else ""
            v = variables or {}
            if sql.startswith("INSERT"):
                self.data = dict(family=v["family"], old_conversation=v["old"], context_tokens=int(v["size"]),
                                 summary=v["summary"], delivered=False, new_conversation="",
                                 workflow_id=v["wf"], run_id=v["run"])
            elif sql.startswith("UPDATE"):
                self.data.update(delivered=True, new_conversation=v["new"])
            return ""

    from orchestrator.conversation_rotation import Handoff

    db = DB()
    store = PgHandoffStore(db)
    assert store.load("PLT") is None
    h = Handoff("PLT", "old", 200000, "line one\nquote ' two", workflow_id="wf")
    store.save(h)
    assert store.load("PLT") == h
    store.delivered("PLT", "new")
    assert store.load("PLT").new_conversation == "new"
    assert all("quote ' two" not in sql for sql, _ in db.calls)
    assert "chief_conversation_handoffs" in (ROOT / "deploy/vm/agent-economics/conversation_rotation.sql").read_text()


def test_dispatcher_starts_fresh_with_handoff(env, tmp_path):
    home = pathlib.Path(env["env"]["HOME"])
    state = env["state"]
    files, store, svc = setup(tmp_path, state=state, brain=home / ".gemini/antigravity-cli/brain")
    conversation(files, "OPF", "old", 250_000)
    plan = svc.prepare("OPF", card_key="OPF-1")
    # Even if the old pointer reappears, a rotation forces a fresh conversation.
    (state / "OPF.conversation").write_text("old")
    e = dict(env["env"])
    e.update(AGY_EFFORT="low", AGY_MODEL="gemini-4-carbon-low", CHIEF_ROTATION_FRESH="1",
             CHIEF_ROTATED_CONVERSATION="old", CHIEF_HANDOFF_SUMMARY=plan.summary)
    p = subprocess.run(["bash", str(env["script"]), "OPF", str(env["order"]), "old"],
                       env=e, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    args = calls(env)[-1]
    assert "--conversation" not in args
    prompt = args[args.index("-p") + 1]
    assert "Handoff from the previous conversation" in prompt
    assert "\n\nHandoff from the previous conversation" in prompt
    assert "Push branch" in prompt
    assert args[args.index("--model") + 1] == "gemini-4-carbon-low"
    assert (state / "OPF.conversation").read_text() == "fresh-conversation"


def test_rotation_dispatcher_refuses_unsupported_custom_script(tmp_path):
    old = tmp_path / "agy_dispatch.sh"
    old.write_text("#!/bin/bash\n# ISOLATED_AGY_DISPATCH_V1\n")
    old.chmod(0o755)
    with pytest.raises(vm.VmDispatchError):
        vm.ensure_rotation_dispatch_command([str(old), "OPF", "order.md"])
    bundled = ROOT / "deploy/vm/agy_dispatch.sh"
    assert vm.ensure_rotation_dispatch_command([str(bundled), "OPF", "order.md"])[0] == str(bundled)



@pytest.mark.parametrize("db_fails", [False, True])
def test_dispatch_activity_rotates_and_records_handoff(tmp_path, monkeypatch, db_fails):
    from orchestrator import conversation_rotation_adapters as adapters
    from orchestrator import session_watchdog
    from test_vm_dispatch import _base_cfg, _write_result

    files, store, svc = setup(tmp_path)
    conversation(files, "DEN", "old", 300_000)
    store.fail = db_fails
    cfg = _base_cfg(tmp_path)
    order = tmp_path / "order.md"
    order.write_text("ORDERS v2\nCard: OPF-1\n")
    result = _write_result(tmp_path / "results", "result.json", {
        "family": "DEN", "order": str(order), "exit_code": 0,
        "conversation_id": "new", "status": "ok", "result": {"summary": "done"},
    })
    launched = []

    def monitored(cmd, **kwargs):
        launched.append((cmd, kwargs.get("env") or {}))
        return subprocess.CompletedProcess(cmd, 0, stdout=str(result) + "\n", stderr=""), None

    monkeypatch.setattr(adapters, "production_service", lambda *a, **k: svc)
    monkeypatch.setattr(session_watchdog, "run_monitored", monitored)
    # Fail the test if anything tries to launch a real process through the default runner.
    def forbidden(*a, **k):
        raise AssertionError("unexpected process launch")
    monkeypatch.setattr(vm, "_default_runner", forbidden)
    monkeypatch.setattr(vm, "_ORIGINAL_DEFAULT_RUNNER", forbidden)

    from orchestrator import model_routing, quota_budget, agent_economics_ledger, order_debt_floor
    decision = dict(tier="T1", effort="low", model="gemini-4-carbon-low", concrete_model="gemini-4-carbon-low",
                    thinking_mode="off", thinking_budget=0, quota_band="RED")
    monkeypatch.setattr(model_routing, "validate_routing_decision", lambda d: dict(d))
    monkeypatch.setattr(model_routing, "resolve_adapter_model", lambda model, effort: "gemini-4-carbon-low")
    monkeypatch.setattr(model_routing, "build_routing_memo", lambda d: dict(d))
    monkeypatch.setattr(order_debt_floor, "preserve_order_debt_floor", lambda d, path: d)
    monkeypatch.setattr(agent_economics_ledger, "complete_live_routing", lambda d, evidence=None: d)
    monkeypatch.setattr(agent_economics_ledger, "order_debt_evidence", lambda path: {})
    monkeypatch.setattr(agent_economics_ledger, "record_dispatch_routing", lambda *a, **k: None)
    monkeypatch.setattr(quota_budget, "evaluate_admission", lambda *a, **k: {"admit": True})

    def dispatch():
        return vm.dispatch_vm_chief_order(
            cfg=cfg, family="DEN", order_path=str(order), card_key="OPF-1",
            attempt_key="rotation-test", conversation_id="old", routing_decision=decision,
            kaneo_poster=lambda *a, **k: {"ok": True},
        )

    if db_fails:
        with pytest.raises(vm.VmDispatchError, match="conversation rotation failed"):
            dispatch()
        assert not launched and files.current("DEN") == "old"
    else:
        out = dispatch()
        assert len(launched) == 1
        cmd, e = launched[0]
        assert len(cmd) == 3
        assert e["CHIEF_ROTATION_FRESH"] == "1"
        assert "Push branch" in e["CHIEF_HANDOFF_SUMMARY"]
        assert out["conversation_rotation"]["previous_conversation_id"] == "old"
        assert store.rows["DEN"].delivered
