"""RED-first TDD tests for PLT-740 (UC-PLT-740 / PLT-FS-740 / PLT-F-740):
Restore Rex named-session agy dispatch while preserving fail-closed scored Gemini neon/carbon routing.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import pathlib
import stat
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "features" / "rex_named_session_dispatch.feature"
DISPATCH_SCRIPT = ROOT / "deploy" / "vm" / "agy_dispatch.sh"
REX_WRAPPER = ROOT / "deploy" / "chiefs" / "agy-in-rex"


def _make_exe(path: pathlib.Path, content: str) -> pathlib.Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


FAKE_AGY_SCRIPT = """#!/usr/bin/env python3
import json, os, sys
print(json.dumps({
    "conversation_id": "conv-plt-740",
    "argv": sys.argv[1:],
    "model_env": os.environ.get("AGY_MODEL", ""),
    "effort_env": os.environ.get("AGY_EFFORT", ""),
    "family": os.environ.get("CHIEF_FAMILY", ""),
    "session_label": os.environ.get("SESSION_LABEL", ""),
    "rex_session_name": os.environ.get("REX_SESSION_NAME", ""),
    "card_id": os.environ.get("CHIEF_CARD_ID", ""),
}))
"""

FAKE_REX_SCRIPT = r"""#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
state = pathlib.Path(os.environ["FAKE_REX_STATE"])
state.mkdir(parents=True, exist_ok=True)
args = sys.argv[1:]
while args and args[0].startswith("--"):
    a = args.pop(0)
    if a == "--timeout" and args:
        args.pop(0)
(state / "calls.log").open("a").write(" ".join(args) + "\n")
cmd = args[0] if args else ""
if os.environ.get("FAKE_REX_DOWN") == "1":
    sys.exit(1)
if cmd == "server":
    sys.exit(0)
sfile = state / "sessions"
def load_sessions():
    if not sfile.exists():
        return {}
    out = {}
    for line in sfile.read_text().splitlines():
        lbl, sid = line.split("\t")
        out[lbl] = sid
    return out
if cmd == "ls":
    print(json.dumps({"sessions": [{"label": k, "session_id": v} for k, v in load_sessions().items()]}))
    sys.exit(0)
if cmd == "new":
    lbl = args[1]
    d = load_sessions()
    if lbl not in d:
        d[lbl] = f"sid-{len(d)+1}"
        sfile.write_text("\n".join(f"{k}\t{v}" for k, v in d.items()) + "\n")
    print(json.dumps({"session_id": d[lbl], "label": lbl}))
    sys.exit(0)
