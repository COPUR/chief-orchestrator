"""Locked journey tests for PLT-252 (UC-PLT-135 / PLT-FS-86 / PLT-F185).

Revised for Issues-only write-back (v2 spec): @register_sink("github") on SinkPort,
real GitHub HTTP client (app_credential_ref only), single active agent label,
1 edited marker PR comment, post-merge completed close, ZeroKaneoGuardError wired
in vm_dispatch/workflows/gate_b, and idempotent SmartDock cutover seed script.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import json
import secrets
import threading
from typing import Any

import pytest


def _load_wb() -> Any:
    try:
        return importlib.import_module("orchestrator.intake.github_writeback")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.intake.github_writeback module: {exc}")


def _start_mock_github_state() -> tuple[ThreadingHTTPServer, str, dict[str, Any]]:
    state: dict[str, Any] = {
        "issues": {
            24: {"number": 24, "state": "open", "state_reason": None, "labels": ["ready-for-agent"]},
        },
        "comments": {24: []},
        "next_comment_id": 100,
        "next_issue_number": 50,
        "requests": [],
    }

    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode()) if n > 0 else {}

        def _send(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            state["requests"].append(("GET", self.path))
            if self.path.endswith("/issues/24"):
                return self._send(200, state["issues"][24])
            if self.path.endswith("/issues/24/comments"):
                return self._send(200, state["comments"][24])
            if "/issues?" in self.path or self.path.endswith("/issues"):
                return self._send(200, list(state["issues"].values()))
            return self._send(200, [])

        def do_POST(self) -> None:
            body = self._read_json()
            state["requests"].append(("POST", self.path, body))
            if self.path.endswith("/issues/24/comments"):
                cid = state["next_comment_id"]
                state["next_comment_id"] += 1
                rec = {"id": cid, "body": body.get("body", "")}
                state["comments"][24].append(rec)
                return self._send(201, rec)
            if self.path.endswith("/issues"):
                num = state["next_issue_number"]
                state["next_issue_number"] += 1
                rec = {"number": num, "title": body.get("title", ""), "body": body.get("body", ""), "state": "open", "labels": body.get("labels", [])}
                state["issues"][num] = rec
                state["comments"][num] = []
                return self._send(201, rec)
            return self._send(200, {})

        def do_PATCH(self) -> None:
            body = self._read_json()
            state["requests"].append(("PATCH", self.path, body))
            if "/issues/comments/" in self.path:
                cid = int(self.path.rsplit("/", 1)[-1])
                for clist in state["comments"].values():
                    for c in clist:
                        if c["id"] == cid:
                            c["body"] = body.get("body", c["body"])
                            return self._send(200, c)
                return self._send(404, {})
            if "/issues/" in self.path:
                num = int(self.path.rsplit("/", 1)[-1])
                iss = state["issues"][num]
                if "labels" in body:
                    iss["labels"] = list(body["labels"])
                if "state" in body:
                    iss["state"] = body["state"]
                if "state_reason" in body:
                    iss["state_reason"] = body["state_reason"]
                return self._send(200, iss)
            return self._send(200, {})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", state


def test_github_sink_single_label_marker_comment_and_post_merge_close_over_http() -> None:
    wb = _load_wb()
    from orchestrator.intake import ports

    assert ports.REGISTRY.get("sink", "github") is wb.GitHubSink
    assert issubclass(wb.GitHubSink, ports.SinkPort)

    srv, base_url, state = _start_mock_github_state()
    cfg = {
        "repo": "COPUR/SmartDock",
        "app_credential_ref": "github-app-default",
        "ready_label": "ready-for-agent",
        "status_labels": {
            "claimed": "agent-claimed",
            "in_progress": "agent-in-progress",
            "blocked": "agent-blocked",
        },
    }
    try:
        sink = wb.GitHubSink(
            http_client=wb.GitHubWriteHTTPClient(base_url=base_url, secret_reader=lambda r: f"tok-{r}")
        )
        # Claim replaces ready-for-agent with agent-claimed
        r_claim = sink.emit(cfg, item_id="SMD-24", issue_number=24, state="claimed")
        assert r_claim["ok"] is True
        assert state["issues"][24]["labels"] == ["agent-claimed"]

        # Execution replaces agent-claimed with agent-in-progress + 1 marker PR comment
        r_prog = sink.emit(cfg, item_id="SMD-24", issue_number=24, state="in_progress", pr_link="COPUR/SmartDock#88")
        assert r_prog["ok"] is True
        assert state["issues"][24]["labels"] == ["agent-in-progress"]
        assert len(state["comments"][24]) == 1
        assert "COPUR/SmartDock#88" in state["comments"][24][0]["body"]

        # Subsequent PR update edits the same marker comment in place (no duplicate)
        sink.emit(cfg, item_id="SMD-24", issue_number=24, state="in_progress", pr_link="COPUR/SmartDock#88", note="CI green")
        assert len(state["comments"][24]) == 1
        assert "CI green" in state["comments"][24][0]["body"]

        # Unmerged done is refused
        r_unmerged = sink.emit(cfg, item_id="SMD-24", issue_number=24, state="done", pr_link="COPUR/SmartDock#88", merge_sha="")
        assert r_unmerged["ok"] is False and r_unmerged["code"] == "pr_not_merged"
        assert state["issues"][24]["state"] == "open"

        # Merged done closes as completed and strips agent labels
        r_done = sink.emit(cfg, item_id="SMD-24", issue_number=24, state="done", pr_link="COPUR/SmartDock#88", merge_sha="9f8e7d6")
        assert r_done["ok"] is True
        assert state["issues"][24]["state"] == "closed"
        assert state["issues"][24]["state_reason"] == "completed"
        assert state["issues"][24]["labels"] == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_zero_kaneo_guard_wired_in_vm_dispatch_workflows_and_gate_b() -> None:
    wb = _load_wb()
    from orchestrator import gate_b, vm_dispatch, workflows

    called = False

    def _kaneo_op() -> str:
        nonlocal called
        called = True
        return "kaneo-ok"

    for mod in (vm_dispatch, workflows, gate_b):
        with pytest.raises(wb.ZeroKaneoGuardError):
            mod.guard_kaneo_io("github", "kaneo_write", _kaneo_op)
    assert called is False
    assert gate_b.guard_kaneo_io("kaneo", "kaneo_write", _kaneo_op) == "kaneo-ok"
    assert called is True


def test_cutover_seed_script_dry_run_default_writes_nothing() -> None:
    wb = _load_wb()
    from orchestrator.intake.adapters import github as gh

    srv, base_url, state = _start_mock_github_state()
    schema = f"chief_intake_cfg_t{secrets.token_hex(4)}"
    ledger = gh.PgClaimLedger(container="ah-acc-db", db="temporal", user="temporal", schema=schema)
    try:
        ledger.ensure_schema()
        cards = [
            {"card_key": "SMD-10", "title": "SMD-10: Specs", "body": "Specs body", "done": False, "pr_url": "https://github.com/COPUR/SmartDock/pull/1"},
            {"card_key": "SMD-12", "title": "SMD-12: Baseline", "body": "Held", "done": False, "held": True},
            {"card_key": "SMD-99", "title": "SMD-99: Done", "body": "Done", "done": True},
        ]
        client = wb.GitHubWriteHTTPClient(base_url=base_url, secret_reader=lambda r: f"tok-{r}")
        res = wb.run_smartdock_cutover_seed(
            cards=cards,
            client=client,
            ledger=ledger,
            repo="COPUR/SmartDock",
            slug="smartdock",
            cred_ref="github-app-default",
            apply=False,
        )
        assert res["dry_run"] is True
        assert len(res["planned_issues"]) == 2
        assert ledger.list_claims("smartdock") == []
        assert len(state["issues"]) == 1  # unchanged
    finally:
        srv.shutdown()
        srv.server_close()
        ledger.drop_test_schema()


def test_cutover_seed_script_apply_creates_one_issue_per_open_card_and_is_idempotent() -> None:
    wb = _load_wb()
    from orchestrator.intake.adapters import github as gh

    srv, base_url, state = _start_mock_github_state()
    schema = f"chief_intake_cfg_t{secrets.token_hex(4)}"
    ledger = gh.PgClaimLedger(container="ah-acc-db", db="temporal", user="temporal", schema=schema)
    try:
        ledger.ensure_schema()
        cards = [
            {"card_key": "SMD-10", "title": "SMD-10: Specs", "body": "Specs body", "done": False, "pr_url": "https://github.com/COPUR/SmartDock/pull/1"},
            {"card_key": "SMD-12", "title": "SMD-12: Baseline", "body": "Held", "done": False, "held": True},
            {"card_key": "SMD-24", "title": "SMD-24: Backlog", "body": "Open backlog", "done": False},
        ]
        client = wb.GitHubWriteHTTPClient(base_url=base_url, secret_reader=lambda r: f"tok-{r}")
        r1 = wb.run_smartdock_cutover_seed(
            cards=cards, client=client, ledger=ledger, repo="COPUR/SmartDock", slug="smartdock", cred_ref="github-app-default", apply=True
        )
        assert r1["dry_run"] is False and r1["created_issues"] == 3 and r1["seeded_claims"] == 2
        created = [iss for num, iss in state["issues"].items() if num >= 50]
        assert len(created) == 3
        for iss in created:
            assert "https://github.com/users/COPUR/projects/38" in iss["body"]
            assert "<!-- chief-cutover-seed:" in iss["body"]
            assert "ready-for-agent" not in iss["labels"]

        # Rerun --apply creates 0 duplicates
        r2 = wb.run_smartdock_cutover_seed(
            cards=cards, client=client, ledger=ledger, repo="COPUR/SmartDock", slug="smartdock", cred_ref="github-app-default", apply=True
        )
        assert r2["created_issues"] == 0 and r2["seeded_claims"] == 0
        assert len([iss for num, iss in state["issues"].items() if num >= 50]) == 3
        assert len(ledger.list_claims("smartdock")) == 2
    finally:
        srv.shutdown()
        srv.server_close()
        ledger.drop_test_schema()


def test_github_sink_masks_credentials_in_outbound_payload() -> None:
    wb = _load_wb()
    srv, base_url, state = _start_mock_github_state()
    try:
        sink = wb.GitHubSink(
            http_client=wb.GitHubWriteHTTPClient(base_url=base_url, secret_reader=lambda r: f"tok-{r}")
        )
        fake_tok = "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8"
        sink.emit(
            {
                "repo": "COPUR/SmartDock",
                "app_credential_ref": "github-app-default",
                "ready_label": "ready-for-agent",
                "status_labels": {"claimed": "agent-claimed", "in_progress": "agent-in-progress", "blocked": "agent-blocked"},
            },
            item_id="SMD-24",
            issue_number=24,
            state="blocked",
            note=f"Gate blocked with leaked {fake_tok}",
        )
        assert len(state["comments"][24]) == 1
        assert fake_tok not in state["comments"][24][0]["body"]
        assert "***MASKED***" in state["comments"][24][0]["body"]
    finally:
        srv.shutdown()
        srv.server_close()
