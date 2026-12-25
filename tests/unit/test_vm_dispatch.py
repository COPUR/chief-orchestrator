"""TDD unit tests for ORCH-82: Portable Linux VM Chief Order Dispatch (UC-PLT-01 / PLT-FS-01 / PLT-F01)."""
from __future__ import annotations

import json
import pathlib
import subprocess
from unittest.mock import MagicMock

import pytest

from orchestrator import vm_dispatch


def _base_cfg(tmp_path: pathlib.Path, *, enabled: bool = True, families=None, released_cards=None, timeout_s: int = 30, create_hold_dir: bool = True) -> dict:
    secret_file = tmp_path / "etc" / "agent-host" / "kaneo-orchestrator.key"
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    secret_file.write_text("kaneo-super-secret-token-99999\n", encoding="utf-8")
    hold_dir = tmp_path / "locks"
    if create_hold_dir:
        hold_dir.mkdir(parents=True, exist_ok=True)
    return {
        "vm_dispatch": {
            "enabled": enabled,
            "script_path": "/opt/agent-host/bin/agy_dispatch.sh",
            "families": families if families is not None else ["DEN", "PLT"],
            "timeout_s": timeout_s,
            "result_dir": str(tmp_path / "agy-results"),
            "state_file": str(tmp_path / "state" / "idempotency.json"),
            "hold_dir": str(hold_dir),
            "kaneo_secret_file": str(secret_file),
            "kaneo_base_url": "http://127.0.0.1:5173",
            "released_cards": released_cards if released_cards is not None else [],
        }
    }


def _write_result(result_dir: pathlib.Path, name: str, payload: dict) -> pathlib.Path:
    result_dir.mkdir(parents=True, exist_ok=True)
    p = result_dir / name
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def test_happy_path_dispatches_inside_vm_and_records_ok_outcome(tmp_path):
    cfg = _base_cfg(tmp_path, enabled=True)
    result_file = _write_result(
        tmp_path / "agy-results",
        "DEN-20261224-083000.json",
        {
            "family": "DEN",
            "order": "~/grok-handover/orders/den-sample-order.md",
            "exit_code": 0,
            "conversation_id": "conv-den-123",
            "status": "ok",
            "result": {"structured_output": {"status": "done", "pr_url": "https://github.com/COPUR/chief-orchestrator/pull/1", "summary": "done"}},
        },
    )
    called_cmds = []

    def fake_runner(cmd, *, timeout):
        called_cmds.append((cmd, timeout))
        return subprocess.CompletedProcess(cmd, 0, stdout=str(result_file) + "\n", stderr="")

    kaneo_calls = []

    def fake_kaneo_post(base_url, api_key, card_key, comment_text):
        kaneo_calls.append({"base_url": base_url, "api_key": api_key, "card_key": card_key, "comment": comment_text})
        return {"ok": True}

    out = vm_dispatch.dispatch_vm_chief_order(
        cfg=cfg,
        family="DEN",
        order_path="~/grok-handover/orders/den-sample-order.md",
        card_key="ORCH-82",
        attempt_key="ORCH-82:den-sample-order.md:1",
        runner=fake_runner,
        kaneo_poster=fake_kaneo_post,
    )

    assert len(called_cmds) == 1
    cmd, timeout = called_cmds[0]
    assert cmd == ["/opt/agent-host/bin/agy_dispatch.sh", "DEN", "~/grok-handover/orders/den-sample-order.md"]
    assert timeout == 30
    assert out["status"] == "done"
    assert out["family"] == "DEN"
    assert out["exit_code"] == 0
    assert out["conversation_id"] == "conv-den-123"
    assert out["result_path"] == str(result_file)
    assert out["card_key"] == "ORCH-82"
    assert out["kaneo_recorded"] is True
    assert len(kaneo_calls) == 1
    comment = kaneo_calls[0]["comment"]
    assert "DEN" in comment
    assert "den-sample-order.md" in comment
    assert "status=done" in comment
    assert str(result_file) not in comment
    assert "TSİ" in comment or "+03:00" in comment


