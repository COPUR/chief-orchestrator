"""LOCKED journey test #3 for PLT-169 (Gate A production boundaries). Written by Engineering Lead.
The chief copies this file byte-for-byte to tests/journey/test_gate_a_production_locked_journey.py and MUST NOT change it.
Its sha256 is recorded in the order; any change fails the gate. Locked tests 1 and 2
(sha256 41dcc7ea... and 0d42f2db...) stay unchanged and must pass.

Nothing is injected into the worker. Fakes exist only at the process boundary (fake sudo first on PATH) and the
HTTP boundary (a fake Kaneo server that exposes ONLY the real API shapes):
- GET /api/task/tasks/<projectId> -> {"data": {"columns": [{"tasks": [{"id", "number", ...}]}]}, "pagination": {}}
- POST /api/activity/comment -> 200
- every other path, including GET /api/project/<slug>/tasks, -> 404
- any request without header x-api-key equal to the key in the key file -> 401
The project id for family PLT comes from config kaneo.expected_owners (<projectId>: {project: PLT, ...}).
The key is available ONLY in a key file (env KANEO_ENV_FILE); KANEO_API_KEY is not set.

Also checked: the sudoers drop-in written by deploy/vm/setup-chief-workers.sh restricts the helper arguments to
the production approvals file, the installed helper refuses any other approvals path, and the gate-a worker
exposes orchestrator.gate_a_worker.redact_log_text(text) that removes home dirs, absolute paths and the
owner's name from log text.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml
from temporalio.testing import WorkflowEnvironment

REPO_ROOT = Path(__file__).resolve().parents[2]
TASK_ID = "task-plt-900"
PROJECT_ID = "projplt0000000000000001"
KEY = "locked-prod-key"

FAKE_SUDO = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["GATE_A_SUDO_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\n")
rest = [a for a in args if a not in ("-n", "-E", "-H")]
if not rest or Path(rest[0]).name != "gate-a-approve" or len(rest) != 4:
    sys.exit("fake sudo: refused")
p, key, sha = rest[1], rest[2], rest[3]
path = Path(p)
data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
if path.exists():
    os.chmod(path, 0o644)
data[key] = {"approved_by": "orchestrator-gate-a", "order_sha256": sha, "approved_at": "2026-12-25T00:00:00+00:00"}
path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
os.chmod(path, 0o444)
'''

REQUESTS: list[dict] = []


class _Kaneo(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = raw.decode(errors="replace")
        key = self.headers.get("x-api-key")
        REQUESTS.append({"method": self.command, "path": self.path, "body": body, "key_ok": key == KEY})
        if key != KEY:
            return self._send({"message": "unauthorized"}, 401)
        path = self.path.split("?")[0]
        if self.command == "GET" and path == "/api/task/tasks/" + PROJECT_ID:
            task = {"id": TASK_ID, "number": 900, "title": "fixture", "status": "to-do"}
            other = {"id": "task-plt-1", "number": 1, "title": "other", "status": "done"}
            return self._send({"data": {"id": PROJECT_ID, "slug": "PLT", "columns": [
                {"id": "c1", "tasks": [other]}, {"id": "c2", "tasks": [task]}]}, "pagination": {"total": 2}})
        if self.command == "POST" and path == "/api/activity/comment":
            if not isinstance(body, dict) or body.get("taskId") != TASK_ID:
                return self._send({"message": "task not found"}, 404)
            return self._send({"id": "comment-1"})
        return self._send({"message": "Not found"}, 404)

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle


def _draft(intake: Path) -> tuple[Path, str]:
    feature = intake / "plt" / "900_fixture.feature"
    feature.parent.mkdir(parents=True, exist_ok=True)
    feature.write_text("Feature: fixture\n  Scenario: ok\n    Given a fixture\n", encoding="utf-8")
    draft = intake / "plt-900-abcdef123456.md"
    draft.write_text(
        "ORDERS v2\nCard: PLT-900\nRepository: COPUR/chief-orchestrator\n"
        f"Feature file: {feature}\n"
        "- UseCaseId: UC-PLT-65\n- FeatureSetId: PLT-FS-16\n- FeatureId: PLT-F98\n",
        encoding="utf-8",
    )
    return draft, hashlib.sha256(draft.read_bytes()).hexdigest()


def test_locked_gate_a_production_kaneo_and_writer(tmp_path: Path) -> None:
    REQUESTS.clear()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Kaneo)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    loop = asyncio.new_event_loop()
    env = loop.run_until_complete(WorkflowEnvironment.start_local(namespace="agentops"))
    target = env.client.service_client.config.target_host

    intake = tmp_path / "intake"
    intake.mkdir()
    approvals = tmp_path / "order-approvals.json"
    approvals.write_text(json.dumps({"notes": "keep-me"}) + "\n", encoding="utf-8")
    os.chmod(approvals, 0o444)
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    (bindir / "sudo").write_text(FAKE_SUDO, encoding="utf-8")
    (bindir / "sudo").chmod(0o755)
    sudo_log = tmp_path / "sudo.log"
    keyfile = tmp_path / "kaneo-bot.env"
    keyfile.write_text("KANEO_BASE_URL=http://127.0.0.1\nKANEO_API_KEY=" + KEY + "\n", encoding="utf-8")

    cfg = tmp_path / "orchestrator.vm.yaml"
    cfg.write_text(yaml.safe_dump({
        "temporal": {"target": target, "namespace": "agentops"},
        "kaneo": {"expected_owners": {PROJECT_ID: {"project": "PLT", "agent": "platform-agent"}}},
        "gate_a": {
            "allow_stub": True,
            "roles": {
                "drafter": {"provider": "stub", "model": "other-drafter-model", "effort": "medium"},
                "gate_a_checker": {"provider": "stub", "model": "checker-model", "effort": "high"},
                "subagent_worker": {"provider": "stub", "model": "worker-model", "effort": "high"},
            },
        },
    }), encoding="utf-8")

    envp = dict(os.environ)
    envp.pop("KANEO_API_KEY", None)
    envp.update({
        "PATH": str(bindir) + ":" + os.environ.get("PATH", ""),
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "CHIEF_CONFIG": str(cfg),
        "GATE_A_INTAKE_DIR": str(intake),
        "GATE_A_APPROVALS_PATH": str(approvals),
        "GATE_A_SUDO_LOG": str(sudo_log),
        "KANEO_API_URL": "http://127.0.0.1:" + str(srv.server_address[1]),
        "KANEO_ENV_FILE": str(keyfile),
        "HOME": str(tmp_path),
    })
    out = open(tmp_path / "worker.out", "w")
    proc = subprocess.Popen([sys.executable, "-m", "orchestrator.gate_a_worker"], cwd=str(REPO_ROOT),
                            env=envp, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        time.sleep(4)
        assert proc.poll() is None, "entry point exited"
        draft, sha = _draft(intake)
        deadline = time.time() + 120
        while time.time() < deadline:
            if any(r["method"] == "POST" and r["path"].startswith("/api/activity/comment") for r in REQUESTS):
                break
            if proc.poll() is not None:
                break
            time.sleep(1)
        time.sleep(3)
        log_text = (tmp_path / "worker.out").read_text()
        assert proc.poll() is None, "worker stopped: " + log_text
        data = json.loads(approvals.read_text(encoding="utf-8"))
        assert data.get("PLT-900", {}).get("order_sha256") == sha, "not approved: " + str(data) + log_text
        assert sudo_log.exists(), "approval not written through sudo gate-a-approve"
        posts = [r for r in REQUESTS if r["method"] == "POST" and r["path"].split("?")[0] == "/api/activity/comment"]
        assert posts, "no comment POST: " + str(REQUESTS) + log_text
        assert any(r["key_ok"] and isinstance(r["body"], dict) and r["body"].get("taskId") == TASK_ID for r in posts), \
            "comment not posted with the key from the key file and the resolved task id: " + str(posts)
        assert any(r["method"] == "GET" and r["path"].split("?")[0] == "/api/task/tasks/" + PROJECT_ID for r in REQUESTS), \
            "card was not resolved through GET /api/task/tasks/<projectId>"
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
        out.close()
        loop.run_until_complete(env.shutdown())
        loop.close()
        srv.shutdown()


def _setup_text() -> str:
    return (REPO_ROOT / "deploy/vm/setup-chief-workers.sh").read_text(encoding="utf-8")


def test_locked_gate_a_sudoers_restricted_to_approvals_file() -> None:
    lines = [l.strip() for l in _setup_text().splitlines() if "NOPASSWD" in l and "gate-a-approve" in l]
    assert lines, "no sudoers rule for gate-a-approve in setup"
    for l in lines:
        after = l.split("gate-a-approve", 1)[1].strip()
        assert after.startswith("/etc/agent-host-agents/order-approvals.json"), \
            "sudoers rule does not restrict arguments to the approvals file: " + l


def test_locked_gate_a_helper_refuses_other_paths(tmp_path: Path) -> None:
    m = re.search(r"cat\s*>\s*/opt/agent-host/bin/gate-a-approve\s*<<'?EOF'?\n(.*?)\nEOF\n", _setup_text(), re.S)
    assert m, "helper heredoc not found in setup"
    helper = tmp_path / "gate-a-approve"
    src = m.group(1).replace('sys.path.insert(0, "/opt/agent-host/chief-orch-runtime/src")',
                             "sys.path.insert(0, " + repr(str(REPO_ROOT / "src")) + ")")
    helper.write_text(src + "\n", encoding="utf-8")
    other = tmp_path / "other.json"
    other.write_text("{}\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, str(helper), str(other), "PLT-900", "a" * 64],
                          capture_output=True, text=True, timeout=30,
                          env=dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src")))
    assert proc.returncode != 0, "helper accepted an approvals path other than the production approvals file"
    assert json.loads(other.read_text(encoding="utf-8")) == {}, "helper wrote a non-approvals file"


def test_locked_gate_a_log_redaction() -> None:
    from orchestrator import gate_a_worker as gw

    redact = getattr(gw, "redact_log_text", None)
    assert callable(redact), "gate_a_worker.redact_log_text missing"
    home = os.path.expanduser("~")
    owner_first, owner_last = "Ali", "\u00c7opur"
    text = ("draft " + home + "/grok-handover/orders/intake/plt-900.md failed in /opt/agent-host/chief-orch-runtime"
            " for " + owner_first + " " + owner_last + " and /Users/someone/x")
    out = redact(text)
    assert home not in out and "/grok-handover" not in out and "/opt/agent-host" not in out and "/Users/" not in out, out
    assert owner_first not in out and owner_last not in out and owner_last.lower() not in out.lower(), out
    assert "draft" in out and "failed" in out
