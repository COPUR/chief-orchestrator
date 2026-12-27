"""Locked journey tests for PLT-251 (UC-PLT-134 / PLT-FS-85 / PLT-F184).

Committed first (RED on PLT-250 base 4258654), chmod 444, never edited, skipped, or weakened.
"""

from __future__ import annotations

import hashlib
import importlib
from typing import Any

import pytest

from orchestrator.intake import config_store as cs


def _load_ho() -> Any:
    try:
        return importlib.import_module("orchestrator.intake.github_handoff")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.intake.github_handoff module: {exc}")


VALID_MAPPING_BODY = """## Use-case mapping
- UseCaseId: UC-SMD-01
- FeatureSetId: SMD-FS-01
- FeatureId: SMD-F01
- Gherkin: specs/features/i18n/locale-switching.feature
- WorkflowIdPattern: smd-card-{card_key}
"""


def test_claimed_github_item_handoff_drafts_approves_and_enqueues_idempotently() -> None:
    ho = _load_ho()
    enqueued: list[dict[str, Any]] = []
    cfg = {
        "slug": "smartdock",
        "repo": "COPUR/SmartDock",
        "chief": "PLT",
        "queue": "chief-plt",
        "drafter_role_profile": "drafter_standard",
        "gate_a_role_profile": "reviewer_gate_a",
    }
    item = {"card_key": "SMD-24", "title": "SMD-24: Locale", "body": VALID_MAPPING_BODY}

    def _drafter(role_profile: str, data_item: dict[str, Any], repo: str) -> str:
        assert role_profile == "drafter_standard"
        return f"ORDERS v2\nCard: {data_item['card_key']}\nRepository: {repo}\nUseCaseId: UC-SMD-01\n"

    def _gate_a(role_profile: str, card_key: str, order_sha: str) -> dict[str, Any]:
        return {"approved": True, "role": role_profile, "actor": "gate-a-worker", "card_key": card_key, "order_sha256": order_sha}

    pipeline = ho.GitHubHandoffPipeline(
        drafter=_drafter,
        gate_a_approver=_gate_a,
        enqueue_fn=lambda q, ns, payload: enqueued.append({"queue": q, "namespace": ns, "payload": payload}),
    )

    r1 = pipeline.process_claimed_item(item, cfg)
    assert r1["status"] == "enqueued"
    assert len(enqueued) == 1
    assert enqueued[0]["queue"] == "chief-plt"
    assert enqueued[0]["namespace"] == "agentops"
    assert enqueued[0]["payload"]["card_key"] == "SMD-24"

    # Idempotent replay on same (card_key, order_sha256)
    r2 = pipeline.process_claimed_item(item, cfg)
    assert r2["status"] == "already_enqueued"
    assert len(enqueued) == 1


def test_self_approval_and_order_sha_mismatch_refused() -> None:
    ho = _load_ho()
    enqueued: list[dict[str, Any]] = []
    cfg = {
        "slug": "smartdock",
        "repo": "COPUR/SmartDock",
        "chief": "PLT",
        "queue": "chief-plt",
        "drafter_role_profile": "drafter_standard",
        "gate_a_role_profile": "drafter_standard",
    }
    item = {"card_key": "SMD-24", "title": "SMD-24", "body": VALID_MAPPING_BODY}
    pipe_sod = ho.GitHubHandoffPipeline(
        drafter=lambda _r, d, repo: f"ORDERS v2\nCard: {d['card_key']}\nRepository: {repo}\n",
        gate_a_approver=lambda r, k, s: {"approved": True, "role": r, "actor": "drafter", "card_key": k, "order_sha256": s},
        enqueue_fn=lambda q, ns, p: enqueued.append(p),
    )
    res_sod = pipe_sod.process_claimed_item(item, cfg)
    assert res_sod["status"] == "self_approval_refused"
    assert enqueued == []

    # SHA mismatch after approval
    cfg_ok = {**cfg, "gate_a_role_profile": "reviewer_gate_a"}
    pipe_sha = ho.GitHubHandoffPipeline(
        drafter=lambda _r, d, repo: f"ORDERS v2\nCard: {d['card_key']}\nRepository: {repo}\n",
        gate_a_approver=lambda r, k, _s: {"approved": True, "role": r, "actor": "gate-a-worker", "card_key": k, "order_sha256": "0" * 64},
        enqueue_fn=lambda q, ns, p: enqueued.append(p),
    )
    res_sha = pipe_sha.process_claimed_item(item, cfg_ok)
    assert res_sha["status"] == "approval_sha_mismatch"
    assert enqueued == []


def test_missing_use_case_mapping_blocked_before_drafting() -> None:
    ho = _load_ho()
    drafter_called = False
    enqueued: list[Any] = []

    def _drafter(*_a: Any) -> str:
        nonlocal drafter_called
        drafter_called = True
        return ""

    pipe = ho.GitHubHandoffPipeline(
        drafter=_drafter,
        gate_a_approver=lambda *_a: {},
        enqueue_fn=lambda *_a: enqueued.append(1),
    )
    bad_body = "## Use-case mapping\n- UseCaseId: UC-SMD-01\n- FeatureId: SMD-F01\n- WorkflowIdPattern: smd-card-{card_key}\n"
    res = pipe.process_claimed_item(
        {"card_key": "SMD-26", "title": "SMD-26", "body": bad_body},
        {"slug": "smartdock", "repo": "COPUR/SmartDock", "chief": "PLT", "queue": "chief-plt"},
    )
    assert res["status"] == "blocked_mapping_gap"
    assert "FeatureSetId" in res["missing_fields"]
    assert "Gherkin" in res["missing_fields"]
    assert drafter_called is False
    assert enqueued == []


