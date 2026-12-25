"""Locked journey (PLT-186 / UC-PLT-79): Dispatcher chief result status parsing and Kaneo transitions.

Read-only locked test (chmod 444): never edit, skip, xfail, or weaken.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orchestrator import vm_dispatch as VMD


def _cfg(tmp_path: Path) -> dict:
    holds = tmp_path / "holds"
    holds.mkdir(exist_ok=True)
    return {
        "vm_dispatch": {
            "enabled": True,
            "families": ["PLT"],
            "hold_dir": str(holds),
            "state_file": str(tmp_path / "idem.json"),
            "script_path": str(tmp_path / "agy_dispatch.sh"),
            "kaneo_secret_file": "",
        }
    }


def _run_dispatch(tmp_path: Path, result_payload, *, card_key="PLT-186", rc=0):
    order = tmp_path / "plt-186-order.md"
    order.write_text("order text\n", encoding="utf-8")
    res_file = tmp_path / f"res-{abs(hash(json.dumps(result_payload, sort_keys=True, default=str))) % 100000}.json"
    res_file.write_text(
        json.dumps({
            "family": "PLT",
            "order": str(order),
            "exit_code": rc,
            "conversation_id": "conv-186",
            "status": "ok" if rc == 0 else "failed",
            "result": result_payload,
        }),
        encoding="utf-8",
    )
    comments = []
    status_moves = []

    def runner(cmd, timeout):
        return subprocess.CompletedProcess(cmd, rc, stdout=str(res_file) + "\n", stderr="")

    def kaneo_tx(method, path, body=None):
        if method == "POST" and "/comment/" in path:
            comments.append(body.get("content", ""))
        elif method == "PUT" and "/status/" in path:
            status_moves.append(body.get("status", ""))
        return 200, {}

    out = VMD.dispatch_vm_chief_order(
        _cfg(tmp_path),
        "PLT",
        str(order),
        card_key=card_key,
        attempt_key=f"att-{res_file.name}",
        task_id="task-186",
        runner=runner,
        kaneo_transport=kaneo_tx,
    )
    return out, comments, status_moves


def test_locked_done_with_pr_moves_to_in_review_and_never_records_ok(tmp_path):
    out, comments, moves = _run_dispatch(
        tmp_path,
        {
            "structured_output": {
                "card": "PLT-186",
                "status": "done",
                "pr_url": "https://github.com/COPUR/chief-orchestrator/pull/99",
                "summary": "Implemented cleanly.",
            }
        },
    )
    assert out["status"] == "done" and out["status"] != "ok"
    assert out["pr_url"] == "https://github.com/COPUR/chief-orchestrator/pull/99"
    assert moves == ["in-review"]
    assert comments and "https://github.com/COPUR/chief-orchestrator/pull/99" in comments[0]
    assert str(tmp_path) not in comments[0], "VM paths must never appear in Kaneo comments"


def test_locked_blocked_even_with_pr_moves_to_decision_needed(tmp_path):
    out, comments, moves = _run_dispatch(
        tmp_path,
        {
            "structured_output": {
                "card": "PLT-186",
                "status": "blocked",
                "pr_url": "https://github.com/COPUR/chief-orchestrator/pull/99",
                "blocked_reason": "ci runner missing docker socket",
                "summary": "Blocked on CI.",
            }
        },
    )
    assert out["status"] == "blocked"
    assert moves == ["decision-needed"]
    assert comments and "ci runner missing docker socket" in comments[0]


def test_locked_done_without_pr_and_card_mismatch_do_not_count_as_done(tmp_path):
    out1, comments1, moves1 = _run_dispatch(
        tmp_path,
        {"structured_output": {"card": "PLT-186", "status": "done", "summary": "No PR opened."}},
    )
    assert out1["status"] != "done" and out1["status"] != "ok"
    assert "in-review" not in moves1 and "done" not in moves1
    assert comments1 and "PR: none" in comments1[0]

    out2, _c2, moves2 = _run_dispatch(
        tmp_path,
        {
            "structured_output": {
                "card": "PLT-999",
                "status": "done",
                "pr_url": "https://github.com/COPUR/chief-orchestrator/pull/99",
                "summary": "Wrong card.",
            }
        },
        card_key="PLT-186",
    )
    assert out2["status"] != "done" and "in-review" not in moves2


def test_locked_fallback_to_last_json_in_response_and_unknown_when_unparsable(tmp_path):
    out1, _c1, moves1 = _run_dispatch(
        tmp_path,
        {
            "response": (
                'Earlier note {"status":"failed"}\n'
                'Final: {"card":"PLT-186","status":"needs_decision","blocked_reason":"awaiting owner"}'
            )
        },
    )
    assert out1["status"] == "needs_decision"
    assert moves1 == ["decision-needed"]

    out2, _c2, moves2 = _run_dispatch(tmp_path, {"response": "plain text without json"})
    assert out2["status"] == "unknown"
    assert moves2 == []
