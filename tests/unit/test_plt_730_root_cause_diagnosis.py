"""RED-first TDD unit and acceptance tests for PLT-730 (UC-PLT-730 / PLT-FS-730 / PLT-F730).

Covers all 12 standard scenarios from tests/acceptance/features/plt/plt_730_root_cause_diagnosis.feature,
plus Postgres watermark/group persistence, Temporal-native workflows/schedules/signals/updates/queries,
PR #191 MissingCapabilityTierError boundary, PR #164 / PLT-244 superseded guard, routed model fallback,
anonymized GitHub App issue deduplication & retry resilience, capped debt delivery, and Twelve-Factor config.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import pathlib
import subprocess
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/plt_730_root_cause_diagnosis.feature"


def _fake_gh_token() -> str:
    return "ghp_" + ("a" * 24)


def _fake_bearer() -> str:
    return "Bearer " + ("b" * 24)


def _make_pg_store():
    from orchestrator import root_cause_diagnosis as RCD

    schema = f"root_cause_diagnosis_t{uuid.uuid4().hex[:8]}"
    admin = RCD.PgDiagnosisStore(schema=schema, user=RCD.admin_user())
    admin.ensure_schema()
    admin.grant_writer(schema)
    store = RCD.PgDiagnosisStore(schema=schema)
    store.admin = admin
    return store


@pytest.fixture
def pg_diag_store():
    store = _make_pg_store()
    try:
        yield store
    finally:
        store.admin.drop_test_schema()


class _FakeIssueAdapter:
    def __init__(self, *, fail_families: set[str] | None = None, fail_times: int = 0) -> None:
        self.issues: dict[tuple[str, str], dict] = {}
        self.comments: list[dict] = []
        self.create_calls: list[dict] = []
        self.fail_families = {f.upper() for f in (fail_families or set())}
        self.fail_times = fail_times
        self.attempts_by_repo: dict[str, int] = {}
        self._seq = 100

    def find_open_issue(self, repo: str, root_cause_key: str) -> dict | None:
        return self.issues.get((repo, root_cause_key))

    def create_issue(self, repo: str, title: str, body: str, labels: list[str], *, root_cause_key: str = "", family: str = "") -> dict:
        self.attempts_by_repo[repo] = self.attempts_by_repo.get(repo, 0) + 1
        if family.upper() in self.fail_families or (self.fail_times and self.attempts_by_repo[repo] <= self.fail_times):
            raise RuntimeError("github api unavailable (503)")
        self._seq += 1
        ref = f"{repo}#{self._seq}"
        rec = {
            "number": self._seq,
            "ref": ref,
            "repo": repo,
            "title": title,
            "body": body,
            "labels": list(labels),
            "root_cause_key": root_cause_key,
        }
        self.issues[(repo, root_cause_key)] = rec
        self.create_calls.append(rec)
        return rec

    def comment_issue(self, repo: str, issue_number: int, body: str, *, family: str = "") -> dict:
        if family.upper() in self.fail_families:
            raise RuntimeError("github api unavailable (503)")
        rec = {"repo": repo, "number": issue_number, "body": body}
        self.comments.append(rec)
        return rec


def _infra_five_events() -> list[dict]:
    return [
        {
            "event_id": "wf-fail-1",
            "source": "temporal_visibility",
            "family": "PLT",
            "card_key": "PLT-501",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "FAILED",
            "error_type": "ActivityError",
            "message": "postgres unreachable at 10.0.0.12:5432 during ledger write",
            "ts": "2026-12-30T08:01:00Z",
        },
        {
            "event_id": "wf-fail-2",
            "source": "temporal_visibility",
            "family": "PLT",
            "card_key": "PLT-502",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "TIMED_OUT",
            "error_type": "TimeoutError",
            "message": "psql unavailable connecting to container ah-postgres after 30s",
            "ts": "2026-12-30T08:02:00Z",
        },
        {
            "event_id": "wf-fail-3",
            "source": "temporal_visibility",
            "family": "PLT",
            "card_key": "PLT-503",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "TERMINATED",
            "error_type": "RuntimeError",
            "message": "database unavailable: connection refused to postgres on 127.0.0.1:5432",
            "ts": "2026-12-30T08:03:00Z",
        },
        {
            "event_id": "disp-ref-1",
            "source": "routing_ledger",
            "family": "PLT",
            "card_key": "PLT-504",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "refused",
            "error_type": "RoutingLedgerWriteError",
            "message": "routing ledger write failed before dispatch: postgres unreachable",
            "ts": "2026-12-30T08:04:00Z",
        },
        {
            "event_id": "disp-ref-2",
            "source": "routing_ledger",
            "family": "PLT",
            "card_key": "PLT-505",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "refused",
            "error_type": "RoutingLedgerWriteError",
            "message": "psql failed: no such container ah-postgres",
            "ts": "2026-12-30T08:05:00Z",
        },
    ]


def test_feature_plt_730_parses_all_13_scenarios_with_traceability_tags():
    text = FEATURE.read_text(encoding="utf-8")
    for tag in ("@PLT-730", "@UC-PLT-730", "@PLT-FS-730", "@PLT-F730", "@journey"):
        assert tag in text, f"missing tag {tag}"
    scenarios = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("Scenario:")]
    assert len(scenarios) == 13, scenarios
    expected_titles = [
        "Scenario: Repeated failures share one remediation",
        "Scenario: Repeated scans do not duplicate remediation",
        "Scenario: Remediation follows input soundness",
        "Scenario: Missing capability tier remains owned by the refusal fix",
        "Scenario: Unknown cause survives model failure",
        "Scenario: Unsafe dispatch stays refused",
        "Scenario: No failures",
        "Scenario: Error signatures normalize variable details",
        "Scenario: Issue filing is deduplicated per cause",
        "Scenario: Transient and test events do not file issues",
        "Scenario: Superseded work is not revived",
        "Scenario: Issue filing is unavailable",
        "Scenario: Journey from trigger to persisted result after restart",
    ]
    assert scenarios == expected_titles


def test_config_root_cause_diagnosis_env_single_loader_defaults_and_overrides():
    from orchestrator import config as cfg_mod

    defaults = cfg_mod.root_cause_diagnosis_env(env={})
    assert defaults["schedule_id"] == "root-cause-diagnosis-15m"
    assert defaults["interval_s"] == 900
    assert defaults["overlap_policy"] == "SKIP"
    assert defaults["namespace"] == "agentops"
    assert defaults["pg_container"] == "ah-postgres"
    assert defaults["pg_db"] == "agent_economics"
    assert defaults["pg_schema"] == "root_cause_diagnosis"
    assert "PLT-244" in defaults["superseded_cards"]

    custom = cfg_mod.root_cause_diagnosis_env(
        env={
            "ROOT_CAUSE_DIAGNOSIS_SCHEDULE_ID": "diag-custom",
            "ROOT_CAUSE_DIAGNOSIS_INTERVAL_S": "600",
            "ROOT_CAUSE_DIAGNOSIS_PAUSED": "true",
            "ROOT_CAUSE_DIAGNOSIS_PG_SCHEMA": "root_cause_diagnosis_t1234",
            "ROOT_CAUSE_DIAGNOSIS_FAMILIES": "PLT,DEN",
        }
    )
    assert custom["schedule_id"] == "diag-custom"
    assert custom["interval_s"] == 600
    assert custom["paused"] is True
    assert custom["pg_schema"] == "root_cause_diagnosis_t1234"
    assert custom["families"] == ("PLT", "DEN")


def test_scenario_1_and_2_repeated_failures_group_one_remediation_and_idempotent_rescan(tmp_path, pg_diag_store):
    from orchestrator import debt_escalation as DE
    from orchestrator import root_cause_diagnosis as RCD

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    issues = _FakeIssueAdapter()
    events = _infra_five_events()

    res1 = RCD.run_family_diagnosis_pipeline(
        "PLT",
        window_id="2026-12-30T08:15:00Z",
        events=events,
        store=pg_diag_store,
        debt_store=debt_store,
        issue_adapter=issues,
    )
    assert len(res1["groups"]) == 1
    grp = res1["groups"][0]
    assert grp["classification"] == "infrastructure"
    assert grp["root_cause_key"] == "infrastructure:postgres-unavailable"
    assert grp["occurrence_count"] == 5
    assert grp["responsible_role"] == "platform-sre"
    assert grp["remediation_debt_id"].startswith("DEBT-PLT-")
    assert len(grp["signatures"]) >= 2
    assert set(grp["affected_cards"]) == {"PLT-501", "PLT-502", "PLT-503", "PLT-504", "PLT-505"}
    open_debts = debt_store.open_debt_for(family="PLT")
    assert len(open_debts) == 1
    assert open_debts[0]["debt_id"] == grp["remediation_debt_id"]

    # Scenario 2: Re-scan same 5 events plus 1 new matching event
    new_ev = {
        "event_id": "wf-fail-6",
        "source": "temporal_visibility",
        "family": "PLT",
        "card_key": "PLT-506",
        "workflow_id": "chief-PLT",
        "task_queue": "chief-plt",
        "status": "FAILED",
        "error_type": "ActivityError",
        "message": "postgres unreachable at 10.0.0.99:5432",
        "ts": "2026-12-30T08:20:00Z",
    }
    res2 = RCD.run_family_diagnosis_pipeline(
        "PLT",
        window_id="2026-12-30T08:30:00Z",
        events=events + [new_ev],
        store=pg_diag_store,
        debt_store=debt_store,
        issue_adapter=issues,
    )
    assert len(res2["groups"]) == 1
    grp2 = res2["groups"][0]
    assert grp2["occurrence_count"] == 6, "count must increment only for the 1 new event"
    assert grp2["remediation_debt_id"] == grp["remediation_debt_id"]
    assert len(debt_store.open_debt_for(family="PLT")) == 1, "must not duplicate open remediation"


def test_scenario_3_remediation_follows_input_soundness(tmp_path, pg_diag_store):
    from orchestrator import debt_escalation as DE
    from orchestrator import root_cause_diagnosis as RCD

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    events = [
        {
            "event_id": "unsound-1",
            "source": "temporal_visibility",
            "family": "DEN",
            "card_key": "DEN-401",
            "workflow_id": "chief-DEN",
            "task_queue": "chief-den",
            "status": "FAILED",
            "error_type": "ValueError",
            "message": "malformed draft: missing Band header and ambiguous scope in order spec",
            "input_sound": False,
            "ts": "2026-12-30T08:10:00Z",
        },
        {
            "event_id": "sound-1",
            "source": "temporal_visibility",
            "family": "DEN",
            "card_key": "DEN-402",
            "workflow_id": "chief-DEN",
            "task_queue": "chief-den",
            "status": "FAILED",
            "error_type": "AssertionError",
            "message": "repeated rework test failure in citation guardrail parser",
            "input_sound": True,
            "rework_round": 2,
            "ts": "2026-12-30T08:11:00Z",
        },
    ]
    res = RCD.run_family_diagnosis_pipeline(
        "DEN",
        window_id="2026-12-30T08:15:00Z",
        events=events,
        store=pg_diag_store,
        debt_store=debt_store,
    )
    by_cls = {g["classification"]: g for g in res["groups"]}
    assert "input" in by_cls and "code" in by_cls
    assert by_cls["input"]["input_sound"] is False
    assert by_cls["input"]["recommended_action"] == "reauthor_order_refined_scope"
    assert "re-author" in by_cls["input"]["remediation_summary"].lower()
    assert "refined scope" in by_cls["input"]["remediation_summary"].lower()

    assert by_cls["code"]["input_sound"] is True
    assert by_cls["code"]["recommended_action"] == "escalate_capable_agent"
    assert "escalat" in by_cls["code"]["remediation_summary"].lower()
    assert "capable" in by_cls["code"]["remediation_summary"].lower()


def test_scenario_4_missing_capability_tier_linked_to_pr191_with_no_extra_recovery(tmp_path, pg_diag_store, monkeypatch):
    from orchestrator import debt_escalation as DE
    from orchestrator import missing_tier_recovery as MTR
    from orchestrator import root_cause_diagnosis as RCD

    reauthor_dir = tmp_path / ".reauthor"
    reauthor_dir.mkdir()
    (reauthor_dir / "missing-tier-reconcile.json").write_text(
        json.dumps(
            {
                "attempts": {
                    "PLT-165:1": {"card_key": "PLT-165", "action": "reauthor", "reauthor_request": "reauthor-plt-165.md"},
                    "PLT-182:1": {"card_key": "PLT-182", "action": "reauthor", "reauthor_request": "reauthor-plt-182.md"},
                    "PLT-276:1": {"card_key": "PLT-276", "action": "scored", "band": "S3"},
                }
            }
        ),
        encoding="utf-8",
    )

    rescore_called = []
    monkeypatch.setattr(MTR, "rescore_unrouted_card", lambda *a, **kw: rescore_called.append(a))

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    issues = _FakeIssueAdapter()
    events = [
        {
            "event_id": f"mct-{card}",
            "source": "routing_ledger",
            "family": "PLT",
            "card_key": card,
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "refused",
            "error_type": "MissingCapabilityTierError",
            "message": f"missing or unknown routed capability_tier '' and no routing_decision for {card}",
            "ts": "2026-12-30T08:05:00Z",
        }
        for card in ("PLT-165", "PLT-182", "PLT-276")
    ]
    res = RCD.run_family_diagnosis_pipeline(
        "PLT",
        window_id="2026-12-30T08:15:00Z",
        events=events,
        store=pg_diag_store,
        debt_store=debt_store,
        issue_adapter=issues,
        reauthor_dir=reauthor_dir,
    )
    assert len(res["groups"]) == 1
    grp = res["groups"][0]
    assert grp["classification"] == "routing"
    assert grp["root_cause_key"] == "routing:missing-capability-tier"
    assert grp["occurrence_count"] == 3
    assert set(grp["affected_cards"]) == {"PLT-165", "PLT-182", "PLT-276"}
    assert grp["owned_by_existing_recovery"] is True
    assert "PR #191" in grp["linked_recovery"]["owner"]
    assert set(grp["linked_recovery"]["reconciled_cards"]) == {"PLT-165", "PLT-182", "PLT-276"}
    assert rescore_called == [], "must not call PR #191 rescore"
    assert list(reauthor_dir.glob("reauthor-*.md")) == [], "must not create additional re-authoring requests"
    assert debt_store.open_debt_for(family="PLT") == [], "must not create duplicate recovery debt"
    assert issues.create_calls == [], "must not file a separate issue for PR #191 refusals"


def test_scenario_5_unknown_cause_survives_no_routing_and_model_timeout(tmp_path, pg_diag_store):
    from orchestrator import debt_escalation as DE
    from orchestrator import model_routing as MR
    from orchestrator import root_cause_diagnosis as RCD

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    model_calls: list[dict] = []

    def tracking_invoker(prompt: str, *, decision: dict, timeout_s: int) -> str:
        model_calls.append({"prompt": prompt, "decision": decision})
        raise TimeoutError("model backend timed out")

    sample_home_path = "/" + "home/sample-role/secret/run.py"
    ev = {
        "event_id": "unk-1",
        "source": "temporal_visibility",
        "family": "OPF",
        "card_key": "OPF-91",
        "workflow_id": "chief-OPF",
        "task_queue": "chief-opf",
        "status": "FAILED",
        "error_type": "OpaqueFrobnicatorFault",
        "message": f"frobnicator phase mismatch at {sample_home_path} with {_fake_gh_token()}",
        "ts": "2026-12-30T08:10:00Z",
    }

    # Case A: No routing decision -> zero unrouted model calls
    ledger_a = MR.AgentEconomicsLedger(tmp_path / "ledger_a.jsonl")
    res_a = RCD.run_family_diagnosis_pipeline(
        "OPF",
        window_id="2026-12-30T08:15:00Z",
        events=[ev],
        store=pg_diag_store,
        debt_store=debt_store,
        routing_decision_provider=lambda _g: None,
        model_invoker=tracking_invoker,
        routing_ledger=ledger_a,
    )
    assert model_calls == [], "no unrouted model call may occur"
    grp_a = res_a["groups"][0]
    assert grp_a["classification"] == "unknown"
    assert grp_a["model_fallback_status"] == "refused_unrouted"
    blob_a = json.dumps(grp_a)
    assert "sample-role" not in blob_a and _fake_gh_token() not in blob_a

    # Case B: Valid scored routing decision, model times out -> survives cleanly as unknown
    routed = MR.compute_routing_decision(card_key="OPF-91", family="OPF", role="reviewer", band="S3")
    ev2 = {**ev, "event_id": "unk-2", "ts": "2026-12-30T08:25:00Z"}
    res_b = RCD.run_family_diagnosis_pipeline(
        "OPF",
        window_id="2026-12-30T08:30:00Z",
        events=[ev2],
        store=pg_diag_store,
        debt_store=debt_store,
        routing_decision_provider=lambda _g: routed,
        model_invoker=tracking_invoker,
        routing_ledger=ledger_a,
    )
    assert len(model_calls) == 1
    assert "<UNTRUSTED_DIAGNOSTIC_DATA>" in model_calls[0]["prompt"]
    assert "sample-role" not in model_calls[0]["prompt"]
    assert _fake_gh_token() not in model_calls[0]["prompt"]
    grp_b = res_b["groups"][0]
    assert grp_b["classification"] == "unknown"
    assert grp_b["model_fallback_status"] == "model_failed_or_timed_out"


def test_scenario_6_unsafe_dispatch_stays_refused_and_redacts_secrets_and_pii(tmp_path, pg_diag_store):
    from orchestrator import debt_escalation as DE
    from orchestrator import root_cause_diagnosis as RCD

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    sample_email_1 = "role.one" + "@example.invalid"
    sample_email_2 = "role.two" + "@example.invalid"
    sample_users_path = "/" + "Users/sample-role/project/app.py"
    events = [
        {
            "event_id": "unsafe-1",
            "source": "routing_ledger",
            "family": "MSF",
            "card_key": "MSF-88",
            "workflow_id": "chief-MSF",
            "task_queue": "chief-msf",
            "status": "refused",
            "error_type": "MissingRoutingDecisionError",
            "message": f"dispatch refused: no routing decision; header {_fake_bearer()} user={sample_email_1}",
            "ts": "2026-12-30T08:12:00Z",
        },
        {
            "event_id": "unsafe-2",
            "source": "routing_ledger",
            "family": "MSF",
            "card_key": "MSF-89",
            "workflow_id": "chief-MSF",
            "task_queue": "chief-msf",
            "status": "refused",
            "error_type": "SecurityViolationError",
            "message": f"security violation secret_leak detected {_fake_gh_token()} in {sample_users_path} contact {sample_email_2}",
            "ts": "2026-12-30T08:13:00Z",
        },
    ]
    res = RCD.run_family_diagnosis_pipeline(
        "MSF",
        window_id="2026-12-30T08:15:00Z",
        events=events,
        store=pg_diag_store,
        debt_store=debt_store,
    )
    assert len(res["groups"]) == 2
    for g in res["groups"]:
        assert g["dispatch_remains_refused"] is True
        assert g["auto_retried"] is False
    stored_blob = json.dumps(pg_diag_store.list_groups(family="MSF")) + debt_store.path.read_text(encoding="utf-8")
    for forbidden in (_fake_gh_token(), _fake_bearer(), sample_email_1, sample_email_2, "sample-role"):
        assert forbidden not in stored_blob, f"leaked {forbidden!r}"


def test_scenario_7_no_failures_creates_no_group_remediation_or_model_call(tmp_path, pg_diag_store):
    from orchestrator import debt_escalation as DE
    from orchestrator import root_cause_diagnosis as RCD

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    issues = _FakeIssueAdapter()
    model_called = []
    res = RCD.run_family_diagnosis_pipeline(
        "LEND",
        window_id="2026-12-30T08:15:00Z",
        events=[],
        store=pg_diag_store,
        debt_store=debt_store,
        issue_adapter=issues,
        model_invoker=lambda *a, **kw: model_called.append(a),
    )
    assert res["groups"] == []
    assert res["new_events"] == 0
    assert pg_diag_store.list_groups(family="LEND") == []
    assert debt_store.open_debt_for(family="LEND") == []
    assert issues.create_calls == []
    assert model_called == []


def test_scenario_8_error_signatures_normalize_timestamps_ids_paths_and_strip_secrets():
    from orchestrator import root_cause_diagnosis as RCD

    sample_path_1 = "/" + "home/role-a/work/a.py"
    sample_path_2 = "/" + "opt/runtime/worker/b.py"
    msg1 = (
        "\x1b[31mERROR\x1b[0m 2026-12-30T08:01:22Z workflow_id=wf-abc12345 "
        f"run_id=550e8400-e29b-41d4-a716-446655440000 file={sample_path_1} token={_fake_gh_token()} "
        "connection refused to 10.1.2.3:5432 for PLT-101"
    )
    msg2 = (
        "\x1b[31mERROR\x1b[0m 2026-12-30T09:44:59Z workflow_id=wf-def67890 "
        f"run_id=11111111-2222-3333-4444-555555555555 file={sample_path_2} "
        "connection refused to 192.168.1.9:5432 for PLT-999"
    )
    sig1 = RCD.compute_error_signature("ConnectionRefusedError", msg1)
    sig2 = RCD.compute_error_signature("ConnectionRefusedError", msg2)
    assert sig1 == sig2
    redacted = RCD.redact_evidence(msg1)
    for forbidden in ("\x1b[", "role-a", "runtime/worker", _fake_gh_token(), "10.1.2.3"):
        assert forbidden not in sig1
        assert forbidden not in redacted


def test_scenario_9_issue_filing_deduplicated_per_cause_and_updated_once_per_run(tmp_path, pg_diag_store):
    from orchestrator import debt_escalation as DE
    from orchestrator import root_cause_diagnosis as RCD

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    issues = _FakeIssueAdapter()
    cfg_path_1 = "/" + "opt/runtime/cfg.yaml"
    cfg_path_2 = "/" + "etc/agent-host/env"
    ev1 = {
        "event_id": "c-1",
        "source": "temporal_visibility",
        "family": "DEN",
        "card_key": "DEN-601",
        "workflow_id": "chief-DEN",
        "task_queue": "chief-den",
        "status": "FAILED",
        "error_type": "ConfigError",
        "message": f"missing required config key kaneo.base_url at {cfg_path_1}",
        "ts": "2026-12-30T08:01:00Z",
        "recent_changes": ["commit abc1234"],
    }
    ev2 = {
        "event_id": "c-2",
        "source": "temporal_visibility",
        "family": "DEN",
        "card_key": "DEN-602",
        "workflow_id": "chief-DEN",
        "task_queue": "chief-den",
        "status": "FAILED",
        "error_type": "PermissionError",
        "message": f"configuration permission denied reading {cfg_path_2}",
        "ts": "2026-12-30T08:02:00Z",
    }
    res1 = RCD.run_family_diagnosis_pipeline(
        "DEN",
        window_id="2026-12-30T08:15:00Z",
        events=[ev1, ev2],
        store=pg_diag_store,
        debt_store=debt_store,
        issue_adapter=issues,
    )
    assert len(issues.create_calls) == 1
    created = issues.create_calls[0]
    assert created["repo"] == "COPUR/daily-ev-news-agent"
    grp = res1["groups"][0]
    assert len(grp["signatures"]) == 2
    assert grp["issue_ref"] == created["ref"]
    assert grp["remediation_debt_id"] in created["body"]
    assert "configuration" in created["body"].lower()
    assert "DEN" in created["body"]
    assert "correlation" in created["body"].lower()
    assert "/opt/runtime" not in created["body"] and "/etc/agent-host" not in created["body"]

    # Later run with recurrence updates the SAME issue without opening another
    ev3 = {
        "event_id": "c-3",
        "source": "temporal_visibility",
        "family": "DEN",
        "card_key": "DEN-603",
        "workflow_id": "chief-DEN",
        "task_queue": "chief-den",
        "status": "FAILED",
        "error_type": "ConfigError",
        "message": "missing required config key kaneo.base_url",
        "ts": "2026-12-30T08:22:00Z",
    }
    res2 = RCD.run_family_diagnosis_pipeline(
        "DEN",
        window_id="2026-12-30T08:30:00Z",
        events=[ev1, ev2, ev3],
        store=pg_diag_store,
        debt_store=debt_store,
        issue_adapter=issues,
    )
    assert len(issues.create_calls) == 1, "recurrence must not open a second issue"
    assert len(issues.comments) == 1
    assert issues.comments[0]["repo"] == "COPUR/daily-ev-news-agent"
    assert issues.comments[0]["number"] == created["number"]
    assert res2["groups"][0]["occurrence_count"] == 3


def test_scenario_10_transient_and_test_pollution_never_file_issues_or_debt(tmp_path, pg_diag_store):
    from orchestrator import debt_escalation as DE
    from orchestrator import root_cause_diagnosis as RCD

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    issues = _FakeIssueAdapter()
    events = [
        {
            "event_id": "tr-1",
            "source": "temporal_visibility",
            "family": "PLT",
            "card_key": "PLT-701",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "FAILED",
            "error_type": "HTTPError",
            "message": "HTTP 429 rate limit exceeded; Retry-After: 30",
            "ts": "2026-12-30T08:01:00Z",
        },
        {
            "event_id": "tp-1",
            "source": "temporal_visibility",
            "family": "PLT",
            "card_key": "PLT-702",
            "workflow_id": "it-den87-smoke",
            "task_queue": "chief-acceptance-999",
            "status": "FAILED",
            "error_type": "RuntimeError",
            "message": "boom: bad repo fixture failure",
            "ts": "2026-12-30T08:02:00Z",
        },
    ]
    res = RCD.run_family_diagnosis_pipeline(
        "PLT",
        window_id="2026-12-30T08:15:00Z",
        events=events,
        store=pg_diag_store,
        debt_store=debt_store,
        issue_adapter=issues,
    )
    classes = {g["classification"] for g in res["groups"]}
    assert classes == {"transient", "test_pollution"}
    assert issues.create_calls == []
    assert debt_store.open_debt_for(family="PLT") == []


def test_scenario_11_superseded_pr164_and_plt244_never_create_debt_rework_or_issues(tmp_path, pg_diag_store):
    from orchestrator import debt_escalation as DE
    from orchestrator import root_cause_diagnosis as RCD

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    issues = _FakeIssueAdapter()
    events = [
        {
            "event_id": "sup-1",
            "source": "temporal_visibility",
            "family": "PLT",
            "card_key": "PLT-244",
            "pr_ref": "COPUR/chief-orchestrator#164",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "FAILED",
            "error_type": "RuntimeError",
            "message": "failure referencing COPUR/chief-orchestrator#164 for PLT-244",
            "ts": "2026-12-30T08:01:00Z",
        },
        {
            "event_id": "sup-2",
            "source": "debt_ledger",
            "family": "PLT",
            "card_key": "PLT-999",
            "pr_ref": "COPUR/chief-orchestrator#164",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "FAILED",
            "error_type": "ActivityError",
            "message": "closed pull request 164 stale failure",
            "ts": "2026-12-30T08:02:00Z",
        },
    ]
    res = RCD.run_family_diagnosis_pipeline(
        "PLT",
        window_id="2026-12-30T08:15:00Z",
        events=events,
        store=pg_diag_store,
        debt_store=debt_store,
        issue_adapter=issues,
    )
    assert res["superseded_skipped"] == 2
    assert debt_store.open_debt_for(family="PLT") == []
    assert issues.create_calls == []


def test_scenario_12_issue_filing_unavailable_keeps_remediation_and_does_not_block_other_families(tmp_path, pg_diag_store):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import debt_escalation as DE
    from orchestrator import root_cause_diagnosis as RCD

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    issues = _FakeIssueAdapter(fail_families={"DEN"})

    events_by_family = {
        "DEN": [
            {
                "event_id": "den-f1",
                "source": "temporal_visibility",
                "family": "DEN",
                "card_key": "DEN-801",
                "workflow_id": "chief-DEN",
                "task_queue": "chief-den",
                "status": "FAILED",
                "error_type": "RuntimeError",
                "message": "disk full: no space left on device",
                "ts": "2026-12-30T08:01:00Z",
            }
        ],
        "MSF": [
            {
                "event_id": "msf-f1",
                "source": "temporal_visibility",
                "family": "MSF",
                "card_key": "MSF-801",
                "workflow_id": "chief-MSF",
                "task_queue": "chief-msf",
                "status": "FAILED",
                "error_type": "RuntimeError",
                "message": "disk full: no space left on device",
                "ts": "2026-12-30T08:02:00Z",
            }
        ],
    }

    RCD.set_diagnosis_runtime_hooks(
        store=pg_diag_store,
        debt_store=debt_store,
        issue_adapter=issues,
        event_collector=lambda fam, since_ts=None: list(events_by_family.get(fam, [])),
    )
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                async with Worker(
                    env.client,
                    task_queue="diag-test-s12",
                    workflows=RCD.WORKFLOWS,
                    activities=RCD.ACTIVITIES,
                    activity_executor=ex,
                ):
                    return await env.client.execute_workflow(
                        RCD.RootCauseDiagnosisWorkflow.run,
                        {
                            "families": ["DEN", "MSF"],
                            "window_id": "2026-12-30T08:15:00Z",
                            "upsert_sa": False,
                        },
                        id="/plt/orchestrator-diagnosis/uc-plt-730/mvp-1/root-cause-diagnosis/v01/s12",
                        task_queue="diag-test-s12",
                    )

        out = asyncio.run(_run())
    finally:
        RCD.clear_diagnosis_runtime_hooks()

    den_grp = out["families"]["DEN"]["groups"][0]
    msf_grp = out["families"]["MSF"]["groups"][0]
    assert den_grp["remediation_debt_id"].startswith("DEBT-DEN-")
    assert den_grp["issue_filing_status"] == "failed"
    assert den_grp["issue_filing_error"]
    assert len(debt_store.open_debt_for(family="DEN")) == 1

    assert msf_grp["remediation_debt_id"].startswith("DEBT-MSF-")
    assert msf_grp["issue_filing_status"] == "filed"
    assert msf_grp["issue_ref"].startswith("COPUR/MasruFi_Framework#")
    assert len(debt_store.open_debt_for(family="MSF")) == 1


def test_temporal_schedule_registers_search_attributes_before_creating_15m_skip_schedule():
    from orchestrator import root_cause_diagnosis as RCD

    order: list[str] = []
    client = MagicMock()
    client.namespace = "agentops"

    async def _add_sa(req):
        order.append("register_sa")
        assert "DiagnosticCause" in req.search_attributes
        assert "DiagnosticRole" in req.search_attributes

    async def _create_sched(sid, sched):
        order.append(f"create_schedule:{sid}")
        assert sched.policy.overlap.name == "SKIP"
        assert int(sched.spec.intervals[0].every.total_seconds()) == 900

    client.operator_service.add_search_attributes = AsyncMock(side_effect=_add_sa)
    client.create_schedule = AsyncMock(side_effect=_create_sched)

    res = asyncio.run(RCD.ensure_root_cause_diagnosis_schedule(client))
    assert order == ["register_sa", "create_schedule:root-cause-diagnosis-15m"]
    assert res["overlap_policy"] == "SKIP"
    assert res["interval_s"] == 900
    assert res["already_exists"] is False

    # Idempotent when both SA and schedule already exist
    client.operator_service.add_search_attributes = AsyncMock(side_effect=RuntimeError("already exists"))
    client.create_schedule = AsyncMock(side_effect=RuntimeError("Schedule already exists"))
    res2 = asyncio.run(RCD.ensure_root_cause_diagnosis_schedule(client))
    assert res2["already_exists"] is True


def test_workflow_signals_update_resolution_and_capped_debt_delivery(tmp_path, pg_diag_store):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import debt_escalation as DE
    from orchestrator import root_cause_diagnosis as RCD

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    # Pre-seed existing debt to verify we never void/clear existing debt and respect debt cap
    pre = debt_store.record_debt(
        family="PLT",
        repo="COPUR/chief-orchestrator",
        card_key="PLT-100",
        gate="gate_b",
        finding="existing open debt must stay intact",
        severity="major",
        src_ref="COPUR/chief-orchestrator#175",
    )

    RCD.set_diagnosis_runtime_hooks(
        store=pg_diag_store,
        debt_store=debt_store,
        event_collector=lambda _fam, since_ts=None: [],
    )
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                async with Worker(
                    env.client,
                    task_queue="diag-test-sig-upd",
                    workflows=RCD.WORKFLOWS,
                    activities=RCD.ACTIVITIES,
                    activity_executor=ex,
                ):
                    h = await env.client.start_workflow(
                        RCD.RootCauseDiagnosisWorkflow.run,
                        {
                            "families": ["PLT"],
                            "window_id": "2026-12-30T08:15:00Z",
                            "continuous": True,
                            "upsert_sa": False,
                        },
                        id="/plt/orchestrator-diagnosis/uc-plt-730/mvp-1/root-cause-diagnosis/v01/sig",
                        task_queue="diag-test-sig-upd",
                    )
                    await h.signal(
                        RCD.RootCauseDiagnosisWorkflow.ingest_event,
                        {
                            "event_id": "sig-ev-1",
                            "source": "signal",
                            "family": "PLT",
                            "card_key": "PLT-610",
                            "workflow_id": "chief-PLT",
                            "task_queue": "chief-plt",
                            "status": "FAILED",
                            "error_type": "RuntimeError",
                            "message": "postgres unreachable during commit",
                            "ts": "2026-12-30T08:16:00Z",
                        },
                    )
                    await h.signal(RCD.RootCauseDiagnosisWorkflow.trigger_scan, {"window_id": "2026-12-30T08:20:00Z"})
                    summary = {}
                    for _ in range(100):
                        summary = await h.query(RCD.RootCauseDiagnosisWorkflow.diagnosis_summary)
                        if summary.get("groups"):
                            break
                        await asyncio.sleep(0.05)
                    assert summary["groups"], summary
                    cause_key = summary["groups"][0]["root_cause_key"]
                    resolved = await h.execute_update(
                        RCD.RootCauseDiagnosisWorkflow.mark_cause_resolved,
                        {
                            "family": "PLT",
                            "root_cause_key": cause_key,
                            "verified_by": "platform-sre",
                            "verification_ref": "verify-run-42",
                        },
                    )
                    await h.signal(RCD.RootCauseDiagnosisWorkflow.stop, {})
                    await h.result()
                    return summary, resolved

        summary, resolved = asyncio.run(_run())
    finally:
        RCD.clear_diagnosis_runtime_hooks()

    assert resolved["status"] == "resolved"
    assert resolved["verified_by"] == "platform-sre"
    # Existing pre-seeded debt must NOT be voided or cleared
    open_ids = {d["debt_id"] for d in debt_store.open_debt_for(family="PLT")}
    assert pre["debt_id"] in open_ids
    # Capped debt delivery attaches open debt within existing limit
    attached = RCD.attach_diagnostic_debt_to_order(
        "ORDERS v2\nCard: PLT-611\nFamily: PLT\n",
        debt_store=debt_store,
        family="PLT",
        repo="COPUR/chief-orchestrator",
    )
    assert "Debt to clear:" in attached["order_text"]
    assert len(attached["attached"]) <= DE.DEFAULT_DEBT_ATTACH_LIMIT


def test_worker_registers_root_cause_diagnosis_workflows_and_activities():
    from orchestrator import root_cause_diagnosis as RCD
    from orchestrator import worker as W

    for wf in RCD.WORKFLOWS:
        assert wf in W.WORKFLOWS
    for act in RCD.ACTIVITIES:
        assert act in W.ACTS


def test_github_app_issue_adapter_commands_and_pg_drop_guard():
    from orchestrator import root_cause_diagnosis as RCD

    seen_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str], *, timeout: int = 30):
        seen_cmds.append(cmd)
        if "list" in cmd:
            return 0, json.dumps([]), ""
        if "create" in cmd:
            return 0, "https://github.com/COPUR/chief-orchestrator/issues/321\n", ""
        if "comment" in cmd:
            return 0, "https://github.com/COPUR/chief-orchestrator/issues/321#issuecomment-1\n", ""
        return 1, "", "unexpected"

    adapter = RCD.GitHubAppIssueAdapter(gh_app_bin="/opt/agent-host/bin/gh-app", runner=fake_runner)
    assert adapter.find_open_issue("COPUR/chief-orchestrator", "infrastructure:postgres-unavailable") is None
    created = adapter.create_issue(
        "COPUR/chief-orchestrator",
        "Root cause: infrastructure:postgres-unavailable",
        "Anonymized diagnostic body",
        ["root-cause-diagnosis"],
        root_cause_key="infrastructure:postgres-unavailable",
    )
    assert created["number"] == 321
    assert created["ref"] == "COPUR/chief-orchestrator#321"
    adapter.comment_issue("COPUR/chief-orchestrator", 321, "Recurrence update")
    assert len(seen_cmds) == 3

    with pytest.raises(RCD.DiagnosisStoreError, match="refuse"):
        RCD.PgDiagnosisStore(schema="root_cause_diagnosis").drop_test_schema()
    for bad_db in ("temporal", "temporal_visibility", "kaneo", "postgres"):
        with pytest.raises(RCD.DiagnosisStoreError, match="refuse"):
            RCD.PgDiagnosisStore(db=bad_db)


def test_collect_diagnostic_events_from_visibility_routing_ledger_debt_and_signals(tmp_path):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from orchestrator import debt_escalation as DE
    from orchestrator import model_routing as MR
    from orchestrator import root_cause_diagnosis as RCD

    # 1. Async Temporal visibility reader collects Failed/TimedOut/Terminated and filters by family
    class _FakeStatus:
        def __init__(self, name: str) -> None:
            self.name = name

    class _FakeClient:
        async def list_workflows(self, query: str):
            assert "ExecutionStatus IN ('Failed', 'TimedOut', 'Terminated')" in query
            items = [
                SimpleNamespace(
                    id="chief-PLT-1",
                    run_id="r1",
                    task_queue="chief-plt",
                    status=_FakeStatus("WORKFLOW_EXECUTION_STATUS_FAILED"),
                    search_attributes={"Chief": ["PLT"], "CardKey": ["PLT-401"]},
                    start_time=datetime(2026, 12, 30, 8, 5, tzinfo=timezone.utc),
                ),
                SimpleNamespace(
                    id="chief-DEN-1",
                    run_id="r2",
                    task_queue="chief-den",
                    status=_FakeStatus("WORKFLOW_EXECUTION_STATUS_TIMED_OUT"),
                    search_attributes={"Chief": ["DEN"], "CardKey": ["DEN-401"]},
                    start_time=datetime(2026, 12, 30, 8, 6, tzinfo=timezone.utc),
                ),
                SimpleNamespace(
                    id="wf-plt-term",
                    run_id="r3",
                    task_queue="chief-plt",
                    status=_FakeStatus("WORKFLOW_EXECUTION_STATUS_TERMINATED"),
                    search_attributes={},
                    start_time=datetime(2026, 12, 30, 8, 7, tzinfo=timezone.utc),
                ),
            ]
            for it in items:
                yield it

    vis_events = asyncio.run(
        RCD.read_temporal_visibility_failures(_FakeClient(), "PLT", since_ts="2026-12-30T08:00:00Z")
    )
    assert len(vis_events) == 2
    assert {e["status"] for e in vis_events} == {"FAILED", "TERMINATED"}

    # 2. Full collector: visibility + routing ledger (refused + repeated rework) + debt store (routing_ledger only, never self) + signals
    ledger = MR.AgentEconomicsLedger(tmp_path / "ae.jsonl")
    ledger.append(
        {
            "dispatch_key": "dk-ref-1",
            "family": "PLT",
            "card_key": "PLT-402",
            "status": "refused",
            "event": "routing_refused",
            "reason": "no routing decision",
            "updated_at": "2026-12-30T08:08:00Z",
        }
    )
    ledger.append(
        {
            "dispatch_key": "dk-rew-1",
            "family": "PLT",
            "card_key": "PLT-403",
            "status": "running",
            "rework_round": 2,
            "rationale": "repeated test failure",
            "updated_at": "2026-12-30T08:09:00Z",
        }
    )
    ledger.append(
        {
            "dispatch_key": "dk-old",
            "family": "PLT",
            "card_key": "PLT-400",
            "status": "refused",
            "updated_at": "2026-12-29T00:00:00Z",
        }
    )
    ledger.append({"dispatch_key": "dk-den", "family": "DEN", "card_key": "DEN-1", "status": "refused", "updated_at": "2026-12-30T08:09:00Z"})

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    debt_store.record_debt(
        family="PLT",
        repo="COPUR/chief-orchestrator",
        card_key="PLT-404",
        gate="routing_ledger",
        finding="postgres unreachable",
        severity="major",
        src_ref="dispatch:PLT-404:1",
    )
    debt_store.record_debt(
        family="PLT",
        repo="COPUR/chief-orchestrator",
        card_key="PLT-405",
        gate="root_cause_diagnosis",
        finding="must never self-ingest",
        severity="major",
        src_ref="root-cause:infrastructure:postgres-unavailable",
    )

    collected = RCD.collect_diagnostic_events(
        "PLT",
        since_ts="2026-12-30T08:00:00Z",
        visibility_reader=lambda _f, _s: [{"status": "FAILED", "message": "vis fail", "card_key": "PLT-401"}, {"status": "COMPLETED", "message": "ignore"}],
        routing_ledger=ledger,
        debt_store=debt_store,
        extra_events=[{"family": "PLT", "card_key": "PLT-406", "message": "signal event"}, {"family": "DEN", "message": "other fam"}],
    )
    sources = [c["source"] for c in collected]
    assert "temporal_visibility" in sources
    assert "routing_ledger" in sources
    assert "debt_ledger" in sources
    assert "signal" in sources
    assert all(c.get("card_key") != "PLT-405" for c in collected), "must not self-ingest root_cause_diagnosis debt"
    assert all(c.get("card_key") != "PLT-400" for c in collected), "watermark since_ts filter must skip older entries"

    # Resilient when routing_ledger or debt_store raises
    class _Broken:
        def read_all(self):
            raise RuntimeError("ledger down")

        def open_debt_for(self, **_kw):
            raise RuntimeError("debt down")

    resilient = RCD.collect_diagnostic_events("PLT", routing_ledger=_Broken(), debt_store=_Broken())
    assert resilient == []


def test_explain_unknown_cause_success_non_unknown_invalid_routing_and_child_workflow_activity(tmp_path, pg_diag_store):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import debt_escalation as DE
    from orchestrator import model_routing as MR
    from orchestrator import root_cause_diagnosis as RCD

    # Non-unknown group -> never calls model
    out_non = RCD.explain_unknown_cause({"classification": "infrastructure"})
    assert out_non == {"model_called": False, "model_fallback_status": "not_applicable", "model_explanation": ""}

    # Invalid routing decision -> refused_unrouted, zero model call
    ledger = MR.AgentEconomicsLedger(tmp_path / "ledger.jsonl")
    out_bad = RCD.explain_unknown_cause(
        {"classification": "unknown", "family": "PLT", "root_cause_key": "unknown:abc", "affected_cards": ["PLT-777"]},
        routing_decision={"model": "unknown-model", "effort": "high"},
        model_invoker=lambda *_a, **_kw: pytest.fail("must not invoke model on invalid routing"),
        routing_ledger=ledger,
    )
    assert out_bad["model_called"] is False and out_bad["model_fallback_status"] == "refused_unrouted"

    # Valid routing decision + no invoker -> no_model_invoker
    routed = MR.compute_routing_decision(card_key="PLT-777", family="PLT", role="reviewer", band="S3")
    out_no_inv = RCD.explain_unknown_cause(
        {"classification": "unknown", "family": "PLT", "root_cause_key": "unknown:abc", "affected_cards": ["PLT-777"], "evidence_samples": ["mystery"]},
        routing_decision=routed,
        model_invoker=None,
        routing_ledger=ledger,
    )
    assert out_no_inv["model_fallback_status"] == "no_model_invoker"

    # Valid routing decision + working invoker -> explained via workflow activity
    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    sample_leak_path = "/" + "home/sample-x/y"
    RCD.set_diagnosis_runtime_hooks(
        store=pg_diag_store,
        debt_store=debt_store,
        routing_decision_provider=lambda _g: routed,
        model_invoker=lambda prompt, *, decision, timeout_s: f"hypothesis for {decision['concrete_model']} at {sample_leak_path}",
        routing_ledger=ledger,
        event_collector=lambda fam, since_ts=None: [
            {
                "event_id": "unk-wf-1",
                "family": fam,
                "card_key": "PLT-778",
                "workflow_id": "chief-PLT",
                "task_queue": "chief-plt",
                "status": "FAILED",
                "error_type": "OpaqueCustomFault",
                "message": "unclassified frobnicator drift",
                "ts": "2026-12-30T08:15:00Z",
            }
        ],
    )
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                async with Worker(
                    env.client,
                    task_queue="diag-test-unk",
                    workflows=RCD.WORKFLOWS,
                    activities=RCD.ACTIVITIES,
                    activity_executor=ex,
                ):
                    return await env.client.execute_workflow(
                        RCD.FamilyDiagnosisChildWorkflow.run,
                        {"family": "PLT", "window_id": "2026-12-30T08:15:00Z", "upsert_sa": False},
                        id="/plt/orchestrator-diagnosis/uc-plt-730/mvp-1/family-diagnosis/v01/plt-unk",
                        task_queue="diag-test-unk",
                    )

        res = asyncio.run(_run())
    finally:
        RCD.clear_diagnosis_runtime_hooks()

    grp = pg_diag_store.get_group("PLT", res["groups"][0]["root_cause_key"])
    assert grp is not None
    assert grp["model_fallback_status"] == "explained"
    assert "gemini-4-" in grp["model_explanation"]
    assert "sample-x" not in grp["model_explanation"]


def test_classification_branches_repo_resolution_issue_adapter_errors_and_store_guards(tmp_path, pg_diag_store):
    from orchestrator import root_cause_diagnosis as RCD

    # Exercise remaining root-cause key buckets
    assert RCD.compute_root_cause_key("infrastructure", "Error", "x", {"root_cause_hint": "custom_bucket"}) == "infrastructure:custom_bucket"
    assert RCD.compute_root_cause_key("infrastructure", "MemoryError", "out of memory oom") == "infrastructure:memory-exhausted"
    assert RCD.compute_root_cause_key("infrastructure", "RuntimeError", "temporal unreachable grpc") == "infrastructure:temporal-unavailable"
    assert RCD.compute_root_cause_key("infrastructure", "OSError", "connection refused") == "infrastructure:connection-refused"
    assert RCD.compute_root_cause_key("infrastructure", "TimeoutError", "heartbeat timeout") == "infrastructure:execution-timeout"
    assert RCD.compute_root_cause_key("infrastructure", "RuntimeError", "generic infra") == "infrastructure:runtime-fault"
    assert RCD.compute_root_cause_key("transient", "HTTPError", "503 service unavailable") == "transient:upstream-unavailable"

    # Repo resolution fallback to orchestrator config & default
    missing_refs = tmp_path / "no-refs.yaml"
    assert RCD.resolve_family_repo("DEN", ba_refs_path=missing_refs, cfg_data={"repos": [{"chief": "DEN", "repo": "COPUR/daily-ev-news-agent"}]}) == "COPUR/daily-ev-news-agent"
    assert RCD.resolve_family_repo("UNKNOWN_FAM", ba_refs_path=missing_refs, cfg_data={"repos": []}) == "COPUR/chief-orchestrator"

    # GitHubAppIssueAdapter error & existing-issue paths
    def _existing_runner(cmd, *, timeout=30):
        return 0, json.dumps([{"number": 77, "title": "Root cause: infrastructure:disk-exhausted", "body": ""}]), ""

    ad_ok = RCD.GitHubAppIssueAdapter(gh_app_bin="/opt/agent-host/bin/gh-app", runner=_existing_runner)
    found = ad_ok.find_open_issue("COPUR/chief-orchestrator", "infrastructure:disk-exhausted")
    assert found and found["number"] == 77

    ad_err = RCD.GitHubAppIssueAdapter(gh_app_bin="/opt/agent-host/bin/gh-app", runner=lambda _c, timeout=30: (1, "", "rate limited"))
    with pytest.raises(RuntimeError, match="gh issue list failed"):
        ad_err.find_open_issue("COPUR/chief-orchestrator", "x")
    with pytest.raises(RuntimeError, match="gh issue create failed"):
        ad_err.create_issue("COPUR/chief-orchestrator", "t", "b", ["lbl"])
    with pytest.raises(RuntimeError, match="gh issue comment failed"):
        ad_err.comment_issue("COPUR/chief-orchestrator", 1, "b")

    # PgDiagnosisStore guards & list_groups(family=None)
    with pytest.raises(RCD.DiagnosisStoreError, match="invalid diagnostic schema"):
        RCD.PgDiagnosisStore(schema="bad_schema")
    with pytest.raises(RCD.DiagnosisStoreError, match="invalid Postgres role"):
        pg_diag_store.admin.grant_writer(role="bad-role!")
    with pytest.raises(ValueError, match="requires"):
        pg_diag_store.mark_group_resolved(family="", root_cause_key="x", verified_by="r", verification_ref="v")
    with pytest.raises(ValueError, match="unknown diagnostic cause"):
        pg_diag_store.mark_group_resolved(family="PLT", root_cause_key="missing:key", verified_by="r", verification_ref="v")
    assert isinstance(pg_diag_store.list_groups(), list)

    # Worker boot schedule helper: matching queue, non-matching queue, and error swallowed cleanly
    from orchestrator import worker as W

    fake_client = MagicMock()
    fake_client.namespace = "agentops"
    fake_client.operator_service.add_search_attributes = AsyncMock(return_value=None)
    fake_client.create_schedule = AsyncMock(return_value=None)
    assert asyncio.run(W.maybe_ensure_root_cause_diagnosis_schedule(fake_client, {"worker": {"queue": "chief-den"}})) is None
    ensured = asyncio.run(W.maybe_ensure_root_cause_diagnosis_schedule(fake_client, {"worker": {"queue": "chief-plt"}}))
    assert ensured is not None and ensured["schedule_id"] == "root-cause-diagnosis-15m"
    fake_client.create_schedule = AsyncMock(side_effect=RuntimeError("boom"))
    assert asyncio.run(W.maybe_ensure_root_cause_diagnosis_schedule(fake_client, {"worker": {"queue": "chief-plt"}})) is None


def test_workflow_continue_as_new_and_update_validator_rejects_empty_fields(tmp_path, pg_diag_store):
    from temporalio.client import WorkflowUpdateFailedError
    from temporalio.service import RPCError
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import debt_escalation as DE
    from orchestrator import root_cause_diagnosis as RCD

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    RCD.set_diagnosis_runtime_hooks(
        store=pg_diag_store,
        debt_store=debt_store,
        event_collector=lambda _fam, since_ts=None: [],
    )
    wf_id = "/plt/orchestrator-diagnosis/uc-plt-730/mvp-1/root-cause-diagnosis/v01/can"
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                async with Worker(
                    env.client,
                    task_queue="diag-test-can",
                    workflows=RCD.WORKFLOWS,
                    activities=RCD.ACTIVITIES,
                    activity_executor=ex,
                ):
                    h = await env.client.start_workflow(
                        RCD.RootCauseDiagnosisWorkflow.run,
                        {
                            "families": ["PLT"],
                            "window_id": "2026-12-30T08:00:00Z",
                            "continuous": True,
                            "continue_as_new_threshold": 2,
                            "upsert_sa": False,
                        },
                        id=wf_id,
                        task_queue="diag-test-can",
                    )
                    first_run_id = h.result_run_id
                    with pytest.raises(WorkflowUpdateFailedError):
                        await h.execute_update(
                            RCD.RootCauseDiagnosisWorkflow.mark_cause_resolved,
                            {"family": "PLT", "root_cause_key": "", "verified_by": "", "verification_ref": ""},
                        )
                    # Second scan hits continue_as_new_threshold=2 and continues as new seamlessly
                    await h.signal(RCD.RootCauseDiagnosisWorkflow.trigger_scan, {"window_id": "2026-12-30T08:15:00Z"})
                    latest_h = env.client.get_workflow_handle(wf_id)
                    new_run_id = first_run_id
                    for _ in range(100):
                        try:
                            desc = await latest_h.describe()
                            if desc.run_id and desc.run_id != first_run_id:
                                new_run_id = desc.run_id
                                s = await latest_h.query(RCD.RootCauseDiagnosisWorkflow.diagnosis_summary)
                                if s.get("scan_count", 0) >= 3:
                                    break
                        except RPCError:
                            pass
                        await asyncio.sleep(0.05)
                    await latest_h.signal(RCD.RootCauseDiagnosisWorkflow.stop, {})
                    out = await latest_h.result()
                    return first_run_id, new_run_id, out

        first_run_id, new_run_id, out = asyncio.run(_run())
    finally:
        RCD.clear_diagnosis_runtime_hooks()

    assert new_run_id != first_run_id, "continue_as_new must start a fresh Temporal run_id"
    assert out["scan_count"] >= 3