def test_unknown_family_fails_closed_without_invoking_dispatch(tmp_path):
    cfg = _base_cfg(tmp_path, enabled=True)
    runner = MagicMock()

    with pytest.raises(vm_dispatch.InvalidFamilyError):
        vm_dispatch.dispatch_vm_chief_order(
            cfg=cfg,
            family="UNKNOWN_FAM",
            order_path="~/grok-handover/orders/bad.md",
            card_key="ORCH-82",
            attempt_key="ORCH-82:bad.md:1",
            runner=runner,
        )

    runner.assert_not_called()


def test_nonzero_exit_code_or_non_ok_status_recorded_as_failure(tmp_path):
    cfg = _base_cfg(tmp_path, enabled=True)
    result_file = _write_result(
        tmp_path / "agy-results",
        "DEN-20261224-083100.json",
        {
            "family": "DEN",
            "order": "~/grok-handover/orders/den-fail.md",
            "exit_code": 1,
            "conversation_id": "conv-den-fail",
            "status": "failed",
            "result": {"error": "boom"},
        },
    )

    def fake_runner(cmd, *, timeout):
        return subprocess.CompletedProcess(cmd, 1, stdout=str(result_file) + "\n", stderr="err")

    kaneo_calls = []

    def fake_kaneo_post(base_url, api_key, card_key, comment_text):
        kaneo_calls.append(comment_text)
        return {"ok": True}

    with pytest.raises(vm_dispatch.VmDispatchFailure) as exc_info:
        vm_dispatch.dispatch_vm_chief_order(
            cfg=cfg,
            family="DEN",
            order_path="~/grok-handover/orders/den-fail.md",
            card_key="ORCH-82",
            attempt_key="ORCH-82:den-fail.md:1",
            runner=fake_runner,
            kaneo_poster=fake_kaneo_post,
        )

    assert exc_info.value.outcome["status"] == "failed"
    assert exc_info.value.outcome["exit_code"] == 1
    assert len(kaneo_calls) == 1
    assert "failed" in kaneo_calls[0]


def test_missing_result_json_file_treated_as_failure(tmp_path):
    cfg = _base_cfg(tmp_path, enabled=True)
    missing_path = tmp_path / "agy-results" / "DEN-missing.json"

    def fake_runner(cmd, *, timeout):
        return subprocess.CompletedProcess(cmd, 0, stdout=str(missing_path) + "\n", stderr="")

    with pytest.raises(vm_dispatch.MissingResultFileError) as exc_info:
        vm_dispatch.dispatch_vm_chief_order(
            cfg=cfg,
            family="DEN",
            order_path="~/grok-handover/orders/den-no-result.md",
            card_key="ORCH-82",
            attempt_key="ORCH-82:den-no-result.md:1",
            runner=fake_runner,
            kaneo_poster=lambda *a, **kw: {"ok": True},
        )

    assert exc_info.value.outcome["status"] == "failed"


def test_bounded_timeout_terminates_process_and_fails(tmp_path):
    cfg = _base_cfg(tmp_path, enabled=True, timeout_s=5)

    def hanging_runner(cmd, *, timeout):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

    with pytest.raises(vm_dispatch.DispatchTimeoutError) as exc_info:
        vm_dispatch.dispatch_vm_chief_order(
            cfg=cfg,
            family="DEN",
            order_path="~/grok-handover/orders/den-hang.md",
            card_key="ORCH-82",
            attempt_key="ORCH-82:den-hang.md:1",
            runner=hanging_runner,
            kaneo_poster=lambda *a, **kw: {"ok": True},
        )

    assert exc_info.value.outcome["status"] == "timeout"


