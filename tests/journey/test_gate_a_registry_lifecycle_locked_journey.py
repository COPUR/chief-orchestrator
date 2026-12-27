"""Locked behavioural journey tests for Gate A worker registry lifecycle and card validation.

Copied byte-for-byte into the target repository and never edited, skipped, or weakened.
Fails on unmodified main because Gate A worker hook persistence, fail-closed missing-registry
checks, provider-aligned activity timeouts, unparseable card refinement handling, and bounded
non-retryable missing-card handling are absent.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import hashlib
import importlib
import io
import json
from pathlib import Path
from typing import Any
import urllib.error

import pytest
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
import yaml


def _load_module(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected module {name} to implement Gate A lifecycle fixes: {exc}")


def _target_repo_slug() -> str:
    cfg_mod = importlib.import_module("orchestrator.config")
    cfg = cfg_mod.load()
    org = str(cfg["repos"][0]["repo"]).split(chr(47), 1)[0]
    return f"{org}{chr(47)}chief-orchestrator"


def _write_gate_a_config(
    tmp_path: Path,
    *,
    provider_name: str = "cli_provider",
    provider_timeout_s: int = 300,
    allow_stub: bool = False,
    target_repo: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    repo_slug = target_repo or _target_repo_slug()
    cfg_data: dict[str, Any] = {
        "temporal": {"target": "127.0.0.1" + ":" + "7233", "namespace": "agentops"},
        "repos": [
            {"slug": "plt", "chief": "PLT", "repo": repo_slug, "enabled": True},
        ],
        "kaneo": {
            "expected_owners": {
                "proj-plt-01": {
                    "project": "PLT",
                    "user_id": "uid-plt-owner",
                    "agent": "platform-agent",
                }
            }
        },
        "gate_a": {
            "allow_stub": allow_stub,
            "providers": {
                provider_name: {
                    "command": ["provider-cli", "--role-model", "{model}"],
                    "timeout_s": provider_timeout_s,
                }
            },
            "roles": {
                "drafter": {
                    "provider": provider_name,
                    "model": "role-drafter-tier",
                    "effort": "medium",
                },
                "gate_a_checker": {
                    "provider": provider_name,
                    "model": "role-checker-tier",
                    "effort": "high",
                },
                "subagent_worker": {
                    "provider": provider_name,
                    "model": "role-worker-tier",
                    "effort": "high",
                },
            },
        },
    }
    cfg_file = tmp_path.joinpath("orchestrator_gate_a.yaml")
    cfg_file.write_text(yaml.safe_dump(cfg_data, sort_keys=False), encoding="utf-8")
    return cfg_file, cfg_data


def _write_order_draft(
    intake_dir: Path,
    filename: str,
    body: str,
) -> tuple[Path, str]:
    intake_dir.mkdir(parents=True, exist_ok=True)
    draft_file = intake_dir.joinpath(filename)
    draft_file.write_text(body, encoding="utf-8")
    digest = hashlib.sha256(draft_file.read_bytes()).hexdigest()
    return draft_file, digest


class _FakeWorkflowHandle:
    def __init__(self, workflow_id: str, result_payload: dict[str, Any]) -> None:
        self.id = workflow_id
        self._payload = result_payload

    async def result(self) -> dict[str, Any]:
        return self._payload


class _RecordingTemporalClient:
    def __init__(self, *, already_running: set[str] | None = None) -> None:
        self.already_running = set(already_running or ())
        self.started: list[dict[str, Any]] = []
        self.start_attempts: list[str] = []

    async def start_workflow(
        self,
        workflow_fn: Any,
        arg: Any,
        *,
        id: str,
        task_queue: str,
        **kwargs: Any,
    ) -> _FakeWorkflowHandle:
        self.start_attempts.append(id)
        if id in self.already_running:
            raise WorkflowAlreadyStartedError(id, "GateAAutomationWorkflow")
        self.started.append(
            {"id": id, "workflow": workflow_fn, "arg": arg, "task_queue": task_queue}
        )
        card_key = getattr(getattr(arg, "draft", None), "card_key", "")
        return _FakeWorkflowHandle(id, {"status": "APPROVED", "card_key": card_key})

    async def execute_workflow(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            "process_intake_once must start workflows via start_workflow rather than blocking execute_workflow"
        )


def test_runtime_hooks_stay_installed_across_intake_passes_and_run_checklist(
    tmp_path: Path,
) -> None:
    """Worker runtime hooks persist across intake passes and run the real provider checklist."""
    gw = _load_module("orchestrator.gate_a_worker")
    ga = _load_module("orchestrator.gate_a_automation")
    gad = _load_module("orchestrator.gate_a_adapters")

    repo_slug = _target_repo_slug()
    cfg_file, cfg_data = _write_gate_a_config(
        tmp_path,
        provider_name="cli_provider",
        provider_timeout_s=300,
        allow_stub=False,
        target_repo=repo_slug,
    )
    approvals_file = tmp_path.joinpath("order-approvals.json")
    approvals_file.write_text("{}\n", encoding="utf-8")
    intake_dir = tmp_path.joinpath("intake")
    feat_file = tmp_path.joinpath("gate_a_valid.feature")
    feat_file.write_text(
        "Feature: Gate A valid\n  Scenario: Check\n    Given ready\n",
        encoding="utf-8",
    )

    _write_order_draft(
        intake_dir,
        "plt-202-aabbccddeeff.md",
        (
            f"ORDERS v2\nCard: PLT-202\nFamily: PLT\nRepository: {repo_slug}\n"
            f"Feature file: {feat_file}\n"
        ),
    )

    provider_invocations: list[list[str]] = []
    kaneo_comments: list[tuple[str, str]] = []
    written_approvals: list[tuple[str, str]] = []

    def _fake_provider_runner(
        cmd: list[str], prompt: str, timeout_s: int
    ) -> tuple[int, str, str]:
        provider_invocations.append(list(cmd))
        assert timeout_s == 300
        assert "PLT-202" in prompt
        return 0, json.dumps({"gaps": []}), ""

    registry = gad.build_adapter_registry_from_config(
        cfg_data, runner=_fake_provider_runner
    )

    async def _exercise() -> dict[str, Any]:
        ga.clear_gate_a_runtime_hooks()
        try:
            async with await WorkflowEnvironment.start_time_skipping() as env:
                worker = gw.build_gate_a_worker(
                    env.client,
                    config_path=str(cfg_file),
                    registry=registry,
                    kaneo_comment=lambda key, body: kaneo_comments.append((key, body)),
                )
                assert isinstance(worker, Worker), (
                    "build_gate_a_worker must return a real Temporal Worker, never _NullWorker"
                )
                assert worker.task_queue == "gate-a"

                # Replace approval_writer with an in-memory recorder while keeping worker registry + kaneo callback.
                ga.set_gate_a_runtime_hooks(
                    approval_writer=lambda _path, key, sha: written_approvals.append(
                        (key, sha)
                    )
                )

                fake_intake_client = _RecordingTemporalClient()
                # First intake pass starts workflow for PLT-202; second pass finds nothing new.
                await gw.process_intake_once(
                    fake_intake_client,
                    intake_dir=intake_dir,
                    approvals_path=approvals_file,
                    config_path=cfg_file,
                    wait=False,
                )
                await gw.process_intake_once(
                    fake_intake_client,
                    intake_dir=intake_dir,
                    approvals_path=approvals_file,
                    config_path=cfg_file,
                    wait=False,
                )

                hooks_after = ga.get_gate_a_runtime_hooks()
                assert hooks_after.get("registry") is registry, (
                    "process_intake_once must never clear the installed provider registry"
                )
                assert hooks_after.get("kaneo_comment") is not None, (
                    "process_intake_once must never clear the installed Kaneo comment callback"
                )
                assert hooks_after.get("approval_writer") is not None, (
                    "process_intake_once must never clear the installed approval writer"
                )

                # Execute workflow + activity on the worker AFTER two intake passes.
                assert len(fake_intake_client.started) >= 1
                wf_input = fake_intake_client.started[0]["arg"]
                async with worker:
                    return await env.client.execute_workflow(
                        ga.GateAAutomationWorkflow.run,
                        wf_input,
                        id="wf-gate-a-hook-persistence-check",
                        task_queue="gate-a",
                    )
        finally:
            ga.clear_gate_a_runtime_hooks()

    outcome = asyncio.run(_exercise())

    assert outcome.get("status") == "APPROVED"
    assert len(provider_invocations) >= 1, (
        "run_gate_a_activity must execute the configured provider checklist, never auto-approve without it"
    )
    assert any(card == "PLT-202" for card, _ in kaneo_comments)
    assert any(card == "PLT-202" for card, _ in written_approvals)


def test_missing_registry_fails_closed_and_never_falls_back_to_stub(
    tmp_path: Path,
) -> None:
    """Missing runtime registry fails closed with MissingRegistryError even if roles request stub."""
    ga = _load_module("orchestrator.gate_a_automation")
    gad = _load_module("orchestrator.gate_a_adapters")

    missing_cls = getattr(ga, "MissingRegistryError", None)
    assert missing_cls is not None and issubclass(missing_cls, RuntimeError), (
        "Expected MissingRegistryError(RuntimeError) in orchestrator.gate_a_automation"
    )

    # Default AdapterRegistry() and config without allow_stub=True must NOT silently register 'stub'.
    default_reg = ga.AdapterRegistry()
    with pytest.raises(KeyError):
        default_reg.resolve("stub")

    built_reg = gad.build_adapter_registry_from_config({"gate_a": {"providers": {}}})
    with pytest.raises(KeyError):
        built_reg.resolve("stub")

    repo_slug = _target_repo_slug()
    cfg_file, _ = _write_gate_a_config(
        tmp_path,
        provider_name="stub",
        provider_timeout_s=120,
        allow_stub=True,
        target_repo=repo_slug,
    )
    roles = ga.load_roles_config_from_yaml(cfg_file)
    feat_file = tmp_path.joinpath("stub_check.feature")
    feat_file.write_text("Feature: Stub test\n  Scenario: S\n    Given g\n", encoding="utf-8")
    approvals_file = tmp_path.joinpath("approvals.json")

    inp = ga.GateAChecklistInput(
        draft=ga.CardDraft(
            card_key="PLT-203",
            family="PLT",
            target_repo=repo_slug,
            order_sha256="1" * 64,
            feature_path=str(feat_file),
            aidlc_required=False,
            aidlc_evidence_present=False,
        ),
        roles=roles,
        approvals_path=str(approvals_file),
        config_path=str(cfg_file),
    )

    ga.clear_gate_a_runtime_hooks()
    with pytest.raises(missing_cls) as exc_direct:
        asyncio.run(ga.execute_gate_a(inp, registry=None))
    assert "registry" in str(exc_direct.value).lower()
    assert not approvals_file.exists()

    with pytest.raises((missing_cls, ApplicationError)) as exc_act:
        asyncio.run(ga.run_gate_a_activity(inp))
    assert "registry" in str(exc_act.value).lower()
    assert not approvals_file.exists()

    non_retryable = set(ga.GATE_A_ACTIVITY_RETRY_POLICY.non_retryable_error_types or ())
    assert "MissingRegistryError" in non_retryable


def test_activity_timeout_is_at_least_configured_provider_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Activity start_to_close_timeout must be >= configured provider timeout_s (e.g. 300s, never 60s)."""
    gw = _load_module("orchestrator.gate_a_worker")
    ga = _load_module("orchestrator.gate_a_automation")

    repo_slug = _target_repo_slug()
    cfg_file, cfg_data = _write_gate_a_config(
        tmp_path,
        provider_name="cli_provider",
        provider_timeout_s=300,
        allow_stub=False,
        target_repo=repo_slug,
    )
    computed_300 = gw.compute_gate_a_activity_timeout_s(cfg_data)
    assert isinstance(computed_300, int) and computed_300 >= 300

    _, cfg_420 = _write_gate_a_config(
        tmp_path,
        provider_name="cli_provider",
        provider_timeout_s=420,
        allow_stub=False,
        target_repo=repo_slug,
    )
    assert gw.compute_gate_a_activity_timeout_s(cfg_420) >= 420

    intake_dir = tmp_path.joinpath("intake_timeout")
    feat_file = tmp_path.joinpath("timeout.feature")
    feat_file.write_text("Feature: Timeout\n  Scenario: S\n    Given g\n", encoding="utf-8")
    _write_order_draft(
        intake_dir,
        "plt-204-112233445566.md",
        (
            f"ORDERS v2\nCard: PLT-204\nFamily: PLT\nRepository: {repo_slug}\n"
            f"Feature file: {feat_file}\n"
        ),
    )
    approvals_file = tmp_path.joinpath("approvals_timeout.json")
    approvals_file.write_text("{}\n", encoding="utf-8")

    fake_client = _RecordingTemporalClient()
    asyncio.run(
        gw.process_intake_once(
            fake_client,
            intake_dir=intake_dir,
            approvals_path=approvals_file,
            config_path=cfg_file,
            wait=False,
        )
    )
    assert len(fake_client.started) == 1
    wf_input = fake_client.started[0]["arg"]
    assert getattr(wf_input, "activity_timeout_s", 0) >= 300

    observed_timeouts: list[timedelta] = []

    async def _fake_execute_activity(
        activity_fn: Any,
        arg: Any,
        *,
        start_to_close_timeout: timedelta,
        **kwargs: Any,
    ) -> dict[str, Any]:
        observed_timeouts.append(start_to_close_timeout)
        return {"status": "APPROVED", "card_key": arg.draft.card_key}

    monkeypatch.setattr(ga.workflow, "execute_activity", _fake_execute_activity)
    wf = ga.GateAAutomationWorkflow()
    asyncio.run(wf.run(wf_input))

    assert len(observed_timeouts) == 1
    assert observed_timeouts[0] >= timedelta(seconds=300), (
        f"Expected activity start_to_close_timeout >= 300s, got {observed_timeouts[0]}"
    )