def test_pre_smd23_ratchet_blocks_module_regression_and_passes_when_meeting_baseline() -> None:
    ho = _load_ho()
    ratchet = {
        "active": True,
        "baseline_card": "SMD-12",
        "baseline_bundle_pct": 74.0,
        "baseline_modules": {"dock.core": 70.0},
        "terminal_card": "SMD-23",
    }
    res_fail = ho.evaluate_coverage_with_ratchet(
        card_key="SMD-18",
        bundle_pct=75.2,
        module_pcts={"dock.core": 69.5, "dock.new_mod": 88.0},
        ratchet=ratchet,
        added_exclusions=0,
    )
    assert res_fail["ok"] is False
    assert "coverage_ratchet_regression" in res_fail["blocking"]
    assert any("dock.core" in d for d in res_fail["details"])

    res_pass = ho.evaluate_coverage_with_ratchet(
        card_key="SMD-18",
        bundle_pct=75.2,
        module_pcts={"dock.core": 70.5, "dock.new_mod": 88.0},
        ratchet=ratchet,
        added_exclusions=0,
    )
    assert res_pass["ok"] is True


def test_smd23_requires_85_and_auto_disables_ratchet_in_config_store() -> None:
    ho = _load_ho()
    store = cs.InMemoryIntakeConfigStore()
    store.upsert(
        "smartdock",
        {"repo": "COPUR/SmartDock", "source": "github", "chief": "PLT", "coverage_floor": 85.0},
        actor="owner",
    )
    ratchet = {
        "active": True,
        "baseline_card": "SMD-12",
        "baseline_bundle_pct": 74.0,
        "baseline_modules": {"dock.core": 70.0},
        "terminal_card": "SMD-23",
    }

    # SMD-23 itself requires >= 85% bundle & per module
    res_low = ho.evaluate_coverage_with_ratchet(
        card_key="SMD-23",
        bundle_pct=86.0,
        module_pcts={"dock.core": 84.5},
        ratchet=ratchet,
    )
    assert res_low["ok"] is False
    assert "coverage_ge_85_bundle_and_modules" in res_low["blocking"]

    # SMD-23 passes with >= 85% -> retiring ratchet updates config_store with audit entry
    res_ok = ho.evaluate_coverage_with_ratchet(
        card_key="SMD-23",
        bundle_pct=86.4,
        module_pcts={"dock.core": 85.5},
        ratchet=ratchet,
    )
    assert res_ok["ok"] is True

    retired = ho.retire_ratchet_on_terminal_merge(store, slug="smartdock", card_key="SMD-23", ratchet=ratchet, actor="gate-b")
    assert retired["active"] is False
    assert len(store.audit_for("smartdock")) >= 2
    assert store.verify_audit_chain() is True

    # Next PR with 84.9% on any module is blocked permanently
    res_next = ho.evaluate_coverage_with_ratchet(
        card_key="SMD-24",
        bundle_pct=86.0,
        module_pcts={"dock.core": 84.9},
        ratchet=retired,
    )
    assert res_next["ok"] is False
    assert "coverage_ge_85_bundle_and_modules" in res_next["blocking"]


def test_wired_bridge_mergegates_and_gate_b_ratchet_entry_points() -> None:
    import secrets
    from orchestrator import gate_b, mergegates
    from orchestrator.intake import bridge, config_store as cs

    schema = f"chief_intake_cfg_t{secrets.token_hex(4)}"
    pg = cs.PgIntakeConfigStore(container="ah-acc-db", db="temporal", user="temporal", schema=schema)
    try:
        pg.ensure_schema()
        pg.upsert(
            "smartdock",
            {
                "repo": "COPUR/SmartDock",
                "source": "github",
                "chief": "PLT",
                "queue": "plt-queue",
                "app_credential_ref": "github-app-default",
                "ready_label": "ready-for-agent",
                "status_labels": {"claimed": "agent:claimed", "in_progress": "agent:in-progress", "blocked": "agent:blocked"},
            },
            actor="owner",
        )
        enqueued: list[dict[str, Any]] = []
        res = bridge.handoff_github_issue(
            cfg=pg.get("smartdock"),
            item={"id": "SMD-24", "body": VALID_MAPPING_BODY},
            drafter=lambda _i, _p: ("ORDERS v2\nCard: SMD-24\nRepository: COPUR/SmartDock", "drafter-actor"),
            gate_a_checker=lambda _c, sha, _r: {"approved": True, "order_sha256": sha, "actor": "gate-a-actor", "role": "role:reviewer-gate-a"},
            enqueuer=lambda **kw: enqueued.append(kw),
        )
        assert res["status"] == "enqueued"
        assert len(enqueued) == 1 and enqueued[0]["queue"] == "plt-queue"

        ratchet = {
            "active": True,
            "baseline_card": "SMD-12",
            "baseline_bundle_pct": 74.0,
            "baseline_modules": {"dock.core": 70.0},
            "terminal_card": "SMD-23",
        }
        v_fail = mergegates.evaluate_repo_coverage_gate(
            card_key="SMD-18",
            bundle_pct=75.2,
            module_pcts={"dock.core": 69.5, "dock.new": 88.0},
            added_exclusions=0,
            ratchet=ratchet,
        )
        assert v_fail["ok"] is False and v_fail["code"] == "coverage_ratchet_regression"

        v_smd23 = gate_b.evaluate_repo_ratchet_gate(
            store=pg,
            slug="smartdock",
            card_key="SMD-23",
            bundle_pct=86.4,
            module_pcts={"dock.core": 85.5},
            added_exclusions=0,
            ratchet=ratchet,
            merged=True,
        )
        assert v_smd23["ok"] is True and v_smd23["ratchet_disabled"] is True
        assert pg.verify_audit_chain() is True
    finally:
        pg.drop_test_schema()
