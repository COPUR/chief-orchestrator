"""Locked journey (UC-PLT-80 / PLT-FS-31 / PLT-F125): Gate A worker resilience.

Behaviour-based contract through the public interface (zero network, zero real
Temporal or Kaneo — fakes only). Copy byte-for-byte to
`tests/journey/test_gate_a_worker_resilience_locked_journey.py` with mode 0444.
Never edit, delete, skip, xfail, or weaken this file.

Required public interface under `orchestrator.gate_a_worker` and
`orchestrator.gate_a_automation`:
1. `process_intake_once(client, *, intake_dir, approvals_path, config_path,
   kaneo_comment=None, writer_cmd=None, wait=True) -> list[dict]`
   - Parses `Card: <PROJ>-<N>` (`N >= 1`) both on its own line and inline in
     pipe-separated `ORDERS v2 | ... | Card: <PROJ>-<N> | ...` headers; falls
     back to filename key (`<family>-<number>-<hash>.md`, `number >= 1`) only
     when it agrees with the draft header family; never fabricates `<PROJ>-0`.
   - Skips non-order markdown files. For order drafts with a missing or
     unparseable card id, starts no workflow and fails fast on the first
     attempt with `status == "needs_refinement"` and a non-empty `reason`
     without blocking later drafts.
   - Starts each valid unapproved draft via `client.start_workflow(...)` on
     `GATE_A_TASK_QUEUE` (`"gate-a"`) with `id == draft_sha256`.
   - Catches `WorkflowAlreadyStartedError` cleanly (no traceback logged, no
     duplicate start, records `status == "ALREADY_RUNNING"`).
   - When `wait=False`, returns immediately after starting all valid drafts
     without awaiting workflow handles.
   - When `wait=True`, starts all valid drafts first and awaits handles with
     per-draft error isolation so a terminated/failed workflow never crashes
     the pass or blocks later drafts.
2. `watch_intake(client, *, intake_dir, approvals_path, config_path, ...,
   poll_interval_s=1.0, stop_event=None) -> None`
   - Dispatches workflows non-blockingly (`wait=False`) so one stuck or
     terminated workflow never blocks later drafts or crashes the worker.
3. `KaneoCardNotFoundError` and `UnparseableCardIdError` (exported from
   `orchestrator.gate_a_automation` and re-exported from
   `orchestrator.gate_a_worker`), `GATE_A_ACTIVITY_RETRY_POLICY`
   (`1 <= maximum_attempts <= 3` and `"KaneoCardNotFoundError"`,
   `"UnparseableCardIdError"`, `"PermissionError"`, `"KaneoAuthError"` in
   `non_retryable_error_types`), `_resolve_kaneo_task_id` raising
   `KaneoCardNotFoundError` on missing card or HTTP 404, and
   `run_gate_a_activity` recording `status == "CARD_MISSING"` /
   `outcome == "card_missing"` on missing card and `status == "needs_refinement"`
   / `outcome == "needs_refinement"` with non-empty `reason` on the first
   attempt for missing/unparseable `card_key` (return value + `report_path`
   JSONL when set) without calling Kaneo or retrying.
4. `_load_kaneo_api_key(env)` falling back to `CREDENTIALS_DIRECTORY/kaneo_bot_env`
   when the configured key file exists but is unreadable (`PermissionError`),
   logging no secrets or paths; `redact_log_text(text)` redacting secrets and
   absolute paths.
5. `_run_main()` exiting with code `0` promptly on `SIGTERM`, and
   `deploy/vm/chief-orch-worker@gate-a.service` setting `TimeoutStopSec`,
   `KillMode`, `StartLimitBurst`, and `StartLimitIntervalSec`.
6. Provider-agnostic implementation: no hard-coded model or provider brand names
   in `src/orchestrator/gate_a_*.py`.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import io
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
from pathlib import Path
from typing import Any

import pytest
import yaml
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import TerminatedError, WorkflowAlreadyStartedError


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "src" / "orchestrator").is_dir() and (parent / "config").is_dir():
            return parent
    return Path.cwd()


def _gate_a_worker():
    return importlib.import_module("orchestrator.gate_a_worker")


def _gate_a_automation():
    return importlib.import_module("orchestrator.gate_a_automation")


def _write_cfg(tmp_path: Path) -> Path:
    cfg = {
        "temporal": {"target": f"{'127.0.0.1'}:{7233}", "namespace": "agentops"},
        "kaneo": {
            "expected_owners": {
                "proj-con-synth-01": {"project": "CON", "user_id": "uid-con", "agent": "consent-agent"},
                "proj-elms-synth-01": {"project": "ELMS", "user_id": "uid-elms", "agent": "lending-agent"},
                "proj-plt-synth-01": {"project": "PLT", "user_id": "uid-plt", "agent": "platform-agent"},
            }
        },
        "gate_a": {
            "allow_stub": True,
            "roles": {
                "drafter": {"provider": "stub", "model": "role-drafter-a", "effort": "medium"},
                "gate_a_checker": {"provider": "stub", "model": "role-checker-b", "effort": "high"},
                "subagent_worker": {"provider": "stub", "model": "role-worker-c", "effort": "high"},
            },
        },
    }
    p = tmp_path / "orchestrator.yaml"
    p.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return p


def _write_approvals(tmp_path: Path) -> Path:
    p = tmp_path / "order-approvals.json"
    p.write_text(json.dumps({}, indent=2) + "\n", encoding="utf-8")
    return p


def _write_valid_draft(intake: Path, filename: str, card_key: str, *, repo: str = "COPUR/chief-orchestrator") -> tuple[Path, str]:
    intake.mkdir(parents=True, exist_ok=True)
    feat = intake / f"{card_key.lower()}.feature"
    feat.write_text(f"Feature: {card_key}\n  Scenario: ok\n    Given ready\n", encoding="utf-8")
    p = intake / filename
    p.write_text(
        f"ORDERS v2 | Family: chief-plt | Repository: {repo} | Card: {card_key}\n"
        f"Card: {card_key}\n"
        f"Repository: {repo}\n"
        f"Feature file: {feat}\n",
        encoding="utf-8",
    )
    return p, hashlib.sha256(p.read_bytes()).hexdigest()


class _FakeHandle:
    def __init__(self, wf_id: str, *, result: Any = None, exc: BaseException | None = None, block_forever: bool = False):
        self.id = wf_id
        self._result = result
        self._exc = exc
        self._block_forever = block_forever
        self.result_awaited = False

    async def result(self) -> Any:
        self.result_awaited = True
        if self._block_forever:
            await asyncio.sleep(300)
        if self._exc is not None:
            raise self._exc
        return self._result


class _FakeTemporalClient:
    """In-memory fake Temporal client supporting start_workflow and rejecting blocking execute_workflow."""

    def __init__(
        self,
        *,
        already_started_ids: set[str] | None = None,
        handles_by_id: dict[str, _FakeHandle] | None = None,
        forbid_execute_workflow: bool = True,
        on_start: Any = None,
    ):
        self.already_started_ids = set(already_started_ids or ())
        self.handles_by_id = dict(handles_by_id or {})
        self.forbid_execute_workflow = forbid_execute_workflow
        self.on_start = on_start
        self.started: list[dict[str, Any]] = []
        self.start_attempts: list[str] = []

    async def execute_workflow(self, *args: Any, **kwargs: Any) -> Any:
        if self.forbid_execute_workflow:
            raise AssertionError("execute_workflow must not be used; use non-blocking start_workflow")
        raise RuntimeError("unexpected execute_workflow call")

    async def start_workflow(self, workflow_fn: Any, arg: Any, *, id: str, task_queue: str, **kwargs: Any) -> _FakeHandle:
        self.start_attempts.append(id)
        if id in self.already_started_ids:
            raise WorkflowAlreadyStartedError(id, "GateAAutomationWorkflow")
        self.started.append({"id": id, "task_queue": task_queue, "arg": arg})
        if self.on_start is not None:
            self.on_start(id)
        return self.handles_by_id.get(id, _FakeHandle(id, result={"status": "APPROVED", "card_key": arg.draft.card_key}))


# 1. Restart with workflow already running stays active, logs no traceback, starts no duplicate, processes later drafts
def test_locked_restart_already_started_workflow_does_not_crash_or_duplicate(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    gw = _gate_a_worker()
    cfg = _write_cfg(tmp_path)
    approvals = _write_approvals(tmp_path)
    intake = tmp_path / "intake"
    _, sha_existing = _write_valid_draft(intake, "01-plt-901.md", "PLT-901")
    _, sha_new = _write_valid_draft(intake, "02-plt-902.md", "PLT-902")

    client = _FakeTemporalClient(already_started_ids={sha_existing})
    caplog.set_level(logging.INFO)

    results = asyncio.run(
        gw.process_intake_once(
            client,
            intake_dir=intake,
            approvals_path=approvals,
            config_path=cfg,
            kaneo_comment=lambda k, c: None,
            wait=False,
        )
    )

    assert client.start_attempts.count(sha_existing) == 1
    assert [s["id"] for s in client.started] == [sha_new]
    assert client.started[0]["task_queue"] == gw.GATE_A_TASK_QUEUE
    by_id = {r["workflow_id"]: r for r in results}
    assert sha_existing in by_id
    assert str(by_id[sha_existing]["status"]).upper() in {"ALREADY_RUNNING", "SKIPPED_ALREADY_RUNNING"}
    assert sha_new in by_id
    assert "Traceback" not in caplog.text


# 2. Watcher starts workflows non-blockingly and survives terminated workflows without blocking later drafts
def test_locked_watcher_non_blocking_and_survives_terminated_workflow(tmp_path: Path) -> None:
    gw = _gate_a_worker()
    cfg = _write_cfg(tmp_path)
    approvals = _write_approvals(tmp_path)
    intake = tmp_path / "intake"
    _, sha_stuck = _write_valid_draft(intake, "01-plt-911.md", "PLT-911")
    _, sha_later = _write_valid_draft(intake, "02-plt-912.md", "PLT-912")

    # (a) watch_intake must NOT block awaiting handle.result() for sha_stuck
    blocking_handle = _FakeHandle(sha_stuck, block_forever=True)
    later_handle = _FakeHandle(sha_later, result={"status": "APPROVED", "card_key": "PLT-912"})
    stop_event = asyncio.Event()
    started_in_watch: list[str] = []

    def _mark_and_stop(wf_id: str) -> None:
        started_in_watch.append(wf_id)
        if len(started_in_watch) >= 2:
            stop_event.set()

    watch_client = _FakeTemporalClient(
        handles_by_id={sha_stuck: blocking_handle, sha_later: later_handle},
        on_start=_mark_and_stop,
    )

    async def _run_watch() -> None:
        await asyncio.wait_for(
            gw.watch_intake(
                watch_client,
                intake_dir=intake,
                approvals_path=approvals,
                config_path=cfg,
                kaneo_comment=lambda k, c: None,
                poll_interval_s=0.05,
                stop_event=stop_event,
            ),
            timeout=2.0,
        )

    asyncio.run(_run_watch())
    assert set(started_in_watch) == {sha_stuck, sha_later}
    assert blocking_handle.result_awaited is False, "watcher must not synchronously await workflow completion"

    # (b) waiting pass isolates a terminated workflow error so worker does not crash and later draft completes
    terminated_err = WorkflowFailureError(cause=TerminatedError("workflow execution terminated"))
    term_handle = _FakeHandle(sha_stuck, exc=terminated_err)
    ok_handle = _FakeHandle(sha_later, result={"status": "APPROVED", "card_key": "PLT-912"})
    wait_client = _FakeTemporalClient(handles_by_id={sha_stuck: term_handle, sha_later: ok_handle})

    wait_results = asyncio.run(
        gw.process_intake_once(
            wait_client,
            intake_dir=intake,
            approvals_path=approvals,
            config_path=cfg,
            kaneo_comment=lambda k, c: None,
            wait=True,
        )
    )
    by_id = {r["workflow_id"]: r for r in wait_results}
    assert sha_stuck in by_id and sha_later in by_id
    assert str(by_id[sha_later]["status"]).upper() == "APPROVED"
    assert str(by_id[sha_stuck]["status"]).upper() in {"TERMINATED", "FAILED", "ERROR"}


# 3. Non-order files and unparseable card keys (which previously resolved as *-0) are skipped before starting workflows
def test_locked_non_order_and_unparseable_card_keys_skipped_without_starting_workflows(tmp_path: Path) -> None:
    gw = _gate_a_worker()
    cfg = _write_cfg(tmp_path)
    approvals = _write_approvals(tmp_path)
    intake = tmp_path / "intake"
    intake.mkdir(parents=True, exist_ok=True)

    (intake / "01-example-item.md").write_text("# Example Showcase Item\nPlain notes, not an order.\n", encoding="utf-8")
    (intake / "02-plt-tbd-order.md").write_text("ORDERS v2 | Card: PLT-TBD\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    (intake / "03-plt-zero-order.md").write_text("ORDERS v2 | Card: PLT-0\nCard: PLT-0\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    _, sha_valid = _write_valid_draft(intake, "04-plt-920.md", "PLT-920")

    client = _FakeTemporalClient()
    asyncio.run(
        gw.process_intake_once(
            client,
            intake_dir=intake,
            approvals_path=approvals,
            config_path=cfg,
            kaneo_comment=lambda k, c: None,
            wait=False,
        )
    )

    assert [s["id"] for s in client.started] == [sha_valid], "only valid order drafts may start Gate A workflows"
    assert client.started[0]["arg"].draft.card_key == "PLT-920"


# 4. Missing Kaneo card (task not found / HTTP 404) is bounded, non-retryable, records card_missing, and later drafts proceed
def test_locked_missing_kaneo_card_non_retryable_bounded_and_later_drafts_proceed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ga = _gate_a_automation()
    gw = _gate_a_worker()

    policy = ga.GATE_A_ACTIVITY_RETRY_POLICY
    assert isinstance(policy.maximum_attempts, int) and 1 <= policy.maximum_attempts <= 3
    non_retry = set(policy.non_retryable_error_types or ())
    assert "KaneoCardNotFoundError" in non_retry
    assert "PermissionError" in non_retry
    assert "KaneoAuthError" in non_retry

    not_found_cls = getattr(ga, "KaneoCardNotFoundError", None)
    assert not_found_cls is not None and issubclass(not_found_cls, Exception)

    # _resolve_kaneo_task_id raises KaneoCardNotFoundError when card 19 is absent among 44 CON cards
    cfg = _write_cfg(tmp_path)
    tasks_44 = [{"id": f"task-con-{n}", "number": n} for n in range(1, 46) if n != 19]

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]):
            self._raw = json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a: Any):
            return False

        def read(self) -> bytes:
            return self._raw

    monkeypatch.setattr(
        gw.urllib.request,
        "urlopen",
        lambda req, timeout=15: _FakeResp({"data": {"columns": [{"tasks": tasks_44}]}, "pagination": {"totalPages": 1}}),
    )
    with pytest.raises(not_found_cls):
        gw._resolve_kaneo_task_id("http://kaneo.invalid", "synthetic-key", "CON-19", cfg_path=str(cfg))

    # Activity handles missing card (KaneoCardNotFoundError & HTTP 404) without retrying, records card_missing, then processes CON-20
    roles = ga.load_roles_config_from_yaml(cfg)
    approvals = _write_approvals(tmp_path)
    report_path = tmp_path / "gate-a-report.jsonl"
    feat_ok = tmp_path / "con_ok.feature"
    feat_ok.write_text("Feature: ok\n  Scenario: s\n    Given g\n", encoding="utf-8")

    attempts: dict[str, int] = {"CON-19": 0, "CON-18": 0, "CON-20": 0}
    approved_keys: list[str] = []

    def _fake_kaneo_comment(card_key: str, body: str) -> None:
        attempts[card_key] = attempts.get(card_key, 0) + 1
        if card_key == "CON-19":
            raise not_found_cls("kaneo task not found for CON-19")
        if card_key == "CON-18":
            raise urllib.error.HTTPError("http://kaneo.invalid/api/task", 404, "Not Found", {}, io.BytesIO(b""))

    def _fake_writer(path: Path, card_key: str, order_sha: str) -> None:
        approved_keys.append(card_key)

    ga.set_gate_a_runtime_hooks(
        registry=ga.AdapterRegistry(allow_stub=True),
        kaneo_comment=_fake_kaneo_comment,
        approval_writer=_fake_writer,
    )
    try:
        inp_missing = ga.GateAChecklistInput(
            draft=ga.CardDraft(
                card_key="CON-19",
                family="CON",
                target_repo="COPUR/EV_PnC_Consent_decision",
                order_sha256="a" * 64,
                feature_path=str(feat_ok),
                aidlc_required=False,
                aidlc_evidence_present=False,
            ),
            roles=roles,
            approvals_path=str(approvals),
            config_path=str(cfg),
            report_path=str(report_path),
            max_retries=2,
        )
        inp_404 = ga.GateAChecklistInput(
            draft=ga.CardDraft(
                card_key="CON-18",
                family="CON",
                target_repo="COPUR/EV_PnC_Consent_decision",
                order_sha256="b" * 64,
                feature_path=str(feat_ok),
                aidlc_required=False,
                aidlc_evidence_present=False,
            ),
            roles=roles,
            approvals_path=str(approvals),
            config_path=str(cfg),
            report_path=str(report_path),
            max_retries=2,
        )
        inp_valid = ga.GateAChecklistInput(
            draft=ga.CardDraft(
                card_key="CON-20",
                family="CON",
                target_repo="COPUR/EV_PnC_Consent_decision",
                order_sha256="c" * 64,
                feature_path=str(feat_ok),
                aidlc_required=False,
                aidlc_evidence_present=False,
            ),
            roles=roles,
            approvals_path=str(approvals),
            config_path=str(cfg),
            report_path=str(report_path),
            max_retries=2,
        )

        res_missing = asyncio.run(ga.run_gate_a_activity(inp_missing))
        res_404 = asyncio.run(ga.run_gate_a_activity(inp_404))
        res_valid = asyncio.run(ga.run_gate_a_activity(inp_valid))
    finally:
        ga.set_gate_a_runtime_hooks()

    assert attempts["CON-19"] <= policy.maximum_attempts
    assert attempts["CON-18"] <= policy.maximum_attempts
    assert str(res_missing.get("status", "")).upper() == "CARD_MISSING"
    assert res_missing.get("outcome") == "card_missing"
    assert str(res_404.get("status", "")).upper() == "CARD_MISSING"
    assert res_404.get("outcome") == "card_missing"
    assert str(res_valid.get("status", "")).upper() == "APPROVED"
    assert "CON-20" in approved_keys

    report_lines = [json.loads(line) for line in report_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    missing_rows = [r for r in report_lines if r.get("card_key") == "CON-19"]
    assert missing_rows and missing_rows[-1].get("outcome") == "card_missing"


# 5. Unreadable configured key file falls back to systemd credential with zero secret or path leakage
def test_locked_unreadable_key_file_falls_back_to_systemd_credential_without_leaking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    gw = _gate_a_worker()
    unreadable = tmp_path / "kaneo-key.env"
    unreadable.write_text("KANEO_API_KEY=synthetic-file-secret-999\n", encoding="utf-8")
    if os.geteuid() != 0:
        unreadable.chmod(0o000)

    cred_dir = tmp_path / "systemd-creds"
    cred_dir.mkdir()
    (cred_dir / "kaneo_bot_env").write_text("KANEO_API_KEY=synthetic-cred-secret-777\n", encoding="utf-8")

    real_read_text = Path.read_text

    def _deny_key_file(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == unreadable:
            raise PermissionError(f"permission denied: {self}")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny_key_file)
    caplog.set_level(logging.DEBUG)
    try:
        key = gw._load_kaneo_api_key(
            {
                "kaneo_api_key": "",
                "kaneo_env_file": str(unreadable),
                "credentials_dir": str(cred_dir),
            }
        )
    finally:
        unreadable.chmod(0o600)

    assert key == "synthetic-cred-secret-777"
    assert "synthetic-cred-secret-777" not in caplog.text
    assert "synthetic-file-secret-999" not in caplog.text
    assert str(unreadable) not in caplog.text

    redacted = gw.redact_log_text(f"error reading {unreadable} KANEO_API_KEY=synthetic-cred-secret-777")
    assert "synthetic-cred-secret-777" not in redacted
    assert str(unreadable) not in redacted


# 6. SIGTERM exits 0 within stop timeout (using fake Temporal client/worker) and unit sets stop + start-rate limits
def test_locked_sigterm_exits_zero_promptly_and_unit_sets_limits(tmp_path: Path) -> None:
    _gate_a_worker()
    repo = _repo_root()
    unit_path = repo / "deploy" / "vm" / "chief-orch-worker@gate-a.service"
    assert unit_path.is_file(), "systemd unit deploy/vm/chief-orch-worker@gate-a.service missing"

    unit_text = unit_path.read_text(encoding="utf-8")
    assert "orchestrator.gate_a_worker" in unit_text
    settings: dict[str, str] = {}
    for raw in unit_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";") or line.startswith("["):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            settings[k.strip()] = v.strip()

    assert "TimeoutStopSec" in settings, "unit must configure TimeoutStopSec"
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(s|sec|seconds)?", settings["TimeoutStopSec"])
    assert m and 10 <= float(m.group(1)) <= 60, f"unexpected TimeoutStopSec: {settings['TimeoutStopSec']}"
    assert settings.get("KillMode") in {"mixed", "control-group"}
    assert "StartLimitBurst" in settings and int(settings["StartLimitBurst"]) >= 1
    assert "StartLimitIntervalSec" in settings

    cfg = _write_cfg(tmp_path)
    intake = tmp_path / "intake"
    intake.mkdir()
    marker = tmp_path / "ready.marker"
    harness = tmp_path / "run_sigterm_fake.py"
    harness.write_text(
        "import asyncio, pathlib, sys\n"
        "from orchestrator import gate_a_worker as gw\n"
        "class _FakeWorker:\n"
        "    async def __aenter__(self): return self\n"
        "    async def __aexit__(self, *a): return False\n"
        "class _FakeClient:\n"
        "    @classmethod\n"
        "    async def connect(cls, *a, **k): return cls()\n"
        "async def _fake_watch(*a, stop_event=None, **k):\n"
        "    pathlib.Path(sys.argv[1]).write_text('ready', encoding='utf-8')\n"
        "    while stop_event is None or not stop_event.is_set():\n"
        "        await asyncio.sleep(0.05)\n"
        "gw.Client = _FakeClient\n"
        "gw.build_gate_a_worker = lambda client, **k: _FakeWorker()\n"
        "gw.watch_intake = _fake_watch\n"
        "gw.install_redacting_hooks()\n"
        "asyncio.run(gw._run_main())\n",
        encoding="utf-8",
    )
    env = dict(
        os.environ,
        PYTHONPATH=str(repo / "src"),
        CHIEF_CONFIG=str(cfg),
        GATE_A_INTAKE_DIR=str(intake),
        GATE_A_APPROVALS_PATH=str(tmp_path / "order-approvals.json"),
    )
    proc = subprocess.Popen(
        [sys.executable, str(harness), str(marker)],
        cwd=str(repo),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "worker did not reach watch loop"
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=5.0)
        elapsed = time.monotonic() - t0
        assert rc == 0, f"expected exit 0 on SIGTERM, got {rc} after {elapsed:.2f}s"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


# 7. Gate A modules stay provider-agnostic (no hard-coded model or provider brand names in code)
def test_locked_gate_a_modules_are_provider_agnostic() -> None:
    repo = _repo_root()
    forbidden = re.compile(
        r"\b(?:gemini|claude|openai|anthropic|deepseek|llama|mistral|sonnet|opus|haiku|gpt-[0-9])\b",
        re.I,
    )
    targets = [
        repo / "src" / "orchestrator" / "gate_a_worker.py",
        repo / "src" / "orchestrator" / "gate_a_automation.py",
        repo / "src" / "orchestrator" / "gate_a_adapters.py",
    ]
    for path in targets:
        assert path.is_file(), f"missing Gate A module: {path.name}"
        text = path.read_text(encoding="utf-8")
        hit = forbidden.search(text)
        assert hit is None, f"hard-coded model/provider name {hit.group(0)!r} in {path.name}"


# 8. Inline pipe-separated order header resolves ELMS-123; standalone line works; filename fallback only when it agrees
def test_locked_inline_order_header_resolves_card_key_and_safe_filename_fallback(tmp_path: Path) -> None:
    gw = _gate_a_worker()
    cfg = _write_cfg(tmp_path)
    approvals = _write_approvals(tmp_path)
    intake = tmp_path / "intake"
    intake.mkdir(parents=True, exist_ok=True)

    def _feat(name: str) -> Path:
        fp = intake / f"{name}.feature"
        fp.write_text(f"Feature: {name}\n  Scenario: ok\n    Given ready\n", encoding="utf-8")
        return fp

    # (a) Inline pipe-separated header with no standalone Card: line and non-numbered filename -> resolves ELMS-123
    p_elms = intake / "elms-redraft-a1b2c3d4.md"
    p_elms.write_text(
        f"ORDERS v2 | chief-LEND | Card: ELMS-123 | Repository: COPUR/elms-lending\n"
        f"Feature file: {_feat('elms_123')}\n",
        encoding="utf-8",
    )
    sha_elms = hashlib.sha256(p_elms.read_bytes()).hexdigest()

    # (b) Standalone Card: line without inline Card: -> resolves PLT-186
    p_plt186 = intake / "plt-redraft-deadbeef.md"
    p_plt186.write_text(
        f"ORDERS v2 | Family: chief-plt | Repository: COPUR/chief-orchestrator\n"
        f"Card: PLT-186\n"
        f"Feature file: {_feat('plt_186')}\n",
        encoding="utf-8",
    )
    sha_plt186 = hashlib.sha256(p_plt186.read_bytes()).hexdigest()

    # (c) No Card: in content, filename <family>-<number>-<hash>.md agrees with header family -> resolves PLT-174
    p_plt174 = intake / "plt-174-9f8e7d6c.md"
    p_plt174.write_text(
        f"ORDERS v2 | Family: chief-plt | Repository: COPUR/chief-orchestrator\n"
        f"Feature file: {_feat('plt_174')}\n",
        encoding="utf-8",
    )
    sha_plt174 = hashlib.sha256(p_plt174.read_bytes()).hexdigest()

    # (d) No Card: in content, filename family disagrees with header family -> fails fast (needs_refinement), never *-0
    p_mismatch = intake / "con-99-abcdef12.md"
    p_mismatch.write_text(
        f"ORDERS v2 | Family: chief-plt | Repository: COPUR/chief-orchestrator\n"
        f"Feature file: {_feat('mismatch')}\n",
        encoding="utf-8",
    )
    sha_mismatch = hashlib.sha256(p_mismatch.read_bytes()).hexdigest()

    client = _FakeTemporalClient()
    results = asyncio.run(
        gw.process_intake_once(
            client,
            intake_dir=intake,
            approvals_path=approvals,
            config_path=cfg,
            kaneo_comment=lambda k, c: None,
            wait=False,
        )
    )

    started_by_id = {s["id"]: s["arg"].draft.card_key for s in client.started}
    assert set(started_by_id.keys()) == {sha_elms, sha_plt186, sha_plt174}
    assert started_by_id[sha_elms] == "ELMS-123"
    assert started_by_id[sha_plt186] == "PLT-186"
    assert started_by_id[sha_plt174] == "PLT-174"
    assert sha_mismatch not in started_by_id
    assert all(not key.endswith("-0") for key in started_by_id.values())

    by_id = {r["workflow_id"]: r for r in results}
    assert sha_mismatch in by_id
    assert str(by_id[sha_mismatch].get("status", "")).lower() == "needs_refinement"
    assert str(by_id[sha_mismatch].get("reason", "")).strip()


# 9. Missing or unparseable card id fails fast to needs_refinement on first attempt (non-retryable, non-blocking)
def test_locked_unparseable_card_id_fails_fast_to_needs_refinement_first_attempt(tmp_path: Path) -> None:
    ga = _gate_a_automation()
    gw = _gate_a_worker()

    policy = ga.GATE_A_ACTIVITY_RETRY_POLICY
    non_retry = set(policy.non_retryable_error_types or ())
    assert "UnparseableCardIdError" in non_retry
    unparseable_cls = getattr(ga, "UnparseableCardIdError", None)
    assert unparseable_cls is not None and issubclass(unparseable_cls, Exception)
    assert getattr(gw, "UnparseableCardIdError", None) is unparseable_cls

    cfg = _write_cfg(tmp_path)
    approvals = _write_approvals(tmp_path)
    intake = tmp_path / "intake"
    intake.mkdir(parents=True, exist_ok=True)
    feat = intake / "elms_ok.feature"
    feat.write_text("Feature: elms\n  Scenario: ok\n    Given ready\n", encoding="utf-8")

    p_missing = intake / "01-elms-missing-id.md"
    p_missing.write_text(
        f"ORDERS v2 | chief-LEND | Repository: COPUR/elms-lending\nFeature file: {feat}\n",
        encoding="utf-8",
    )
    sha_missing = hashlib.sha256(p_missing.read_bytes()).hexdigest()

    p_tbd = intake / "02-plt-tbd.md"
    p_tbd.write_text(
        f"ORDERS v2 | Family: chief-plt | Card: PLT-TBD | Repository: COPUR/chief-orchestrator\nFeature file: {feat}\n",
        encoding="utf-8",
    )
    sha_tbd = hashlib.sha256(p_tbd.read_bytes()).hexdigest()

    p_zero = intake / "03-elms-zero.md"
    p_zero.write_text(
        f"ORDERS v2 | chief-LEND | Card: ELMS-0 | Repository: COPUR/elms-lending\nFeature file: {feat}\n",
        encoding="utf-8",
    )
    sha_zero = hashlib.sha256(p_zero.read_bytes()).hexdigest()

    p_valid = intake / "04-elms-123.md"
    p_valid.write_text(
        f"ORDERS v2 | chief-LEND | Card: ELMS-123 | Repository: COPUR/elms-lending\nFeature file: {feat}\n",
        encoding="utf-8",
    )
    sha_valid = hashlib.sha256(p_valid.read_bytes()).hexdigest()

    client = _FakeTemporalClient()
    results = asyncio.run(
        gw.process_intake_once(
            client,
            intake_dir=intake,
            approvals_path=approvals,
            config_path=cfg,
            kaneo_comment=lambda k, c: None,
            wait=False,
        )
    )

    assert [s["id"] for s in client.started] == [sha_valid]
    assert client.started[0]["arg"].draft.card_key == "ELMS-123"
    by_id = {r["workflow_id"]: r for r in results}
    for bad_sha in (sha_missing, sha_tbd, sha_zero):
        assert bad_sha not in client.start_attempts
        assert bad_sha in by_id
        assert str(by_id[bad_sha].get("status", "")).lower() == "needs_refinement"
        assert str(by_id[bad_sha].get("reason", "")).strip()

    # Activity layer: missing/unparseable card_key ends needs_refinement on first attempt without calling Kaneo
    roles = ga.load_roles_config_from_yaml(cfg)
    report_path = tmp_path / "gate-a-unparseable-report.jsonl"
    kaneo_calls: list[str] = []
    approved_keys: list[str] = []

    def _fake_kaneo(card_key: str, body: str) -> None:
        kaneo_calls.append(card_key)

    def _fake_writer(path: Path, card_key: str, order_sha: str) -> None:
        approved_keys.append(card_key)

    ga.set_gate_a_runtime_hooks(
        registry=ga.AdapterRegistry(allow_stub=True),
        kaneo_comment=_fake_kaneo,
        approval_writer=_fake_writer,
    )
    try:
        inp_zero = ga.GateAChecklistInput(
            draft=ga.CardDraft(
                card_key="ELMS-0",
                family="ELMS",
                target_repo="COPUR/elms-lending",
                order_sha256="d" * 64,
                feature_path=str(feat),
                aidlc_required=False,
                aidlc_evidence_present=False,
            ),
            roles=roles,
            approvals_path=str(approvals),
            config_path=str(cfg),
            report_path=str(report_path),
            max_retries=2,
        )
        inp_empty = ga.GateAChecklistInput(
            draft=ga.CardDraft(
                card_key="",
                family="ELMS",
                target_repo="COPUR/elms-lending",
                order_sha256="e" * 64,
                feature_path=str(feat),
                aidlc_required=False,
                aidlc_evidence_present=False,
            ),
            roles=roles,
            approvals_path=str(approvals),
            config_path=str(cfg),
            report_path=str(report_path),
            max_retries=2,
        )
        inp_ok = ga.GateAChecklistInput(
            draft=ga.CardDraft(
                card_key="ELMS-123",
                family="ELMS",
                target_repo="COPUR/elms-lending",
                order_sha256="f" * 64,
                feature_path=str(feat),
                aidlc_required=False,
                aidlc_evidence_present=False,
            ),
            roles=roles,
            approvals_path=str(approvals),
            config_path=str(cfg),
            report_path=str(report_path),
            max_retries=2,
        )
        res_zero = asyncio.run(ga.run_gate_a_activity(inp_zero))
        res_empty = asyncio.run(ga.run_gate_a_activity(inp_empty))
        res_ok = asyncio.run(ga.run_gate_a_activity(inp_ok))
    finally:
        ga.set_gate_a_runtime_hooks()

    assert "ELMS-0" not in kaneo_calls and "" not in kaneo_calls
    for res in (res_zero, res_empty):
        assert str(res.get("status", "")).lower() == "needs_refinement"
        assert str(res.get("outcome", "")).lower() == "needs_refinement"
        assert str(res.get("reason", "")).strip()
        assert int(res.get("attempts", 1)) == 1
    assert str(res_ok.get("status", "")).upper() == "APPROVED"
    assert "ELMS-123" in approved_keys

    rows = [json.loads(line) for line in report_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    nr_rows = [r for r in rows if str(r.get("outcome", "") or r.get("status", "")).lower() == "needs_refinement"]
    assert len(nr_rows) >= 2
    assert all(str(r.get("reason", "")).strip() for r in nr_rows)