def test_draft_without_valid_card_key_recorded_as_needs_refinement_without_workflow(
    tmp_path: Path,
) -> None:
    """Drafts missing a valid card key (or with *-0 or *-TBD) record needs_refinement and start no workflow."""
    gw = _load_module("orchestrator.gate_a_worker")
    ga = _load_module("orchestrator.gate_a_automation")
    gad = _load_module("orchestrator.gate_a_adapters")

    repo_slug = _target_repo_slug()
    cfg_file, cfg_data = _write_gate_a_config(
        tmp_path,
        provider_name="cli_provider",
        provider_timeout_s=300,
        allow_stub=False,
        target_repo=repo_slug,
    )
    intake_dir = tmp_path.joinpath("intake_cards")
    feat_file = tmp_path.joinpath("cards.feature")
    feat_file.write_text("Feature: Cards\n  Scenario: S\n    Given g\n", encoding="utf-8")
    approvals_file = tmp_path.joinpath("approvals_cards.json")
    approvals_file.write_text("{}\n", encoding="utf-8")

    # 1. Superseded draft without a Card: line and without a numbered filename (previously became PLT-0).
    _, sha_no_card = _write_order_draft(
        intake_dir,
        "plt-superseded-draft.md",
        f"ORDERS v2\nFamily: PLT\nRepository: {repo_slug}\nFeature file: {feat_file}\n# draft marker superseded\n",
    )
    # 2. Explicit PLT-0 draft.
    _, sha_zero = _write_order_draft(
        intake_dir,
        "02-zero.md",
        f"ORDERS v2\nCard: PLT-0\nRepository: {repo_slug}\nFeature file: {feat_file}\n",
    )
    # 3. Placeholder PLT-TBD draft.
    _, sha_tbd = _write_order_draft(
        intake_dir,
        "03-tbd.md",
        f"ORDERS v2\nCard: PLT-TBD\nRepository: {repo_slug}\nFeature file: {feat_file}\n",
    )
    # 4. Filename family mismatch against header family.
    _, sha_mismatch = _write_order_draft(
        intake_dir,
        "con-55-deadbeefcafe.md",
        f"ORDERS v2\nFamily: PLT\nRepository: {repo_slug}\nFeature file: {feat_file}\n# draft marker mismatch\n",
    )
    # 5. Non-order markdown note (ignored cleanly).
    _write_order_draft(intake_dir, "notes.md", "## Plain notes\nNot an order.\n")
    # 6. Valid draft with standalone Card: line.
    _, sha_valid_header = _write_order_draft(
        intake_dir,
        "plt-draft-valid.md",
        f"ORDERS v2\nCard: PLT-210\nFamily: PLT\nRepository: {repo_slug}\nFeature file: {feat_file}\n",
    )
    # 7. Valid draft using safe filename fallback agreeing with header family.
    _, sha_valid_fn = _write_order_draft(
        intake_dir,
        "plt-211-abcdef012345.md",
        f"ORDERS v2\nFamily: PLT\nRepository: {repo_slug}\nFeature file: {feat_file}\n# draft marker fallback\n",
    )

    fake_client = _RecordingTemporalClient()
    results = asyncio.run(
        gw.process_intake_once(
            fake_client,
            intake_dir=intake_dir,
            approvals_path=approvals_file,
            config_path=cfg_file,
            wait=False,
        )
    )

    started_by_id = {item["id"]: item["arg"].draft.card_key for item in fake_client.started}
    assert started_by_id == {
        sha_valid_header: "PLT-210",
        sha_valid_fn: "PLT-211",
    }
    by_id = {row["workflow_id"]: row for row in results}
    for bad_sha in (sha_no_card, sha_zero, sha_tbd, sha_mismatch):
        assert bad_sha not in fake_client.start_attempts
        assert bad_sha in by_id
        assert by_id[bad_sha]["status"] == "needs_refinement"
        assert str(by_id[bad_sha].get("reason") or "").strip() != ""

    # Direct activity invocation with PLT-0 must record needs_refinement immediately without calling Kaneo or provider.
    kaneo_calls: list[str] = []
    provider_calls: list[list[str]] = []
    reg = gad.build_adapter_registry_from_config(
        cfg_data,
        runner=lambda cmd, _p, _t: (provider_calls.append(cmd) or 0, '{"gaps":[]}', ""),
    )
    roles = ga.load_roles_config_from_yaml(cfg_file)
    report_file = tmp_path.joinpath("refinement_report.jsonl")

    ga.clear_gate_a_runtime_hooks()
    ga.set_gate_a_runtime_hooks(
        registry=reg,
        kaneo_comment=lambda key, _body: kaneo_calls.append(key),
        approval_writer=lambda *_a: (_ for _ in ()).throw(
            AssertionError("must not approve invalid card key")
        ),
    )
    try:
        bad_inp = ga.GateAChecklistInput(
            draft=ga.CardDraft(
                card_key="PLT-0",
                family="PLT",
                target_repo=repo_slug,
                order_sha256="2" * 64,
                feature_path=str(feat_file),
                aidlc_required=False,
                aidlc_evidence_present=False,
            ),
            roles=roles,
            approvals_path=str(approvals_file),
            report_path=str(report_file),
            config_path=str(cfg_file),
        )
        act_res = asyncio.run(ga.run_gate_a_activity(bad_inp))
    finally:
        ga.clear_gate_a_runtime_hooks()

    assert act_res["status"] == "needs_refinement"
    assert str(act_res.get("reason") or "").strip() != ""
    assert kaneo_calls == []
    assert provider_calls == []
    non_retryable = set(ga.GATE_A_ACTIVITY_RETRY_POLICY.non_retryable_error_types or ())
    assert "UnparseableCardIdError" in non_retryable