def test_feature_flag_off_preserves_legacy_dry_run_behaviour(tmp_path):
    cfg = _base_cfg(tmp_path, enabled=False)
    runner = MagicMock()
    legacy_fn = MagicMock(return_value={"orders": "/tmp/o.md", "action": "would_send", "gui_lock": "acquired+released"})

    out = vm_dispatch.dispatch_vm_chief_order(
        cfg=cfg,
        family="DEN",
        order_path="~/grok-handover/orders/den-order.md",
        card_key="ORCH-82",
        attempt_key="ORCH-82:den-order.md:1",
        runner=runner,
        legacy_dispatch=legacy_fn,
    )

    runner.assert_not_called()
    legacy_fn.assert_called_once()
    assert out["action"] == "would_send"
    assert out["mode"] == "legacy_dry_run"


def test_idempotent_retry_same_key_does_not_dispatch_twice(tmp_path):
    cfg = _base_cfg(tmp_path, enabled=True)
    result_file = _write_result(
        tmp_path / "agy-results",
        "DEN-20261224-083200.json",
        {
            "family": "DEN",
            "order": "~/grok-handover/orders/den-order.md",
            "exit_code": 0,
            "conversation_id": "conv-idem-1",
            "status": "ok",
            "result": {"structured_output": {"status": "done", "pr_url": "https://github.com/COPUR/chief-orchestrator/pull/2", "summary": "done"}},
        },
    )
    runner = MagicMock(return_value=subprocess.CompletedProcess([], 0, stdout=str(result_file) + "\n", stderr=""))
    kaneo_poster = MagicMock(return_value={"ok": True})

    first = vm_dispatch.dispatch_vm_chief_order(
        cfg=cfg,
        family="DEN",
        order_path="~/grok-handover/orders/den-order.md",
        card_key="ORCH-82",
        attempt_key="ORCH-82:den-order.md:attempt-1",
        runner=runner,
        kaneo_poster=kaneo_poster,
    )
    second = vm_dispatch.dispatch_vm_chief_order(
        cfg=cfg,
        family="DEN",
        order_path="~/grok-handover/orders/den-order.md",
        card_key="ORCH-82",
        attempt_key="ORCH-82:den-order.md:attempt-1",
        runner=runner,
        kaneo_poster=kaneo_poster,
    )

    assert runner.call_count == 1
    assert kaneo_poster.call_count == 1
    assert second["idempotent_replay"] is True
    assert second["conversation_id"] == first["conversation_id"]
    assert second["status"] == "done"


def test_active_hold_or_stop_marker_blocks_dispatch_unless_released(tmp_path):
    cfg = _base_cfg(tmp_path, enabled=True)
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir(parents=True, exist_ok=True)
    (hold_dir / "DEN.hold").write_text("held by Ali\n", encoding="utf-8")
    runner = MagicMock()

    with pytest.raises(vm_dispatch.HoldBlockedError):
        vm_dispatch.dispatch_vm_chief_order(
            cfg=cfg,
            family="DEN",
            order_path="~/grok-handover/orders/den-held.md",
            card_key="ORCH-82",
            attempt_key="ORCH-82:den-held.md:1",
            runner=runner,
        )
    runner.assert_not_called()

    # Explicitly released by Ali -> allowed
    cfg_released = _base_cfg(tmp_path, enabled=True, released_cards=["ORCH-82"])
    result_file = _write_result(
        tmp_path / "agy-results",
        "DEN-released.json",
        {"family": "DEN", "order": "den-held.md", "exit_code": 0, "conversation_id": "c1", "status": "ok",
         "result": {"structured_output": {"status": "done", "pr_url": "https://github.com/COPUR/chief-orchestrator/pull/3"}}},
    )
    out = vm_dispatch.dispatch_vm_chief_order(
        cfg=cfg_released,
        family="DEN",
        order_path="~/grok-handover/orders/den-held.md",
        card_key="ORCH-82",
        attempt_key="ORCH-82:den-held.md:2",
        runner=lambda cmd, *, timeout: subprocess.CompletedProcess(cmd, 0, stdout=str(result_file) + "\n", stderr=""),
        kaneo_poster=lambda *a, **kw: {"ok": True},
    )
    assert out["status"] == "done"


