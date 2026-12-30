"""Unit & contract tests for PLT-790: Temporal-native global chief session concurrency cap (no Redis)."""

from __future__ import annotations

import inspect
import pathlib
import sys

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from orchestrator import acctemporal as AT  # noqa: E402
from orchestrator import chief_session_cap as CSC  # noqa: E402
from orchestrator import config as C  # noqa: E402
from orchestrator import worker as W  # noqa: E402


def test_plt_790_gherkin_feature_exists_with_required_scenarios():
    feature = ROOT / "features" / "plt_790_global_chief_session_cap.feature"
    assert feature.is_file(), f"Missing Gherkin spec: {feature}"
    text = feature.read_text(encoding="utf-8")
    for tag in ("@PLT-790", "@UC-PLT-790", "@PLT-FS-790", "@PLT-F-790"):
        assert tag in text
    scenarios = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("Scenario:")]
    assert len(scenarios) >= 3
    for required in (
        "Scenario: Global chief concurrency cap uses Temporal only",
        "Scenario: Released session promotes the next waiting dispatch",
        "Scenario: Coordinator shuts down cleanly",
    ):
        assert required in scenarios


def test_chief_session_cap_config_defaults_env_overrides_and_validation(tmp_path):
    # Repo default config loads cleanly via single loader
    cfg = C.load(env={})
    cap_cfg = C.chief_session_cap_cfg(cfg)
    assert cap_cfg["enabled"] is True
    assert cap_cfg["max_concurrent_sessions"] >= 1
    assert cap_cfg["coordinator_workflow_id"].startswith("/plt/")
    assert cap_cfg["task_queue"] == "chief-plt"
    assert cap_cfg["slot_lease_timeout_s"] >= 60
    assert cap_cfg["acquire_timeout_s"] >= 60

    # Env overrides applied in single loader
    env_cfg = C.load(
        env={
            "CHIEF_SESSION_CAP_ENABLED": "false",
            "CHIEF_SESSION_CAP_MAX": "4",
            "CHIEF_SESSION_CAP_WORKFLOW_ID": "/plt/vm-memory/chief-session-cap/mvp-1/custom/v01/coordinator",
            "CHIEF_SESSION_CAP_TASK_QUEUE": "chief-plt",
            "CHIEF_SESSION_CAP_LEASE_TIMEOUT_S": "900",
            "CHIEF_SESSION_CAP_ACQUIRE_TIMEOUT_S": "1200",
        }
    )
    overridden = C.chief_session_cap_cfg(env_cfg)
    assert overridden["enabled"] is False
    assert overridden["max_concurrent_sessions"] == 4
    assert overridden["coordinator_workflow_id"].endswith("/custom/v01/coordinator")
    assert overridden["slot_lease_timeout_s"] == 900
    assert overridden["acquire_timeout_s"] == 1200

    # Validation rejects non-positive caps/timeouts and invalid env ints
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(yaml.safe_dump({"chief_session_cap": {"max_concurrent_sessions": 0}}), encoding="utf-8")
    with pytest.raises(C.ConfigError, match="chief_session_cap"):
        C.load(path=bad_yaml, env={})

    bad_lease = tmp_path / "bad_lease.yaml"
    bad_lease.write_text(yaml.safe_dump({"chief_session_cap": {"slot_lease_timeout_s": 0}}), encoding="utf-8")
    with pytest.raises(C.ConfigError, match="chief_session_cap"):
        C.load(path=bad_lease, env={})

    with pytest.raises(C.ConfigError, match="CHIEF_SESSION_CAP_MAX"):
        C.load(env={"CHIEF_SESSION_CAP_MAX": "not-an-int"})


def test_chief_session_cap_uses_only_registered_search_attributes_and_zero_redis():
    src = inspect.getsource(CSC)
    assert "redis" not in src.lower()
    assert "ChiefSessionState" not in src
    # Every SearchAttributeKey declared in chief_session_cap must be in acctemporal.SEARCH_ATTRIBUTES
    registered = set(AT.SEARCH_ATTRIBUTES.keys())
    declared = {k.name for k in CSC.REGISTERED_SEARCH_ATTRIBUTE_KEYS}
    assert declared, "Expected registered search attributes to be declared"
    assert declared <= registered, f"Unregistered search attributes: {declared - registered}"
    # Registered in worker.WORKFLOWS
    assert CSC.GlobalChiefSessionCapWorkflow in W.WORKFLOWS