if cmd == "run":
    env = dict(os.environ)
    i = 1
    while i < len(args) and args[i] != "--":
        if args[i] == "--env" and i + 1 < len(args):
            k, v = args[i + 1].split("=", 1)
            env[k] = v
            i += 2
        elif args[i] in ("-s", "--label"):
            i += 2
        else:
            i += 1
    sub = args[i + 1:]
    bfile = state / "seq"
    n = int(bfile.read_text()) + 1 if bfile.exists() else 1
    bfile.write_text(str(n))
    bid = f"blk-{n}"
    env["SHELL"] = "/bin/true"
    wrapped = [sub[0], "-c", 'sed "s/^exec bash -i$/exit 0/" "$1" > "$1.ni" && bash "$1.ni" "$2"', "--", sub[1], sub[2]]
    subprocess.Popen(wrapped, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(json.dumps({"block_ids": [bid]}))
    sys.exit(0)
if cmd == "block":
    sys.exit(0)
sys.exit(0)
"""


def _vm_cfg(tmp_path: pathlib.Path, *, script_path: str | None = None, rex_enabled: bool = True) -> dict:
    hold = tmp_path / "locks"
    hold.mkdir(exist_ok=True)
    return {
        "vm_dispatch": {
            "enabled": True,
            "rex_enabled": rex_enabled,
            "script_path": script_path or str(DISPATCH_SCRIPT),
            "families": ["PLT", "DEN"],
            "timeout_s": 30,
            "state_file": str(tmp_path / "idem.json"),
            "hold_dir": str(hold),
            "kaneo_secret_file": "",
            "kaneo_base_url": "http://127.0.0.1:5173",
            "released_cards": [],
        },
        "kaneo": {"expected_owners": {}},
    }


def test_feature_rex_named_session_dispatch_parses_all_scenarios():
    assert FEATURE.is_file(), f"missing Gherkin feature {FEATURE}"
    text = FEATURE.read_text(encoding="utf-8")
    for tag in ("@PLT-740", "@UC-PLT-740", "@PLT-FS-740", "@PLT-F-740"):
        assert tag in text
    scenarios = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("Scenario:")]
    assert scenarios == [
        "Scenario: Dispatch inside named Rex session",
        "Scenario: Preserve fail-closed scored routing",
        "Scenario: Degrade with debt when Rex is inactive",
    ]


def test_config_rex_dispatch_env_defaults_and_overrides():
    from orchestrator import config as cfg_mod

    defaults = cfg_mod.rex_dispatch_env(env={})
    assert defaults["enabled"] is True
    assert defaults["health_timeout_s"] == 5
    assert defaults["session_prefix"] == "chief"

    custom = cfg_mod.rex_dispatch_env(
        env={
            "AGY_IN_REX": "0",
            "REX_BIN": "/usr/local/bin/rex",
            "REX_HEALTH_TIMEOUT_S": "8",
            "REX_SESSION_PREFIX": "ops",
            "AGY_IN_REX_BIN": "/opt/agent-host/bin/agy-in-rex",
        }
    )
    assert custom["enabled"] is False
    assert custom["rex_bin"] == "/usr/local/bin/rex"
    assert custom["health_timeout_s"] == 8
    assert custom["session_prefix"] == "ops"
    assert custom["wrapper_bin"] == "/opt/agent-host/bin/agy-in-rex"


def test_scenario_1_dispatch_inside_named_rex_session_with_scored_routing_and_workflow_metadata(tmp_path, monkeypatch):
    from temporalio import activity
    from temporalio.api.enums.v1 import IndexedValueType as T
    from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import model_routing as MR
    from orchestrator import rex_dispatch as RD
    from orchestrator import vm_dispatch as VMD
    from orchestrator import workflows as WF

    fake_agy = _make_exe(tmp_path / "fake-agy", FAKE_AGY_SCRIPT)
    fake_rex = _make_exe(tmp_path / "fake-rex", FAKE_REX_SCRIPT)
    rex_state = tmp_path / "rex-state"
    monkeypatch.setenv("FAKE_REX_STATE", str(rex_state))
    order = tmp_path / "plt-740.md"
    order.write_text("ORDERS v2\nCard: PLT-740\nFamily: PLT\nBand: S2\n", encoding="utf-8")

    # Isolated JSONL ledger double so test never hits production Postgres
    ledger = MR.AgentEconomicsLedger(tmp_path / "ae.jsonl")
    monkeypatch.setattr(AEL, "production_ledger", lambda: ledger)

    routed = MR.compute_routing_decision(card_key="PLT-740", family="PLT", role="implementer", band="S2")
    assert routed["concrete_model"].startswith(("gemini-4-neon-", "gemini-4-carbon-"))

    def real_script_runner(cmd, *, timeout=30, env=None):
        run_env = {
            **dict(env or os.environ),
            "AGY_REAL": str(fake_agy),
            "REX_BIN": str(fake_rex),
            "AGY_IN_REX_BIN": str(REX_WRAPPER),
            "FAKE_REX_STATE": str(rex_state),
            "AGY_IN_REX_RUNDIR": str(tmp_path / "rex-runs"),
            "GROK_HANDOVER": str(tmp_path / "gh"),
            "AGY_RESULT_DIR": str(tmp_path / "results"),
            "CHIEF_WORK_DIR": str(tmp_path),
            "SSH_CONNECTION": "127.0.0.1 0 127.0.0.1 0",
        }
        return subprocess.run(cmd, shell=False, text=True, capture_output=True, timeout=timeout, env=run_env)

    @activity.defn(name="dispatch_vm_chief_order")
    def _dispatch_act(cfg_, family, order_p, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        return VMD.dispatch_vm_chief_order(
            cfg_,
            family,
            order_p,
            card_key,
            attempt_key,
            conversation_id,
            task_id,
            capability_tier,
            runner=real_script_runner,
            rex_health_checker=lambda: RD.check_rex_server_health(rex_bin=str(fake_rex), timeout_s=5),
        )

    cfg = _vm_cfg(tmp_path, script_path=str(DISPATCH_SCRIPT))

    async def _run():
        async with await WorkflowEnvironment.start_local() as env:
            await env.client.operator_service.add_search_attributes(
                AddSearchAttributesRequest(
                    namespace=env.client.namespace,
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
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue="plt-740-s1",
                workflows=[WF.ChiefWorkflow],
                activities=[_dispatch_act, AEL.routing_record_dispatch, AEL.routing_record_refusal_debt],
                activity_executor=ex,
            ):
                h = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": cfg},
                    id="chief-PLT-740-s1",
                    task_queue="plt-740-s1",
                )
                await h.signal(
                    WF.ChiefWorkflow.enqueue,
                    {
                        "card_key": "PLT-740",
                        "order_path": str(order),
                        "attempt_key": "PLT-740:s1",
                        "routing_decision": routed,
                    },
                )
                board = {}
                for _ in range(200):
                    board = await h.query(WF.ChiefWorkflow.board)
                    if board["vm_dispatches"]:
                        break
                    await asyncio.sleep(0.05)
                hist = await h.fetch_history()
                await h.cancel()
                return board, hist

    board, hist = asyncio.run(_run())
    assert len(board["vm_dispatches"]) == 1, board
    out = board["vm_dispatches"][0]
    assert out["status"] == "ok"
    assert out["rex_mode"] == "rex_named_session"
    assert out["rex_session"] == "chief-plt-plt-740"
    assert out["effort"] == routed["effort"]
    assert out["result"]["model_env"] == routed["concrete_model"]
    assert out["result"]["effort_env"] == routed["effort"]
    assert out["result"]["session_label"] == "chief-plt-plt-740"
    assert "--model" in out["result"]["argv"] and routed["concrete_model"] in out["result"]["argv"]
    assert "--effort" in out["result"]["argv"] and routed["effort"] in out["result"]["argv"]

    sessions_file = rex_state / "sessions"
    assert sessions_file.is_file()
    session_labels = [ln.split("\t")[0] for ln in sessions_file.read_text(encoding="utf-8").splitlines()]
    assert session_labels == ["chief-plt-plt-740"]
    assert any(b"rex_session" in e.SerializeToString() for e in hist.events), "rex_session must be recorded in workflow metadata/memo"


def test_scenario_2_fail_closed_scored_routing_refuses_before_launching_rex(tmp_path):
    from orchestrator import model_routing as MR
    from orchestrator import rex_dispatch as RD
    from orchestrator import vm_dispatch as VMD

    health_checks = {"n": 0}
    runner_calls = {"n": 0}

    def tracking_health():
        health_checks["n"] += 1
        return {"healthy": True, "reason": "ok", "rex_bin": "/bin/true"}

    # 1. Direct rex_dispatch helper refuses unscored / missing routing before touching Rex
    with pytest.raises(MR.MissingRoutingDecisionError):
        RD.prepare_rex_dispatch(
            family="PLT",
            card_key="PLT-741",
            routing_decision=None,
            rex_health_checker=tracking_health,
        )
    assert health_checks["n"] == 0, "Rex must not be probed or launched when routing is missing"

    # 2. vm_dispatch refuses unrouted card before checking Rex or launching subprocess
    order = tmp_path / "unrouted.md"
    order.write_text("ORDERS v2\nCard: PLT-741\nFamily: PLT\n", encoding="utf-8")
    cfg = _vm_cfg(tmp_path)
    with pytest.raises(VMD.MissingCapabilityTierError):
        VMD.dispatch_vm_chief_order(
            cfg,
            "PLT",
            str(order),
            card_key="PLT-741",
            attempt_key="PLT-741:1",
            rex_health_checker=tracking_health,
            runner=lambda cmd, timeout=30, env=None: (
                runner_calls.__setitem__("n", runner_calls["n"] + 1)
                or subprocess.CompletedProcess(cmd, 0, "", "")
            ),
        )
    assert health_checks["n"] == 0
    assert runner_calls["n"] == 0

    # 3. agy_dispatch.sh refuses unset AGY_EFFORT before launching Rex
    rex_state = tmp_path / "rex-state"
    fake_rex = _make_exe(tmp_path / "fake-rex", FAKE_REX_SCRIPT)
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("AGY_EFFORT", "AGY_MODEL")
    }
    clean_env.update(
        {
            "REX_BIN": str(fake_rex),
            "AGY_IN_REX_BIN": str(REX_WRAPPER),
            "FAKE_REX_STATE": str(rex_state),
            "GROK_HANDOVER": str(tmp_path / "gh"),
            "AGY_RESULT_DIR": str(tmp_path / "results"),
        }
    )
    proc = subprocess.run(
        ["bash", str(DISPATCH_SCRIPT), "PLT", str(order)],
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode != 0
    assert not (rex_state / "calls.log").exists(), "agy_dispatch.sh must fail closed before invoking Rex"


def test_scenario_3_degrade_with_debt_when_rex_inactive_and_pipeline_does_not_stall(tmp_path, monkeypatch):
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import debt_escalation as DE
    from orchestrator import model_routing as MR
    from orchestrator import vm_dispatch as VMD

    fake_agy = _make_exe(tmp_path / "fake-agy", FAKE_AGY_SCRIPT)
    fake_rex = _make_exe(tmp_path / "fake-rex", FAKE_REX_SCRIPT)
    rex_state = tmp_path / "rex-state"
    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    ledger = MR.AgentEconomicsLedger(tmp_path / "ae.jsonl")
    monkeypatch.setattr(AEL, "production_ledger", lambda: ledger)

    order = tmp_path / "plt-742.md"
    order.write_text("ORDERS v2\nCard: PLT-742\nFamily: PLT\nBand: S2\n", encoding="utf-8")
    routed = MR.compute_routing_decision(card_key="PLT-742", family="PLT", role="implementer", band="S2")
    cfg = _vm_cfg(tmp_path, script_path=str(DISPATCH_SCRIPT))

    observed_env: dict[str, str] = {}

    def real_script_runner(cmd, *, timeout=30, env=None):
        observed_env.update(env or {})
        run_env = {
            **dict(env or os.environ),
            "AGY_REAL": str(fake_agy),
            "REX_BIN": str(fake_rex),
            "FAKE_REX_DOWN": "1",
            "AGY_IN_REX_BIN": str(REX_WRAPPER),
            "FAKE_REX_STATE": str(rex_state),
            "GROK_HANDOVER": str(tmp_path / "gh"),
            "AGY_RESULT_DIR": str(tmp_path / "results"),
            "CHIEF_WORK_DIR": str(tmp_path),
            "PATH": f"{tmp_path}:{os.environ.get('PATH', '')}",
        }
        # Put fake-agy as `agy` on PATH for direct fallback inside agy_dispatch.sh
        agy_on_path = tmp_path / "agy"
        if not agy_on_path.exists():
            agy_on_path.symlink_to(fake_agy)
        return subprocess.run(cmd, shell=False, text=True, capture_output=True, timeout=timeout, env=run_env)

    outcome = VMD.dispatch_vm_chief_order(
        cfg,
        "PLT",
        str(order),
        card_key="PLT-742",
        attempt_key="PLT-742:1",
        routing_decision=routed,
        runner=real_script_runner,
        rex_health_checker=lambda: {"healthy": False, "reason": "rex_server_unreachable", "rex_bin": str(fake_rex)},
        debt_store=debt_store,
    )
    assert outcome["status"] == "ok"
    assert outcome["rex_mode"] == "direct_fallback"
    assert outcome["rex_session"] is None
    assert outcome["rex_fallback_reason"] == "rex_server_unreachable"
    assert outcome["rex_debt_id"].startswith("DEBT-PLT-")
    assert observed_env.get("AGY_IN_REX") == "0"
    assert outcome["result"]["model_env"] == routed["concrete_model"]
    assert outcome["result"]["effort_env"] == routed["effort"]

    open_debts = debt_store.open_debt_for(family="PLT")
    assert len(open_debts) == 1
    assert open_debts[0]["debt_id"] == outcome["rex_debt_id"]
    assert open_debts[0]["gate"] == "rex_dispatch"
    assert "rex" in open_debts[0]["finding"].lower()


def test_regression_guard_agy_dispatch_routes_through_agy_in_rex_and_enforces_gemini_routing():
    txt = DISPATCH_SCRIPT.read_text(encoding="utf-8")
    assert "agy-in-rex" in txt, "deploy/vm/agy_dispatch.sh must route through agy-in-rex when available"
    assert "missing AGY_EFFORT" in txt
    assert "gemini-4-neon-*|gemini-4-carbon-*" in txt
    assert "${EFFORT:-low}" not in txt and "${AGY_EFFORT:-low}" not in txt
    subprocess.run(["bash", "-n", str(DISPATCH_SCRIPT)], check=True)
    subprocess.run(["bash", "-n", str(REX_WRAPPER)], check=True)


def test_rex_dispatch_health_session_naming_disabled_and_error_edges(tmp_path, monkeypatch):
    from orchestrator import model_routing as MR
    from orchestrator import rex_dispatch as RD

    assert RD.resolve_rex_session_name("PLT") == "chief-plt"
    assert RD.resolve_rex_session_name("DEN", "DEN-99", prefix="ops") == "ops-den-den-99"

    # Missing binary
    h_missing = RD.check_rex_server_health(rex_bin=str(tmp_path / "no-such-rex"), timeout_s=2)
    assert h_missing["healthy"] is False and h_missing["reason"] == "rex_binary_missing"

    # Health timeout & OSError & non-zero exit
    fake_bin = _make_exe(tmp_path / "bin-rex", "#!/usr/bin/env bash\nexit 0\n")
    h_to = RD.check_rex_server_health(
        rex_bin=str(fake_bin),
        timeout_s=2,
        runner=lambda cmd, timeout=5: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd, timeout)),
    )
    assert h_to["healthy"] is False and h_to["reason"] == "rex_health_timeout"

    h_os = RD.check_rex_server_health(
        rex_bin=str(fake_bin),
        timeout_s=2,
        runner=lambda cmd, timeout=5: (_ for _ in ()).throw(OSError("exec fail")),
    )
    assert h_os["healthy"] is False and h_os["reason"] == "rex_server_unreachable"

    h_rc = RD.check_rex_server_health(
        rex_bin=str(fake_bin),
        timeout_s=2,
        runner=lambda cmd, timeout=5: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="server down"),
    )
    assert h_rc["healthy"] is False and h_rc["reason"] == "rex_server_unreachable"

    # Disabled by config skips Rex health check
    routed = MR.compute_routing_decision(card_key="PLT-743", family="PLT", role="implementer", band="S2")
    plan_dis = RD.prepare_rex_dispatch(
        family="PLT",
        card_key="PLT-743",
        routing_decision=routed,
        rex_enabled=False,
    )
    assert plan_dis["mode"] == "direct_disabled" and plan_dis["env_updates"]["AGY_IN_REX"] == "0"

    # Broken debt store never stalls fallback
    class _BrokenDebt:
        def record_debt(self, **_kw):
            raise RuntimeError("pg down")

    rec = RD.record_rex_unavailable_debt(
        family="PLT",
        card_key="PLT-743",
        reason="rex_server_unreachable",
        debt_store=_BrokenDebt(),
    )
    assert rec is None

    # Wrapper bin env forwarded when healthy
    monkeypatch.setenv("AGY_IN_REX_BIN", str(REX_WRAPPER))
    plan_ok = RD.prepare_rex_dispatch(
        family="PLT",
        card_key="PLT-743",
        routing_decision=routed,
        rex_enabled=True,
        rex_health_checker=lambda: {"healthy": True, "reason": "ok", "rex_bin": str(fake_bin)},
    )
    assert plan_ok["mode"] == "rex_named_session"
    assert plan_ok["env_updates"]["AGY_IN_REX_BIN"] == str(REX_WRAPPER)
    assert plan_ok["env_updates"]["REX_BIN"] == str(fake_bin)

    # _resolve_rex_binary resolves via PATH and returns "" when absent
    monkeypatch.delenv("REX_BIN", raising=False)
    monkeypatch.setattr(RD.shutil, "which", lambda _n: str(fake_bin))
    assert RD._resolve_rex_binary() == str(fake_bin)
    monkeypatch.setattr(RD.shutil, "which", lambda _n: None)
    monkeypatch.setattr(RD.pathlib.Path, "expanduser", lambda self: tmp_path / "nonexistent-rex")
    assert RD._resolve_rex_binary() == ""

    # record_rex_unavailable_debt falls back to configured debt store and handles missing/broken config cleanly
    from orchestrator import config as cfg_mod
    from orchestrator import debt_escalation as DE

    cfg_debt = DE.DebtLedgerStore(tmp_path / "cfg-debt.jsonl")
    monkeypatch.setattr(cfg_mod, "load", lambda *_a, **_kw: {"release": {"store": "file"}})
    monkeypatch.setattr(DE, "open_debt_store", lambda *_a, **_kw: cfg_debt)
    rec2 = RD.record_rex_unavailable_debt(family="PLT", card_key="PLT-744", reason="rex_server_unreachable")
    assert rec2 is not None and rec2["debt_id"].startswith("DEBT-PLT-")
    monkeypatch.setattr(cfg_mod, "load", lambda *_a, **_kw: {})
    assert RD.record_rex_unavailable_debt(family="PLT", card_key="PLT-744", reason="rex_server_unreachable") is None
    monkeypatch.setattr(cfg_mod, "load", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("cfg err")))
    assert RD.record_rex_unavailable_debt(family="PLT", card_key="PLT-744", reason="rex_server_unreachable") is None