def test_kaneo_comment_and_temporal_record_without_secret_leak(tmp_path, caplog):
    cfg = _base_cfg(tmp_path, enabled=True)
    secret_val = "kaneo-super-secret-token-99999"
    result_file = _write_result(
        tmp_path / "agy-results",
        "DEN-secret.json",
        {"family": "DEN", "order": "den-order.md", "exit_code": 0, "conversation_id": "c2", "status": "ok", "result": {"note": f"key={secret_val}"}},
    )
    comments = []

    def fake_kaneo_post(base_url, api_key, card_key, comment_text):
        assert api_key == secret_val
        comments.append(comment_text)
        return {"ok": True}

    with caplog.at_level("INFO"):
        out = vm_dispatch.dispatch_vm_chief_order(
            cfg=cfg,
            family="DEN",
            order_path="~/grok-handover/orders/den-order.md",
            card_key="ORCH-82",
            attempt_key="ORCH-82:den-order.md:secret-test",
            runner=lambda cmd, *, timeout: subprocess.CompletedProcess(cmd, 0, stdout=str(result_file) + "\n", stderr=""),
            kaneo_poster=fake_kaneo_post,
        )

    assert secret_val not in comments[0]
    assert secret_val not in json.dumps(out)
    assert secret_val not in caplog.text


def test_vm_portability_no_limactl_no_mac_paths_no_keychain(tmp_path):
    cfg = _base_cfg(tmp_path, enabled=True)
    cmd = vm_dispatch.build_dispatch_command(
        cfg=cfg,
        family="DEN",
        order_path="~/grok-handover/orders/den-order.md",
        conversation_id="conv-1",
    )
    assert isinstance(cmd, list)
    assert cmd[0] == "/opt/agent-host/bin/agy_dispatch.sh"
    assert cmd == ["/opt/agent-host/bin/agy_dispatch.sh", "DEN", "~/grok-handover/orders/den-order.md", "conv-1"]
    joined = " ".join(cmd)
    assert "limactl" not in joined
    assert "/Users/" not in joined
    assert "keychain" not in joined.lower()
    assert "security" not in joined.lower()

    # Reject Mac-only secret paths fail-closed
    bad_cfg = _base_cfg(tmp_path, enabled=True)
    bad_cfg["vm_dispatch"]["kaneo_secret_file"] = "/Users/ali/secret.key"
    with pytest.raises(vm_dispatch.PortabilityError):
        vm_dispatch.load_vm_secret(bad_cfg["vm_dispatch"]["kaneo_secret_file"])


# --- Round 2 TDD tests (Findings 1-5) ---

def test_finding4_missing_hold_dir_fails_closed(tmp_path):
    cfg = _base_cfg(tmp_path, enabled=True, create_hold_dir=False)
    runner = MagicMock()
    with pytest.raises(vm_dispatch.HoldBlockedError) as exc_info:
        vm_dispatch.dispatch_vm_chief_order(
            cfg=cfg,
            family="DEN",
            order_path="~/grok-handover/orders/den.md",
            card_key="ORCH-82",
            attempt_key="ORCH-82:den:missing-hold",
            runner=runner,
        )
    assert exc_info.value.outcome.get("status") == "blocked"
    runner.assert_not_called()


def test_finding5_default_families_include_agap_fbx_xbf():
    from orchestrator import config as _config
    fams = set(_config.DEFAULTS["vm_dispatch"]["families"])
    for expected in ("DEN", "PLT", "CON", "MSF", "OPF", "CBDC", "LEND", "ELMS", "AGAP", "FBX", "XBF"):
        assert expected in fams
    assert vm_dispatch.validate_family("AGAP", list(fams)) == "AGAP"
    assert vm_dispatch.validate_family("FBX", list(fams)) == "FBX"
    assert vm_dispatch.validate_family("XBF", list(fams)) == "XBF"


