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
