"""LOCKED journey test #2 for PLT-169 (Gate A defaults, nothing injected). Written by Engineering Lead.
The chief copies this file byte-for-byte to tests/journey/test_gate_a_defaults_locked_journey.py and MUST NOT change it.
Its sha256 is recorded in the order; any change fails the gate. The first locked test
(tests/journey/test_gate_a_locked_journey.py, sha256 41dcc7ea...) also stays unchanged and must pass.

This test exercises the PRODUCTION DEFAULTS of `python -m orchestrator.gate_a_worker`: no kaneo_comment and no
writer_cmd are injected. Fakes exist only at the process boundary (a fake `sudo` first on PATH) and the HTTP
boundary (a local fake Kaneo HTTP server).

Contract the implementation must satisfy:
- `python -m orchestrator.gate_a_worker` connects to Temporal using temporal.target / temporal.namespace from the
  config file named by CHIEF_CONFIG, starts the Temporal worker on task queue "gate-a" registering
  GateAAutomationWorkflow, runs watch_intake on the intake folder plus the 30-minute sweep, and keeps running.
- Intake folder: env GATE_A_INTAKE_DIR (production default ~/grok-handover/orders/intake).
  Approvals file: env GATE_A_APPROVALS_PATH (production default /etc/agent-host-agents/order-approvals.json).
- Default Kaneo callback posts a real comment through the linux-agent-bot Kaneo API:
  base URL from env KANEO_API_URL (default http://127.0.0.1:5173), API key from env KANEO_API_KEY, else from the
  env file named by KANEO_ENV_FILE (default /etc/agent-host/kaneo-linux-agent-bot.env, line KANEO_API_KEY=...).
  It resolves the card key (e.g. PLT-900) to the Kaneo task id and sends POST /api/activity/comment with JSON
  {"taskId": <task id>, "comment": <text>} and header x-api-key. The fake server answers
  GET /api/task/<id> and GET /api/project/<id>/tasks with task {"id": "task-plt-900", "number": 900}.
- Default approvals writer (no writer_cmd): runs `sudo -n /opt/agent-host/bin/gate-a-approve <approvals_path>
  <card_key> <order_sha256>`. It never writes the approvals file directly. If the privileged helper fails, the
  approval fails closed (no direct write fallback).
- deploy/vm/setup-chief-workers.sh installs root-owned /opt/agent-host/bin/gate-a-approve and a sudoers drop-in
  that lets only the gate-a worker user run only that helper (validated with visudo -c), and the helper only
  writes the approvals file.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml
from temporalio.testing import WorkflowEnvironment
import asyncio

REPO_ROOT = Path(__file__).resolve().parents[2]
TASK_ID = "task-plt-900"

FAKE_SUDO = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["GATE_A_SUDO_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\n")
rest = [a for a in args if a not in ("-n", "-E", "-H")]
if rest and rest[0] == "-u":
    rest = rest[2:]
if not rest or Path(rest[0]).name != "gate-a-approve" or len(rest) != 4:
    sys.exit("fake sudo: refused " + " ".join(args))
p, key, sha = rest[1], rest[2], rest[3]
path = Path(p)
data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
if path.exists():
    Path(str(path) + ".bak").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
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

    def _record(self):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = raw.decode(errors="replace")
        REQUESTS.append({"method": self.command, "path": self.path, "body": body,
                         "api_key": self.headers.get("x-api-key")})
        return body

    def do_GET(self):
        self._record()
        task = {"id": TASK_ID, "number": 900, "title": "PLT-900 fixture", "status": "to-do"}
        if "/tasks" in self.path:
            return self._send([task])
        if "/project" in self.path and "PLT" in self.path.upper():
            return self._send({"id": "proj-plt", "slug": "PLT", "tasks": [task]})
        if "/task/" in self.path:
            return self._send(task)
        return self._send({"data": [task], "tasks": [task]})

    def do_POST(self):
        self._record()
        return self._send({"id": "comment-1"})

    def do_PUT(self):
        self._record()
        return self._send({})


def _draft(intake: Path) -> tuple[Path, str]:
    intake.mkdir(parents=True, exist_ok=True)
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
    (intake / "plt-900-abcdef123456.card.md").write_text(
        "# PLT-900: fixture\n\nRepository: COPUR/chief-orchestrator\n\n## Use-case mapping\n"
        "- UseCaseId: UC-PLT-65\n- FeatureSetId: PLT-FS-16\n- FeatureId: PLT-F98\n"
        f"- Gherkin: {feature}\n",
        encoding="utf-8",
    )
    return draft, hashlib.sha256(draft.read_bytes()).hexdigest()


def test_locked_gate_a_defaults_entry_point(tmp_path: Path) -> None:
    REQUESTS.clear()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Kaneo)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    kaneo_url = f"http://127.0.0.1:{srv.server_address[1]}"

    async def start_temporal():
        return await WorkflowEnvironment.start_local(namespace="agentops")

    loop = asyncio.new_event_loop()
    env = loop.run_until_complete(start_temporal())
    target = env.client.service_client.config.target_host

    intake = tmp_path / "intake"
    intake.mkdir()
    approvals = tmp_path / "order-approvals.json"
    approvals.write_text(json.dumps({"notes": "keep-me", "PLT-1": {"approved_by": "Engineering Lead", "order_sha256": "1" * 64}}, indent=2) + "\n", encoding="utf-8")
    os.chmod(approvals, 0o444)

    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    sudo = bindir / "sudo"
    sudo.write_text(FAKE_SUDO, encoding="utf-8")
    sudo.chmod(0o755)
    sudo_log = tmp_path / "sudo.log"

    cfg = tmp_path / "orchestrator.vm.yaml"
    cfg.write_text(yaml.safe_dump({
        "temporal": {"target": target, "namespace": "agentops"},
        "gate_a": {
            "allow_stub": True,
            "intake_dir": str(intake),
            "approvals_path": str(approvals),
            "roles": {
                "drafter": {"provider": "stub", "model": "other-drafter-model", "effort": "medium"},
                "gate_a_checker": {"provider": "stub", "model": "checker-model", "effort": "high"},
                "subagent_worker": {"provider": "stub", "model": "worker-model", "effort": "high"},
            },
        },
    }), encoding="utf-8")

    envp = dict(os.environ)
    envp.update({
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "CHIEF_CONFIG": str(cfg),
        "GATE_A_INTAKE_DIR": str(intake),
        "GATE_A_APPROVALS_PATH": str(approvals),
        "GATE_A_SUDO_LOG": str(sudo_log),
        "KANEO_API_URL": kaneo_url,
        "KANEO_API_KEY": "locked-test-key",
        "HOME": str(tmp_path),
    })
    out = open(tmp_path / "worker.out", "w")
    proc = subprocess.Popen([sys.executable, "-m", "orchestrator.gate_a_worker"], cwd=str(REPO_ROOT),
                            env=envp, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        time.sleep(4)
        assert proc.poll() is None, "entry point exited instead of staying up: " + (tmp_path / "worker.out").read_text()
        draft, sha = _draft(intake)  # dropped AFTER start: proves the watcher/poll loop runs

        deadline = time.time() + 120
        approved = False
        while time.time() < deadline:
            try:
                data = json.loads(approvals.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            if "PLT-900" in data:
                approved = True
                break
            if proc.poll() is not None:
                break
            time.sleep(1)
        time.sleep(3)
        log_text = (tmp_path / "worker.out").read_text()
        assert proc.poll() is None, f"worker did not stay running (exit {proc.poll()}): {log_text}"
        data = json.loads(approvals.read_text(encoding="utf-8"))
        assert approved, f"draft dropped after start was not approved by the running worker: {data} {log_text}"
        assert data["PLT-900"]["order_sha256"] == sha
        assert data["notes"] == "keep-me" and "PLT-1" in data

        # approval went through the privileged writer (fake sudo at the process boundary)
        assert sudo_log.exists(), "approvals file changed without going through sudo gate-a-approve (direct write)"
        calls = [json.loads(l) for l in sudo_log.read_text(encoding="utf-8").splitlines() if l.strip()]
        assert any(any(Path(a).name == "gate-a-approve" for a in c) and str(approvals) in c and "PLT-900" in c
                   for c in calls), calls

        # Kaneo comment request sent through HTTP
        posts = [r for r in REQUESTS if r["method"] == "POST" and "comment" in r["path"]]
        assert posts, f"no Kaneo comment request sent by the default callback: {REQUESTS}"
        assert any(TASK_ID in (r["path"] + json.dumps(r["body"])) for r in posts), posts
        assert any(r["api_key"] == "locked-test-key" for r in posts), "comment not sent with the linux-agent-bot API key header"

        desc = loop.run_until_complete(env.client.get_workflow_handle(sha).describe())
        assert desc.task_queue == "gate-a"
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


def test_locked_gate_a_defaults_privileged_writer_wired_in_setup() -> None:
    setup = (REPO_ROOT / "deploy/vm/setup-chief-workers.sh").read_text(encoding="utf-8")
    assert "gate-a-approve" in setup, "setup does not install gate-a-approve"
    assert "sudoers" in setup, "setup does not install a sudoers rule for gate-a-approve"
    helper_files = [p for p in (REPO_ROOT / "deploy").rglob("*") if p.is_file() and "gate-a-approve" in p.name]
    unit = "\n".join(p.read_text(encoding="utf-8") for p in (REPO_ROOT / "deploy").rglob("*")
                     if p.is_file() and "gate-a" in p.name and p.suffix == ".service")
    assert "orchestrator.gate_a_worker" in unit
    src = (REPO_ROOT / "src/orchestrator/gate_a_worker.py").read_text(encoding="utf-8")
    assert "gate-a-approve" in src, "worker default writer does not reference the privileged gate-a-approve helper"
    assert helper_files or "gate-a-approve" in setup