def test_finding2_kaneo_comment_uses_kaneo_client_with_content_and_task_id(tmp_path):
    from orchestrator import config as _config
    cfg = _base_cfg(tmp_path, enabled=True)
    cfg["kaneo"] = {
        **_config.DEFAULTS["kaneo"],
        "writes_enabled": True,
        "audit_file": str(tmp_path / "kaneo-audit.jsonl"),
    }
    result_file = _write_result(
        tmp_path / "agy-results",
        "PLT-kaneo.json",
        {"family": "PLT", "order": "ord.md", "exit_code": 0, "conversation_id": "c-k1", "status": "ok", "result": {}},
    )
    calls = []

    def fake_transport(method, path, body=None):
        calls.append((method, path, body))
        if method == "GET" and path == "/api/task/task-orch-82":
            return 200, {"id": "task-orch-82", "projectId": "jz60n9vjznpcmi3u0g63qngm", "number": 82}
        if method == "POST" and path == "/api/comment/task-orch-82":
            return 201, {"id": "cmt-1"}
        return 404, {}

    out = vm_dispatch.dispatch_vm_chief_order(
        cfg=cfg,
        family="PLT",
        order_path="ord.md",
        card_key="ORCH-82",
        attempt_key="ORCH-82:ord.md:kaneo-client",
        task_id="task-orch-82",
        runner=lambda cmd, *, timeout: subprocess.CompletedProcess(cmd, 0, stdout=str(result_file) + "\n", stderr=""),
        kaneo_transport=fake_transport,
    )
    assert out["kaneo_recorded"] is True
    assert out["kaneo_status"] == "commented"
    post_calls = [c for c in calls if c[0] == "POST"]
    assert len(post_calls) == 1
    assert post_calls[0][1] == "/api/comment/task-orch-82"
    assert "content" in post_calls[0][2]
    assert "PLT" in post_calls[0][2]["content"]


def test_finding3_missing_credential_reports_blocked_on_el_and_env_format(tmp_path):
    cfg = _base_cfg(tmp_path, enabled=True)
    cfg["vm_dispatch"]["kaneo_secret_file"] = str(tmp_path / "nonexistent.env")
    result_file = _write_result(
        tmp_path / "agy-results",
        "PLT-nocred.json",
        {"family": "PLT", "order": "ord.md", "exit_code": 0, "conversation_id": "c-nc", "status": "ok", "result": {}},
    )
    out = vm_dispatch.dispatch_vm_chief_order(
        cfg=cfg,
        family="PLT",
        order_path="ord.md",
        card_key="ORCH-82",
        attempt_key="ORCH-82:ord.md:nocred",
        task_id="task-orch-82",
        runner=lambda cmd, *, timeout: subprocess.CompletedProcess(cmd, 0, stdout=str(result_file) + "\n", stderr=""),
    )
    assert out["kaneo_recorded"] is False
    assert out["kaneo_status"] == "blocked-on-EL"

    # Also test .env format parsing
    env_file = tmp_path / "bot.env"
    env_file.write_text("KANEO_BASE_URL=http://127.0.0.1:5173\nKANEO_API_KEY=env-secret-key-42\n", encoding="utf-8")
    assert vm_dispatch.load_vm_secret(str(env_file)) == "env-secret-key-42"


def test_finding1_chief_workflow_wires_vm_dispatch_behind_flag(monkeypatch):
    import asyncio
    from orchestrator import workflows as W

    act_calls = []
    child_calls = []

    async def fake_act(fn, *args, **kw):
        act_calls.append((fn, args, kw))
        return {"status": "ok", "family": args[1], "card_key": args[3]}

    async def fake_child(fn, arg, **kw):
        child_calls.append((fn, arg, kw))
        return {"state": "done"}

    monkeypatch.setattr(W, "act", fake_act)
    monkeypatch.setattr(W.workflow, "execute_child_workflow", fake_child)
    monkeypatch.setattr(W.workflow, "uuid4", lambda: type("U", (), {"hex": "abcdef123456"})())

    wf = W.ChiefWorkflow()
    wf._vm_cfg = {"vm_dispatch": {"enabled": True}}
    wf.running = 1
    asyncio.run(wf._run_card({"card_key": "ORCH-82", "task_id": "task-82", "order_path": "/tmp/o.md"}, "PLT"))
    assert len(act_calls) == 1
    assert act_calls[0][0] is vm_dispatch.dispatch_vm_chief_order
    assert len(child_calls) == 0
    assert wf.board()["vm_dispatches"][0]["status"] == "ok"

    wf2 = W.ChiefWorkflow()
    wf2._vm_cfg = {"vm_dispatch": {"enabled": False}}
    wf2.running = 1
    asyncio.run(wf2._run_card({"card_key": "ORCH-82", "repo": "r"}, "PLT"))
    assert len(child_calls) == 1
    assert wf2.board()["vm_dispatches"] == []


