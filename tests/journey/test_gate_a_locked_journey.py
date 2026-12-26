"""LOCKED journey test for PLT-169 (Gate A dedicated control-plane worker). Written by Engineering Lead.
The chief copies this file byte-for-byte to tests/journey/test_gate_a_locked_journey.py and MUST NOT change it.
Its sha256 is recorded in the order; any change fails the gate.

Contract the implementation must satisfy:
- module orchestrator.gate_a_worker exposes:
    GATE_A_TASK_QUEUE == "gate-a"
    GATE_A_SWEEP_INTERVAL_S == 1800
    build_gate_a_worker(client, **overrides) -> temporalio Worker bound to task queue "gate-a" that registers
        GateAAutomationWorkflow and its activities (overrides may include intake_dir, approvals_path, config_path,
        kaneo_comment, writer_cmd).
    async def process_intake_once(client, *, intake_dir, approvals_path, config_path, kaneo_comment=None,
        writer_cmd=None) -> list[dict]: starts GateAAutomationWorkflow on task queue "gate-a" for every draft
        (*.md, not *.card.md, not ._*) in intake_dir whose sha256 is not yet approved; workflow id == draft sha256;
        waits for completion; returns one record per draft with at least {"workflow_id", "task_queue", "status"}.
        kaneo_comment=None means the worker's default Kaneo comment callback is used.
    async def watch_intake(client, *, intake_dir, approvals_path, config_path, ...) -> None: reacts to new drafts
        landing in intake_dir (event watcher) and runs a sweep every GATE_A_SWEEP_INTERVAL_S seconds.
    main entry point: python -m orchestrator.gate_a_worker
- the approvals writer is a privileged helper invoked with explicit inputs (approvals path, card key, order sha256);
  writer_cmd overrides the helper command (tests use a stub helper that records its argv and writes the entry).
- role config lives under gate_a.roles in the orchestrator config; provider "stub" is allowed only when
  gate_a.allow_stub is true (tests); an unknown provider fails closed.
- repo contains a systemd unit for chief-orch-worker@gate-a under deploy/ that runs orchestrator.gate_a_worker,
  and deploy/vm/setup-chief-workers.sh installs it.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest
import yaml
from temporalio.api.enums.v1 import EventType
from temporalio.testing import WorkflowEnvironment

REPO_ROOT = Path(__file__).resolve().parents[2]

STUB_HELPER = r'''
import json, os, sys
from pathlib import Path
p, key, sha = sys.argv[1], sys.argv[2], sys.argv[3]
log = os.environ["GATE_A_WRITER_LOG"]
with open(log, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
path = Path(p)
data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
if path.exists():
    Path(str(path) + ".bak").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
data[key] = {"approved_by": "orchestrator-gate-a", "order_sha256": sha, "approved_at": "2026-12-25T00:00:00+00:00"}
path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
os.chmod(path, 0o444)
'''


def _config(tmp: Path, provider: str, *, allow_stub: bool) -> Path:
    cfg = {
        "gate_a": {
            "allow_stub": allow_stub,
            "roles": {
                "drafter": {"provider": "stub", "model": "drafter-model", "effort": "medium"},
                "gate_a_checker": {"provider": provider, "model": "checker-model", "effort": "high"},
                "subagent_worker": {"provider": provider, "model": "worker-model", "effort": "high"},
            },
        }
    }
    if provider == "stub":
        cfg["gate_a"]["roles"]["drafter"] = {"provider": "stub", "model": "other-drafter-model", "effort": "medium"}
    p = tmp / f"config-{provider}.yaml"
    p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return p


def _draft(intake: Path, name: str = "plt-900-abcdef123456.md") -> tuple[Path, str]:
    intake.mkdir(parents=True, exist_ok=True)
    feature = intake / "plt" / "900_fixture.feature"
    feature.parent.mkdir(parents=True, exist_ok=True)
    feature.write_text("Feature: fixture\n  Scenario: ok\n    Given a fixture\n", encoding="utf-8")
    draft = intake / name
    draft.write_text(
        "ORDERS v2\nCard: PLT-900\nRepository: COPUR/chief-orchestrator\n"
        f"Feature file: {feature}\n"
        "- UseCaseId: UC-PLT-65\n- FeatureSetId: PLT-FS-16\n- FeatureId: PLT-F98\n",
        encoding="utf-8",
    )
    (intake / (name[:-3] + ".card.md")).write_text(
        "# PLT-900: fixture\n\nRepository: COPUR/chief-orchestrator\n\n## Use-case mapping\n"
        "- UseCaseId: UC-PLT-65\n- FeatureSetId: PLT-FS-16\n- FeatureId: PLT-F98\n"
        f"- Gherkin: {feature}\n"
        "- WorkflowIdPattern: /plt/gate-a-automation/automated-gate-a-governance/mvp-1/x/v01/y\n",
        encoding="utf-8",
    )
    return draft, hashlib.sha256(draft.read_bytes()).hexdigest()


def _approvals(tmp: Path) -> Path:
    p = tmp / "order-approvals.json"
    p.write_text(json.dumps({"notes": "keep-me", "PLT-1": {"approved_by": "Engineering Lead", "order_sha256": "1" * 64}}, indent=2) + "\n", encoding="utf-8")
    os.chmod(p, 0o444)
    return p


def _helper(tmp: Path) -> Path:
    h = tmp / "stub-writer.py"
    h.write_text(STUB_HELPER, encoding="utf-8")
    return h


async def _started_on_queue(client, workflow_id: str) -> str:
    desc = await client.get_workflow_handle(workflow_id).describe()
    return desc.task_queue


def test_locked_gate_a_journey_stub_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from orchestrator import gate_a_worker as gw

    intake = tmp_path / "intake"
    draft, sha = _draft(intake)
    approvals = _approvals(tmp_path)
    helper = _helper(tmp_path)
    log = tmp_path / "writer.log"
    monkeypatch.setenv("GATE_A_WRITER_LOG", str(log))
    cfg = _config(tmp_path, "stub", allow_stub=True)
    comments: list[tuple[str, str]] = []

    async def run() -> None:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            worker = gw.build_gate_a_worker(
                env.client,
                intake_dir=str(intake),
                approvals_path=str(approvals),
                config_path=str(cfg),
                kaneo_comment=lambda k, c: comments.append((k, c)),
                writer_cmd=[sys.executable, str(helper)],
            )
            assert gw.GATE_A_TASK_QUEUE == "gate-a"
            async with worker:
                results = await asyncio.wait_for(
                    gw.process_intake_once(
                        env.client,
                        intake_dir=str(intake),
                        approvals_path=str(approvals),
                        config_path=str(cfg),
                        kaneo_comment=lambda k, c: comments.append((k, c)),
                        writer_cmd=[sys.executable, str(helper)],
                    ),
                    timeout=120,
                )
            assert results, "no draft processed"
            assert all(r["task_queue"] == "gate-a" for r in results)
            assert await _started_on_queue(env.client, sha) == "gate-a"
            hist = await env.client.get_workflow_handle(sha).fetch_history()
            names = {
                e.activity_task_scheduled_event_attributes.activity_type.name
                for e in hist.events
                if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
            }
            assert any("gate_a" in n for n in names), f"checklist activity not scheduled: {names}"

    asyncio.run(run())

    assert log.exists(), "approval was not written through the privileged writer helper"
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(str(approvals) in c and "PLT-900" in c for c in calls), calls
    data = json.loads(approvals.read_text(encoding="utf-8"))
    assert data["PLT-900"]["approved_by"] == "orchestrator-gate-a"
    assert data["PLT-900"]["order_sha256"] == sha
    assert data["notes"] == "keep-me" and "PLT-1" in data
    assert Path(str(approvals) + ".bak").exists(), "writer did not back up the approvals file"
    assert stat.S_IMODE(approvals.stat().st_mode) == 0o444
    assert comments and any("PLT-900" in (k + c) for k, c in comments), "Kaneo comment callback not called"


def test_locked_gate_a_journey_unknown_provider_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from orchestrator import gate_a_worker as gw

    assert callable(getattr(gw, "process_intake_once", None)) and callable(getattr(gw, "build_gate_a_worker", None))

    intake = tmp_path / "intake"
    draft, sha = _draft(intake)
    approvals = _approvals(tmp_path)
    helper = _helper(tmp_path)
    log = tmp_path / "writer.log"
    monkeypatch.setenv("GATE_A_WRITER_LOG", str(log))
    cfg = _config(tmp_path, "no-such-provider", allow_stub=False)
    comments: list[tuple[str, str]] = []

    async def run() -> None:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            worker = gw.build_gate_a_worker(
                env.client,
                intake_dir=str(intake),
                approvals_path=str(approvals),
                config_path=str(cfg),
                kaneo_comment=lambda k, c: comments.append((k, c)),
                writer_cmd=[sys.executable, str(helper)],
            )
            async with worker:
                try:
                    await asyncio.wait_for(
                        gw.process_intake_once(
                            env.client,
                            intake_dir=str(intake),
                            approvals_path=str(approvals),
                            config_path=str(cfg),
                            kaneo_comment=lambda k, c: comments.append((k, c)),
                            writer_cmd=[sys.executable, str(helper)],
                        ),
                        timeout=120,
                    )
                except Exception:
                    pass

    asyncio.run(run())
    data = json.loads(approvals.read_text(encoding="utf-8"))
    assert "PLT-900" not in data, "unknown provider must not approve"
    assert not log.exists(), "unknown provider must not reach the approvals writer"


def test_locked_gate_a_stub_rejected_outside_tests(tmp_path: Path) -> None:
    from orchestrator import gate_a_worker as gw

    assert callable(getattr(gw, "process_intake_once", None)) and callable(getattr(gw, "build_gate_a_worker", None))

    cfg = _config(tmp_path, "stub", allow_stub=False)
    intake = tmp_path / "intake"
    _draft(intake)
    approvals = _approvals(tmp_path)

    async def run() -> None:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            try:
                await asyncio.wait_for(
                    gw.process_intake_once(
                        env.client,
                        intake_dir=str(intake),
                        approvals_path=str(approvals),
                        config_path=str(cfg),
                        kaneo_comment=lambda k, c: None,
                    ),
                    timeout=60,
                )
            except Exception:
                pass

    asyncio.run(run())
    assert "PLT-900" not in json.loads(approvals.read_text(encoding="utf-8")), "stub provider allowed outside tests"


def test_locked_gate_a_unit_and_setup_wired() -> None:
    units = [p for p in (REPO_ROOT / "deploy").rglob("*") if p.is_file() and "gate-a" in p.name]
    assert units, "no systemd unit for chief-orch-worker@gate-a under deploy/"
    text = "\n".join(p.read_text(encoding="utf-8") for p in units)
    assert "orchestrator.gate_a_worker" in text
    setup = (REPO_ROOT / "deploy/vm/setup-chief-workers.sh").read_text(encoding="utf-8")
    assert "chief-orch-worker@gate-a" in setup
    assert any(p.name in setup for p in units) or "gate-a" in setup
    import orchestrator.gate_a_worker as gw

    assert gw.GATE_A_SWEEP_INTERVAL_S == 1800
    assert callable(getattr(gw, "watch_intake", None)), "event watcher entry missing"
    assert (REPO_ROOT / "src/orchestrator/gate_a_worker.py").read_text(encoding="utf-8").count("__main__") >= 1