def test_missing_kaneo_card_is_non_retryable_and_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing Kaneo card raises non-retryable KaneoCardNotFoundError and stops after 1 workflow attempt."""
    gw = _load_module("orchestrator.gate_a_worker")
    ga = _load_module("orchestrator.gate_a_automation")
    gad = _load_module("orchestrator.gate_a_adapters")

    not_found_cls = getattr(ga, "KaneoCardNotFoundError", None)
    assert not_found_cls is not None and issubclass(not_found_cls, Exception)

    policy = ga.GATE_A_ACTIVITY_RETRY_POLICY
    assert isinstance(policy.maximum_attempts, int) and 1 <= policy.maximum_attempts <= 3
    non_retryable = set(policy.non_retryable_error_types or ())
    assert "KaneoCardNotFoundError" in non_retryable

    repo_slug = _target_repo_slug()
    cfg_file, cfg_data = _write_gate_a_config(
        tmp_path,
        provider_name="cli_provider",
        provider_timeout_s=300,
        allow_stub=False,
        target_repo=repo_slug,
    )

    # 1. _resolve_kaneo_task_id raises KaneoCardNotFoundError when task number is absent or HTTP 404 is returned.
    class _FakeHttpResponse:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._raw = json.dumps(payload).encode("utf-8")

        def __enter__(self) -> "_FakeHttpResponse":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def read(self) -> bytes:
            return self._raw

    monkeypatch.setattr(
        gw.urllib.request,
        "urlopen",
        lambda req, timeout=15: _FakeHttpResponse(
            {
                "data": {"columns": [{"tasks": [{"id": "t-1", "number": 1}]}]},
                "pagination": {"totalPages": 1},
            }
        ),
    )
    with pytest.raises(not_found_cls):
        gw._resolve_kaneo_task_id(
            "http:" + chr(47) + chr(47) + "127.0.0.1:5173",
            "synthetic-api-key",
            "PLT-999",
            cfg_path=str(cfg_file),
        )

    def _raise_404(req: Any, timeout: int = 15) -> Any:
        raise urllib.error.HTTPError(
            req.full_url if hasattr(req, "full_url") else ("http:" + chr(47) + chr(47) + "kaneo.invalid"),
            404,
            "Not Found",
            {},
            io.BytesIO(b""),
        )

    monkeypatch.setattr(gw.urllib.request, "urlopen", _raise_404)
    with pytest.raises(not_found_cls):
        gw._resolve_kaneo_task_id(
            "http:" + chr(47) + chr(47) + "127.0.0.1:5173",
            "synthetic-api-key",
            "PLT-998",
            cfg_path=str(cfg_file),
        )

    # 2. Temporal time-skipping workflow execution stops on attempt 1 (non-retryable) when Kaneo card is missing.
    feat_file = tmp_path.joinpath("missing_card.feature")
    feat_file.write_text("Feature: Missing card\n  Scenario: S\n    Given g\n", encoding="utf-8")
    approvals_file = tmp_path.joinpath("approvals_missing.json")
    roles = ga.load_roles_config_from_yaml(cfg_file)
    reg = gad.build_adapter_registry_from_config(
        cfg_data, runner=lambda _cmd, _p, _t: (0, '{"gaps": []}', "")
    )

    kaneo_attempts = 0

    def _missing_card_comment(card_key: str, _body: str) -> None:
        nonlocal kaneo_attempts
        kaneo_attempts += 1
        raise not_found_cls(f"kaneo task not found for {card_key}")

    wf_input = ga.GateAChecklistInput(
        draft=ga.CardDraft(
            card_key="PLT-999",
            family="PLT",
            target_repo=repo_slug,
            order_sha256="3" * 64,
            feature_path=str(feat_file),
            aidlc_required=False,
            aidlc_evidence_present=False,
        ),
        roles=roles,
        approvals_path=str(approvals_file),
        config_path=str(cfg_file),
        activity_timeout_s=300,
    )

    async def _run_missing_card_workflow() -> None:
        ga.clear_gate_a_runtime_hooks()
        try:
            async with await WorkflowEnvironment.start_time_skipping() as env:
                worker = gw.build_gate_a_worker(
                    env.client,
                    config_path=str(cfg_file),
                    registry=reg,
                    kaneo_comment=_missing_card_comment,
                )
                ga.set_gate_a_runtime_hooks(
                    approval_writer=lambda *_a: None,
                )
                async with worker:
                    await env.client.execute_workflow(
                        ga.GateAAutomationWorkflow.run,
                        wf_input,
                        id="wf-missing-kaneo-card-non-retryable",
                        task_queue="gate-a",
                    )
        finally:
            ga.clear_gate_a_runtime_hooks()

    with pytest.raises(WorkflowFailureError):
        asyncio.run(_run_missing_card_workflow())

    assert kaneo_attempts == 1, (
        f"Missing Kaneo card must be non-retryable (1 attempt), got {kaneo_attempts} attempts"
    )