# --- Round 3 TDD tests (Gaps 1-3) ---

def test_r3_gap1_default_kaneo_secret_file_and_vm_local_url():
    from orchestrator import config as _config
    vcfg = _config.DEFAULTS["vm_dispatch"]
    assert vcfg["kaneo_secret_file"] == "/etc/agent-host/kaneo-orchestrator.env"
    assert vcfg["kaneo_base_url"] == "http://127.0.0.1:5173"


def test_r3_gap2_orch_project_in_expected_owners_and_refusal_is_failure(tmp_path):
    from orchestrator import config as _config
    owners = _config.DEFAULTS["kaneo"]["expected_owners"]
    assert "u1opi2ouhqw9sotunoks4yvy" in owners
    assert owners["u1opi2ouhqw9sotunoks4yvy"]["project"] == "ORCH"

    # Refusal from KaneoClient (unconfigured project) must show as failure status, not silent success
    cfg = _base_cfg(tmp_path, enabled=True)
    cfg["kaneo"] = {**_config.DEFAULTS["kaneo"], "writes_enabled": False, "audit_file": str(tmp_path / "ka.jsonl")}
    result_file = _write_result(
        tmp_path / "agy-results",
        "PLT-refused.json",
        {"family": "PLT", "order": "ord.md", "exit_code": 0, "conversation_id": "c-r3", "status": "ok", "result": {}},
    )

    def refusing_transport(method, path, body=None):
        if method == "GET":
            return 200, {"id": "task-unknown", "projectId": "unconfigured-project-id", "number": 1}
        return 403, {"message": "forbidden"}

    out = vm_dispatch.dispatch_vm_chief_order(
        cfg=cfg,
        family="PLT",
        order_path="ord.md",
        card_key="UNK-1",
        attempt_key="UNK-1:ord.md:r3-refusal",
        task_id="task-unknown",
        runner=lambda cmd, *, timeout: subprocess.CompletedProcess(cmd, 0, stdout=str(result_file) + "\n", stderr=""),
        kaneo_transport=refusing_transport,
    )
    assert out["kaneo_recorded"] is False
    assert out["kaneo_status"].startswith("refused")


def test_r3_gap3_card_cannot_enable_vm_dispatch_when_worker_flag_off(monkeypatch):
    import asyncio
    from orchestrator import workflows as W

    act_calls = []
    child_calls = []

    async def fake_act(fn, *args, **kw):
        act_calls.append(fn)
        return {"status": "ok"}

    async def fake_child(fn, arg, **kw):
        child_calls.append(fn)
        return {"state": "done"}

    monkeypatch.setattr(W, "act", fake_act)
    monkeypatch.setattr(W.workflow, "execute_child_workflow", fake_child)
    monkeypatch.setattr(W.workflow, "uuid4", lambda: type("U", (), {"hex": "abcdef123456"})())

    # Worker config has vm_dispatch.enabled=False -> even if card sets vm_dispatch_enabled=True, must NOT call VM dispatch!
    wf = W.ChiefWorkflow()
    wf._vm_cfg = {"vm_dispatch": {"enabled": False}}
    wf.running = 1
    asyncio.run(wf._run_card({"card_key": "ORCH-82", "repo": "r", "vm_dispatch_enabled": True, "order_path": "/tmp/o.md"}, "PLT"))
    assert len(act_calls) == 0
    assert len(child_calls) == 1
