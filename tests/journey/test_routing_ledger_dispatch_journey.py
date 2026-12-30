"""Journey: a real ChiefWorkflow dispatch persists the routing record to the Postgres ledger and writes
Temporal search attributes + memo BEFORE agy starts; a ledger failure refuses the dispatch (fail closed)
and records debt without stalling the family.

Uses a local Temporal dev server (isolated, never agentops) and a throwaway Postgres schema.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import pathlib
import subprocess
import uuid

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker


def _order(tmp_path: pathlib.Path, card: str) -> pathlib.Path:
    p = tmp_path / f"{card.lower()}.md"
    p.write_text(f"ORDERS v2\nCard: {card}\nFamily: PLT\nCapabilityTier: high\nEffort: high\n", encoding="utf-8")
    return p


def _cfg(tmp_path: pathlib.Path) -> dict:
    (tmp_path / "locks").mkdir(exist_ok=True)
    return {
        "vm_dispatch": {
            "enabled": True,
            "families": ["PLT"],
            "hold_dir": str(tmp_path / "locks"),
            "state_file": str(tmp_path / "idem.json"),
            "command": ["/bin/true", "{family}", "{order}"],
        },
        "locks": {"enabled": False},
    }


async def _register(client) -> None:
    from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest
    from temporalio.api.enums.v1 import IndexedValueType as T

    await client.operator_service.add_search_attributes(
        AddSearchAttributesRequest(
            namespace=client.namespace,
            search_attributes={
                "RoutingEffort": T.INDEXED_VALUE_TYPE_KEYWORD,
                "RoutingTier": T.INDEXED_VALUE_TYPE_TEXT,
                "RoutingModel": T.INDEXED_VALUE_TYPE_TEXT,
                "RoutingBand": T.INDEXED_VALUE_TYPE_TEXT,
                "RoutingThinking": T.INDEXED_VALUE_TYPE_KEYWORD_LIST,
                "Chief": T.INDEXED_VALUE_TYPE_KEYWORD,
                "CardKey": T.INDEXED_VALUE_TYPE_KEYWORD,
                "Program": T.INDEXED_VALUE_TYPE_KEYWORD,
            },
        )
    )


def test_journey_dispatch_writes_ledger_row_and_search_attributes_before_agy(tmp_path, monkeypatch):
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import vm_dispatch as VMD
    from orchestrator import workflows as WF

    schema = f"agent_economics_t{uuid.uuid4().hex[:8]}"
    admin = AEL.PgAgentEconomicsLedger(schema=schema, user=AEL.admin_user())
    admin.ensure_schema()
    admin.grant_writer(schema)
    ledger = AEL.PgAgentEconomicsLedger(schema=schema)
    ledger.admin = admin
    monkeypatch.setattr(AEL, "production_ledger", lambda: ledger)
    order = _order(tmp_path, "PLT-990")
    cfg = _cfg(tmp_path)
    observed: dict = {}

    def runner(cmd, timeout, env=None):
        observed["rows_when_agy_starts"] = len(ledger.read_all())
        observed["env_model"] = (env or {}).get("AGY_MODEL")
        rp = tmp_path / "res.json"
        rp.write_text(json.dumps({"family": "PLT", "order": str(order), "exit_code": 0, "conversation_id": "c", "status": "ok", "result": {}}))
        return subprocess.CompletedProcess(cmd, 0, stdout=str(rp), stderr="")

    @activity.defn(name="dispatch_vm_chief_order")
    def real_dispatch(cfg_, family, order_p, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        return VMD.dispatch_vm_chief_order(cfg_, family, order_p, card_key, attempt_key, conversation_id, task_id, capability_tier, runner=runner)

    async def _run():
        async with await WorkflowEnvironment.start_local() as env:
            await _register(env.client)
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue="journey-routing-ledger",
                workflows=[WF.ChiefWorkflow],
                activities=[real_dispatch, AEL.routing_record_dispatch, AEL.routing_record_refusal_debt],
                activity_executor=ex,
            ):
                h = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": cfg},
                    id="chief-PLT-journey",
                    task_queue="journey-routing-ledger",
                )
                await h.signal("enqueue", {"card_key": "PLT-990", "order_path": str(order), "attempt_key": "PLT-990:j1", "capability_tier": "high"})
                board = {}
                for _ in range(200):
                    board = await h.query("board")
                    if board["vm_dispatches"]:
                        break
                    await asyncio.sleep(0.1)
                assert board["vm_dispatches"], board
                desc = await h.describe()
                routing_q = await h.query("current_routing")
                hist = await h.fetch_history()
                await h.cancel()
                return desc, routing_q, hist

    try:
        desc, routing_q, hist = asyncio.run(_run())
        rows = ledger.read_all()
        assert observed.get("rows_when_agy_starts") == 1, observed
        assert len(rows) == 1
        row = rows[0]
        assert row["card_key"] == "PLT-990" and row["family"] == "PLT"
        assert row["effort"] == "high" and str(row["resolved_model"]).startswith("gemini-4-")
        assert row["workflow_id"] == "chief-PLT-journey" and row["backfilled"] is False
        sa = desc.search_attributes
        assert list(sa.get("RoutingEffort") or []) == ["high"], dict(sa)
        assert list(sa.get("RoutingTier") or []) == [row["tier"]]
        assert routing_q.get("effort") == "high"
        memo_events = [e for e in hist.events if e.HasField("workflow_properties_modified_event_attributes")]
        assert any(b"routing_decision" in e.SerializeToString() for e in hist.events), "memo routing_decision missing"
        # search attributes upsert must precede the dispatch activity schedule
        names = []
        for e in hist.events:
            if e.HasField("upsert_workflow_search_attributes_event_attributes"):
                names.append("sa")
            if e.HasField("activity_task_scheduled_event_attributes"):
                names.append(e.activity_task_scheduled_event_attributes.activity_type.name)
        i_rec = names.index("routing_record_dispatch")
        i_disp = names.index("dispatch_vm_chief_order")
        assert "sa" in names[i_rec + 1 : i_disp], names
        assert memo_events, "memo upsert missing"
    finally:
        ledger.admin.drop_test_schema()


def test_journey_ledger_failure_refuses_dispatch_and_records_debt_without_stalling(tmp_path, monkeypatch):
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import debt_escalation as DE
    from orchestrator import workflows as WF

    debt_path = tmp_path / "debt.jsonl"
    monkeypatch.setattr(DE, "open_debt_store", lambda *a, **k: DE.DebtLedgerStore(debt_path))
    dispatched: list[str] = []

    @activity.defn(name="routing_record_dispatch")
    def failing_record(payload: dict) -> dict:
        raise AEL.RoutingLedgerWriteError("postgres unreachable")

    @activity.defn(name="dispatch_vm_chief_order")
    def fake_dispatch(cfg_, family, order_p, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        dispatched.append(card_key)
        return {"card_key": card_key, "status": "ok"}

    order = _order(tmp_path, "PLT-991")
    cfg = _cfg(tmp_path)

    async def _run():
        async with await WorkflowEnvironment.start_local() as env:
            await _register(env.client)
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue="journey-routing-ledger-fail",
                workflows=[WF.ChiefWorkflow],
                activities=[fake_dispatch, failing_record, AEL.routing_record_refusal_debt],
                activity_executor=ex,
            ):
                h = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": cfg},
                    id="chief-PLT-journey-fail",
                    task_queue="journey-routing-ledger-fail",
                )
                await h.signal("enqueue", {"card_key": "PLT-991", "order_path": str(order), "attempt_key": "PLT-991:j1", "capability_tier": "high"})
                board = {}
                for _ in range(300):
                    board = await h.query("board")
                    if board["vm_dispatches"]:
                        break
                    await asyncio.sleep(0.1)
                await h.cancel()
                return board

    board = asyncio.run(_run())
    assert dispatched == [], "agy dispatch must be refused when the routing record cannot be persisted"
    assert board["vm_dispatches"] and board["vm_dispatches"][0]["status"] == "refused"
    assert board["running"] == 0, "family must not be left stuck"
    assert "routing_ledger" in debt_path.read_text(encoding="utf-8")


def _run_unrecorded_here(tmp_path, ledger, runner, card):
    """Chief worker that does NOT host routing_record_dispatch: the workflow takes the unrecorded_here path."""
    from temporalio.worker import UnsandboxedWorkflowRunner
    from orchestrator import debt_escalation as DE
    from orchestrator import vm_dispatch as VMD
    from orchestrator import workflows as WF

    order = _order(tmp_path, card)
    cfg = _cfg(tmp_path)

    @activity.defn(name="dispatch_vm_chief_order")
    def real_dispatch(cfg_, family, order_p, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        return VMD.dispatch_vm_chief_order(cfg_, family, order_p, card_key, attempt_key, conversation_id, task_id, capability_tier, runner=runner)

    async def _run():
        async with await WorkflowEnvironment.start_local() as env:
            await _register(env.client)
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue="journey-routing-ledger-unrecorded",
                workflows=[WF.ChiefWorkflow, DE.FailureRecoveryWorkflow, DE.DebtEscalationChildWorkflow],
                activities=[real_dispatch, DE.escalate_tier_activity, DE.redraft_bad_input_activity],
                activity_executor=ex,
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                h = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": cfg},
                    id=f"chief-PLT-journey-{card.lower()}",
                    task_queue="journey-routing-ledger-unrecorded",
                )
                await h.signal("enqueue", {"card_key": card, "order_path": str(order), "attempt_key": f"{card}:j1", "capability_tier": "high"})
                board = {}
                for _ in range(300):
                    board = await h.query("board")
                    if board["vm_dispatches"]:
                        break
                    await asyncio.sleep(0.1)
                hist = await h.fetch_history()
                await h.cancel()
                return board, hist

    return asyncio.run(_run())


def test_journey_unrecorded_here_dispatch_activity_still_writes_ledger_fail_closed(tmp_path, monkeypatch):
    """unrecorded_here must not skip the ledger: the dispatch activity writes the row before agy starts."""
    from orchestrator import agent_economics_ledger as AEL

    schema = f"agent_economics_t{uuid.uuid4().hex[:8]}"
    admin = AEL.PgAgentEconomicsLedger(schema=schema, user=AEL.admin_user())
    admin.ensure_schema()
    admin.grant_writer(schema)
    ledger = AEL.PgAgentEconomicsLedger(schema=schema)
    monkeypatch.setattr(AEL, "production_ledger", lambda: ledger)
    observed: dict = {}

    def runner(cmd, timeout, env=None):
        observed["rows_when_agy_starts"] = len(ledger.read_all())
        rp = tmp_path / "res.json"
        rp.write_text(json.dumps({"family": "PLT", "order": "o", "exit_code": 0, "conversation_id": "c", "status": "ok", "result": {}}))
        return subprocess.CompletedProcess(cmd, 0, stdout=str(rp), stderr="")

    try:
        board, hist = _run_unrecorded_here(tmp_path, ledger, runner, "PLT-992")
        names = [
            e.activity_task_scheduled_event_attributes.activity_type.name
            for e in hist.events
            if e.HasField("activity_task_scheduled_event_attributes")
        ]
        assert "routing_record_dispatch" in names, names
        assert names.index("routing_record_dispatch") < names.index("dispatch_vm_chief_order"), names
        assert observed.get("rows_when_agy_starts") == 1, observed
        rows = ledger.read_all()
        assert len(rows) == 1 and rows[0]["card_key"] == "PLT-992" and rows[0]["effort"] == "high"
        assert rows[0]["workflow_id"] == "chief-PLT-journey-plt-992"
    finally:
        admin.drop_test_schema()


def test_journey_unrecorded_here_ledger_failure_in_dispatch_refuses_agy(tmp_path, monkeypatch):
    """unrecorded_here + ledger down: the dispatch activity refuses, agy never starts, family not stuck."""
    from orchestrator import agent_economics_ledger as AEL

    class _Down:
        def append(self, rec):
            raise AEL.LedgerError("postgres unreachable")

    monkeypatch.setattr(AEL, "production_ledger", lambda: _Down())
    started: list = []

    def runner(cmd, timeout, env=None):
        started.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    board, hist = _run_unrecorded_here(tmp_path, None, runner, "PLT-993")
    assert started == [], "agy must not start when the dispatch activity cannot persist the routing record"
    assert board["vm_dispatches"], board
    assert board["running"] == 0, "family must not be left stuck"


REPLAY_DIR = pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "temporal_replay"


def _replay(workflow_id: str, history) -> None:
    from temporalio.worker import Replayer
    from orchestrator import workflows as WF

    asyncio.run(Replayer(workflows=[WF.ChiefWorkflow]).replay_workflow(history))


async def _patched_history(tmp_path, card: str, register_routing: bool):
    from temporalio.client import WorkflowHistory  # noqa: F401
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import debt_escalation as DE
    from orchestrator import vm_dispatch as VMD
    from orchestrator import workflows as WF

    order = _order(tmp_path, card)
    cfg = _cfg(tmp_path)

    def runner(cmd, timeout, env=None):
        rp = tmp_path / f"res-{card}.json"
        rp.write_text(json.dumps({"family": "PLT", "order": str(order), "exit_code": 0, "conversation_id": "c", "status": "ok", "result": {}}))
        return subprocess.CompletedProcess(cmd, 0, stdout=str(rp), stderr="")

    @activity.defn(name="dispatch_vm_chief_order")
    def real_dispatch(cfg_, family, order_p, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        return VMD.dispatch_vm_chief_order(cfg_, family, order_p, card_key, attempt_key, conversation_id, task_id, capability_tier, runner=runner)

    acts = [real_dispatch, DE.escalate_tier_activity, DE.redraft_bad_input_activity]
    if register_routing:
        acts += [AEL.routing_record_dispatch, AEL.routing_record_refusal_debt]
    async with await WorkflowEnvironment.start_local() as env:
        await _register(env.client)
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        async with Worker(
            env.client,
            task_queue=f"journey-routing-replay-{card.lower()}",
            workflows=[WF.ChiefWorkflow, DE.FailureRecoveryWorkflow, DE.DebtEscalationChildWorkflow],
            activities=acts,
            activity_executor=ex,
        ):
            h = await env.client.start_workflow(
                WF.ChiefWorkflow.run,
                {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": cfg},
                id=f"chief-PLT-replay-{card.lower()}",
                task_queue=f"journey-routing-replay-{card.lower()}",
            )
            await h.signal("enqueue", {"card_key": card, "order_path": str(order), "attempt_key": f"{card}:j1", "capability_tier": "high"})
            board = {}
            for _ in range(300):
                board = await h.query("board")
                if board["vm_dispatches"]:
                    break
                await asyncio.sleep(0.1)
            assert board["vm_dispatches"], board
            hist = await h.fetch_history()
            await h.cancel()
            return hist


def _pg_schema(monkeypatch):
    from orchestrator import agent_economics_ledger as AEL

    schema = f"agent_economics_t{uuid.uuid4().hex[:8]}"
    admin = AEL.PgAgentEconomicsLedger(schema=schema, user=AEL.admin_user())
    admin.ensure_schema()
    admin.grant_writer(schema)
    ledger = AEL.PgAgentEconomicsLedger(schema=schema)
    monkeypatch.setattr(AEL, "production_ledger", lambda: ledger)
    return admin


@pytest.mark.parametrize("family", ["den", "opf", "lend", "msf", "con"])
def test_replayer_pre_patch_chief_histories_stay_deterministic(family, monkeypatch):
    """Histories recorded before chief-dispatch-routing-ledger-v1 must replay on the patched ChiefWorkflow."""
    import gzip
    from temporalio.client import WorkflowHistory
    from orchestrator import config as cfg_mod

    base_cfg = cfg_mod.load(REPLAY_DIR.parents[2] / "config" / "orchestrator.yaml")
    base_cfg["vm_dispatch"] = {**(base_cfg.get("vm_dispatch") or {}), "enabled": True,
                               "families": ["DEN", "OPF", "LEND", "MSF", "CON", "PLT"]}
    monkeypatch.setattr(cfg_mod, "cfg", lambda: base_cfg)
    gz_path = REPLAY_DIR / f"chief_{family}.json.gz"
    assert gz_path.is_file(), f"missing replay fixture {gz_path}"
    raw_json = gzip.decompress(gz_path.read_bytes()).decode("utf-8")
    _replay(family, WorkflowHistory.from_json(f"chief-{family.upper()}", raw_json))


def test_replayer_patched_routing_ledger_history_is_deterministic(tmp_path, monkeypatch):
    """A history produced by the new patched path (routing_record_dispatch -> SA upsert -> dispatch) replays."""
    admin = _pg_schema(monkeypatch)
    try:
        hist = asyncio.run(_patched_history(tmp_path, "PLT-994", True))
        names = [e.activity_task_scheduled_event_attributes.activity_type.name for e in hist.events
                 if e.HasField("activity_task_scheduled_event_attributes")]
        assert "routing_record_dispatch" in names, names
        _replay("patched", hist)
    finally:
        admin.drop_test_schema()


def test_replayer_patched_ledger_refusal_history_is_deterministic(tmp_path, monkeypatch):
    """A history where the ledger write fails (refusal + debt activity, no agy) replays."""
    from orchestrator import agent_economics_ledger as AEL

    class _Down:
        def append(self, rec):
            raise AEL.LedgerError("postgres unreachable")

    monkeypatch.setattr(AEL, "production_ledger", lambda: _Down())
    hist = asyncio.run(_patched_history(tmp_path, "PLT-995", True))
    names = [e.activity_task_scheduled_event_attributes.activity_type.name for e in hist.events
             if e.HasField("activity_task_scheduled_event_attributes")]
    assert "routing_record_dispatch" in names and "dispatch_vm_chief_order" not in names, names
    _replay("refused", hist)


@pytest.mark.parametrize("family", ["OPF", "PLT"])
def test_replayer_long_lived_chief_records_routing_after_upgrade(tmp_path, monkeypatch, family):
    """One long-lived chief run: old cards replay unchanged; cards after the upgrade get routing attributes."""
    from temporalio import workflow
    from temporalio.worker import Replayer, UnsandboxedWorkflowRunner
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import model_routing as MR
    from orchestrator import workflows as WF

    admin = _pg_schema(monkeypatch)
    ledger = AEL.production_ledger()
    cfg = _cfg(tmp_path)
    cfg["vm_dispatch"]["families"] = [family]
    original_patched = workflow.patched
    dispatched: list[str] = []

    def pre_ledger_patched(patch_id: str) -> bool:
        # This test represents a run started before per-card patches were replaced by stable ones.
        if patch_id == "chief-stable-patch-ids-v3":
            return False
        if patch_id.startswith("chief-dispatch-routing-ledger-v1"):
            return False
        return original_patched(patch_id)

    @activity.defn(name="dispatch_vm_chief_order")
    def dispatch(cfg_, fam, order_p, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        dispatched.append(card_key)
        return {"card_key": card_key, "family": fam, "status": "ok", "exit_code": 0}

    @activity.defn(name="routing_record_refusal_debt")
    def refusal_debt(payload: dict) -> dict:
        return {"debt_id": "test-debt"}

    old_cards = [f"{family}-9801", f"{family}-9802"]
    new_cards = [f"{family}-9803", f"{family}-9804"]
    bands = ["S2", "S4"]
    tq = f"journey-long-lived-{family.lower()}"
    wid = f"chief-{family}"

    async def _run():
        async with await WorkflowEnvironment.start_local() as env:
            await _register(env.client)
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            acts = [dispatch, AEL.routing_record_dispatch, refusal_debt]
            h = await env.client.start_workflow(
                WF.ChiefWorkflow.run, {"chief": family, "wip": 1, "vm_dispatch_cfg": cfg}, id=wid, task_queue=tq
            )
            run_id = h.result_run_id

            async def send(card: str, done: int, band: str):
                order = _order(tmp_path, card)
                decision = MR.compute_routing_decision(card_key=card, family=family, role="implementer", band=band)
                await h.signal("enqueue", {
                    "card_key": card, "order_path": str(order), "attempt_key": f"{card}:j1",
                    "capability_tier": decision["effort"], "routing_decision": decision,
                })
                board = {}
                for _ in range(300):
                    board = await h.query("board")
                    if board.get("done", 0) >= done:
                        return decision, board
                    await asyncio.sleep(0.1)
                raise AssertionError(f"{card} did not finish: {board}")

            monkeypatch.setattr(workflow, "patched", pre_ledger_patched)
            try:
                async with Worker(env.client, task_queue=tq, workflows=[WF.ChiefWorkflow], activities=acts,
                                  activity_executor=ex, workflow_runner=UnsandboxedWorkflowRunner()):
                    for i, card in enumerate(old_cards, 1):
                        await send(card, i, "S2")
            finally:
                monkeypatch.setattr(workflow, "patched", original_patched)

            old_hist = await h.fetch_history()
            assert dispatched == old_cards
            assert ledger.read_all() == []
            old_sa = (await h.describe()).search_attributes
            assert not old_sa.get("RoutingEffort")
            await Replayer(workflows=[WF.ChiefWorkflow]).replay_workflow(old_hist)

            async with Worker(env.client, task_queue=tq, workflows=[WF.ChiefWorkflow], activities=acts,
                              activity_executor=ex):
                for i, (card, band) in enumerate(zip(new_cards, bands), len(old_cards) + 1):
                    decision, board = await send(card, i, band)
                    desc = await h.describe()
                    assert desc.run_id == run_id, "the same long-lived chief run must continue"
                    sa = desc.search_attributes
                    assert list(sa.get("RoutingEffort") or []) == [decision["effort"]], (dict(sa), board)
                    assert list(sa.get("RoutingTier") or []) == [decision["tier"]]
                    assert list(sa.get("RoutingModel") or []) == [decision["model"]]
                    assert list(sa.get("RoutingBand") or []) == [decision["band"]]
                    assert list(sa.get("RoutingThinking") or []) == [
                        f"{decision['thinking_mode']}:{decision['thinking_budget']}"
                    ]
                    current = await h.query("current_routing")
                    assert current.get("card_key") == card, current

            hist = await h.fetch_history()
            await Replayer(workflows=[WF.ChiefWorkflow]).replay_workflow(hist)
            await h.terminate()
            return hist

    try:
        hist = asyncio.run(_run())
        assert dispatched == old_cards + new_cards
        rows = ledger.read_all()
        assert [r["card_key"] for r in rows] == new_cards
        for r in rows:
            assert str(r["resolved_model"]).startswith(("gemini-4-neon-", "gemini-4-carbon-"))
            assert isinstance(r["escalated"], bool) and isinstance(r["debt_escalation"], bool)
        markers = [
            e.marker_recorded_event_attributes.details["patch-data"].payloads[0].data.decode()
            for e in hist.events
            if e.HasField("marker_recorded_event_attributes")
            and "patch-data" in e.marker_recorded_event_attributes.details
        ]
        routing_markers = [json.loads(m)["id"] for m in markers if "chief-dispatch-routing-ledger-v1" in m]
        assert routing_markers == [
            "chief-dispatch-routing-ledger-v1-3",
            "chief-dispatch-routing-ledger-v1-4",
        ], routing_markers
    finally:
        admin.drop_test_schema()