def test_make_session_id_and_coordinator_startup_idempotent():
    sid = CSC.make_session_id("PLT", "PLT-790", "PLT-790:abc", 3)
    assert sid == "PLT:PLT-790:PLT-790:abc"
    sid_seq = CSC.make_session_id("DEN", "DEN-10", "", 7)
    assert sid_seq == "DEN:DEN-10:seq-7"

    import asyncio

    class _FakeClient:
        def __init__(self, already_started: bool = False):
            self.calls: list[dict] = []
            self.already_started = already_started

        async def start_workflow(self, fn, arg, *, id, task_queue, **kwargs):
            self.calls.append({"fn": fn, "arg": arg, "id": id, "task_queue": task_queue, **kwargs})
            if self.already_started:
                from temporalio.exceptions import WorkflowAlreadyStartedError

                raise WorkflowAlreadyStartedError(id, "GlobalChiefSessionCapWorkflow", run_id="r1")
            return object()

    cfg = C.load(env={})
    c1 = _FakeClient(already_started=False)
    res1 = asyncio.run(CSC.ensure_coordinator_started(c1, cfg))
    assert res1["status"] == "started"
    assert len(c1.calls) == 1
    assert c1.calls[0]["arg"]["max_concurrent_sessions"] == cfg["chief_session_cap"]["max_concurrent_sessions"]

    c2 = _FakeClient(already_started=True)
    res2 = asyncio.run(CSC.ensure_coordinator_started(c2, cfg))
    assert res2["status"] == "already_running"

    # Disabled config -> startup skips cleanly without touching client
    cfg_off = C.load(env={"CHIEF_SESSION_CAP_ENABLED": "false"})
    c3 = _FakeClient()
    res3 = asyncio.run(CSC.ensure_coordinator_started(c3, cfg_off))
    assert res3["status"] == "disabled"
    assert c3.calls == []

    # startup() respects worker queue filter and logs cleanly on failure
    cfg_den = C.load(env={"CHIEF_QUEUE": "chief-den"})
    c_skip = _FakeClient()
    asyncio.run(CSC.startup(c_skip, cfg_den))
    assert c_skip.calls == []

    cfg_plt = C.load(env={"CHIEF_QUEUE": "chief-plt"})
    c_ok = _FakeClient()
    asyncio.run(CSC.startup(c_ok, cfg_plt))
    assert len(c_ok.calls) == 1

    class _FailingClient:
        async def start_workflow(self, *args, **kwargs):
            raise RuntimeError("temporal unreachable")

    asyncio.run(CSC.startup(_FailingClient(), cfg_plt))


def test_payload_validators_and_coordinator_edge_cases_in_time_skipping_env():
    """Unit + Temporal time-skipping tests for validators, wait_timeout, update_cap, shutdown rejection, dead caller, and continue-as-new."""
    import asyncio
    from temporalio.api.enums.v1 import IndexedValueType
    from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest
    from temporalio.client import WorkflowUpdateFailedError
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    # Direct validator checks
    for bad_req in (
        "not-a-dict",
        {"family": "PLT"},
        {"session_id": "s1"},
        {"session_id": "s1", "family": "PLT", "lease_timeout_s": 0},
        {"session_id": "s1", "family": "PLT", "lease_timeout_s": True},
        {"session_id": "s1", "family": "PLT", "wait_timeout_s": 0},
        {"session_id": "s1", "family": "PLT", "wait_timeout_s": False},
    ):
        with pytest.raises(ValueError):
            CSC._validate_request_payload(bad_req)  # type: ignore[arg-type]

    for bad_rel in ("not-a-dict", {}, {"session_id": "   "}):
        with pytest.raises(ValueError):
            CSC._validate_release_payload(bad_rel)  # type: ignore[arg-type]

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            await env.client.operator_service.add_search_attributes(
                AddSearchAttributesRequest(
                    namespace=env.client.namespace,
                    search_attributes={
                        "Chief": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD,
                        "CardState": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD,
                        "Program": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD,
                    },
                )
            )
            async with Worker(
                env.client,
                task_queue="plt-790-unit-q",
                workflows=[CSC.GlobalChiefSessionCapWorkflow],
            ):
                # 1. Carried-over state + wait_timeout + update_cap + queued release + dead caller + shutdown rejection
                coord = await env.client.start_workflow(
                    CSC.GlobalChiefSessionCapWorkflow.run,
                    {
                        "max_concurrent_sessions": 1,
                        "default_lease_timeout_s": 300,
                        "max_ops_before_continue_as_new": 12,
                        "active": {},
                        "wait_queue": [],
                        "released_history": [{"session_id": "old", "family": "PLT", "reason": "success", "was": "active"}],
                    },
                    id="/plt/vm-memory/chief-session-cap/mvp-1/unit-edge/v01/coordinator",
                    task_queue="plt-790-unit-q",
                )

                # Invalid update payload rejected by validator
                with pytest.raises(WorkflowUpdateFailedError):
                    await coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.request_slot_update,
                        {"session_id": "", "family": "PLT"},
                    )

                # Malformed signal payloads ignored safely
                await coord.signal(CSC.GlobalChiefSessionCapWorkflow.request_slot, "bad")  # type: ignore[arg-type]
                await coord.signal(CSC.GlobalChiefSessionCapWorkflow.request_slot, {"session_id": "", "family": "PLT"})
                await coord.signal(CSC.GlobalChiefSessionCapWorkflow.release_slot, "bad")  # type: ignore[arg-type]
                await coord.signal(CSC.GlobalChiefSessionCapWorkflow.release_slot, {"session_id": ""})
                await coord.signal(CSC.GlobalChiefSessionCapWorkflow.update_cap, 0)

                # Acquire slot 1 (cap=1)
                g1 = await asyncio.wait_for(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.acquire_slot,
                        {"session_id": "PLT:P1:1", "family": "PLT", "card_key": "P1"},
                    ),
                    timeout=15,
                )
                assert g1["granted"] is True

                # Second request with short wait_timeout_s expires cleanly without hanging
                t_wait = asyncio.create_task(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.acquire_slot,
                        {"session_id": "DEN:D1:1", "family": "DEN", "card_key": "D1", "wait_timeout_s": 5},
                    )
                )
                await env.sleep(10)
                t_res = await asyncio.wait_for(t_wait, timeout=15)
                assert t_res["granted"] is False and t_res["status"] == "timeout"

                # Queue two waiters, cancel one while queued, then increase cap via update_cap -> promotes remaining
                q_a = await coord.execute_update(
                    CSC.GlobalChiefSessionCapWorkflow.request_slot_update,
                    {"session_id": "CON:C1:1", "family": "CON", "card_key": "C1"},
                )
                q_b = await coord.execute_update(
                    CSC.GlobalChiefSessionCapWorkflow.request_slot_update,
                    {"session_id": "OPF:O1:1", "family": "OPF", "card_key": "O1"},
                )
                assert q_a["status"] == "queued" and q_b["status"] == "queued"
                rel_q = await coord.execute_update(
                    CSC.GlobalChiefSessionCapWorkflow.release_slot_update,
                    {"session_id": "CON:C1:1", "reason": "cancelled"},
                )
                assert rel_q["released"] is True and rel_q["was"] == "queued"

                await coord.signal(CSC.GlobalChiefSessionCapWorkflow.update_cap, 2)
                for _ in range(50):
                    st = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if "OPF:O1:1" in st["active_sessions"]:
                        break
                    await asyncio.sleep(0.05)
                assert "OPF:O1:1" in st["active_sessions"] and st["cap"] == 2

                # Dead caller workflow: grant fails outbound signal -> slot auto-released (caller_gone)
                await coord.signal(CSC.GlobalChiefSessionCapWorkflow.update_cap, 3)
                await coord.signal(
                    CSC.GlobalChiefSessionCapWorkflow.request_slot,
                    {
                        "session_id": "MSF:GHOST:1",
                        "family": "MSF",
                        "card_key": "GHOST",
                        "caller_workflow_id": "nonexistent-caller-workflow-id",
                    },
                )
                for _ in range(50):
                    st = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if any(r["session_id"] == "MSF:GHOST:1" and r["reason"] == "caller_gone" for r in st["released_history"]):
                        break
                    await asyncio.sleep(0.05)
                assert "MSF:GHOST:1" not in st["active_sessions"]

                # Trigger continue-as-new via >12 ops and verify active sessions survive intact
                for i in range(6):
                    sid = f"LEND:L{i}:1"
                    r = await coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.request_slot_update,
                        {"session_id": sid, "family": "LEND", "card_key": f"L{i}"},
                    )
                    assert r["granted"] is True
                    await coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.release_slot_update,
                        {"session_id": sid, "reason": "success"},
                    )
                st_can = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                assert "PLT:P1:1" in st_can["active_sessions"]
                assert "OPF:O1:1" in st_can["active_sessions"]

                # Fill cap=3, queue one waiter via acquire_slot, then shut down -> waiter wakes with coordinator_shutdown
                await coord.execute_update(
                    CSC.GlobalChiefSessionCapWorkflow.request_slot_update,
                    {"session_id": "CBDC:B1:1", "family": "CBDC", "card_key": "B1"},
                )
                wait_sd = asyncio.create_task(
                    coord.execute_update(
                        CSC.GlobalChiefSessionCapWorkflow.acquire_slot,
                        {"session_id": "DEN:SHUT:1", "family": "DEN", "card_key": "SHUT"},
                    )
                )
                for _ in range(50):
                    st = await coord.query(CSC.GlobalChiefSessionCapWorkflow.status)
                    if "DEN:SHUT:1" in st["queued_sessions"]:
                        break
                    await asyncio.sleep(0.05)
                await coord.signal(CSC.GlobalChiefSessionCapWorkflow.shutdown, "unit_shutdown")
                sd_wait_res = await asyncio.wait_for(wait_sd, timeout=15)
                assert sd_wait_res["granted"] is False and sd_wait_res["reason"] == "coordinator_shutdown"

                # Post-shutdown summary
                summary = await asyncio.wait_for(coord.result(), timeout=15)
                assert summary["status"] == "stopped"

    asyncio.run(asyncio.wait_for(_run(), timeout=45))

