"""Locked journey tests for PLT-249 (UC-PLT-132 / PLT-FS-83 / PLT-F182).

Committed first (RED on unmodified main ec3881a), chmod 444, never edited, skipped, or weakened.
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest


def _load_cs() -> Any:
    try:
        return importlib.import_module("orchestrator.intake.config_store")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.intake.config_store module: {exc}")


def test_owner_create_update_audit_chain_and_runtime_read() -> None:
    cs = _load_cs()
    assert "chief_intake_cfg" in cs.SCHEMA_SQL
    assert "repo_intake_configs" in cs.SCHEMA_SQL
    assert "repo_intake_audit" in cs.SCHEMA_SQL
    assert "BEFORE UPDATE OR DELETE" in cs.SCHEMA_SQL

    store = cs.InMemoryIntakeConfigStore()
    api = cs.IntakeConfigAPI(store)

    status, body = api.handle(
        "PUT",
        "/api/intake/config/repos/smartdock",
        actor="owner-account",
        role="owner",
        csrf_valid=True,
        payload={
            "repo": "COPUR/SmartDock",
            "source": "github",
            "board_number": 38,
            "issues_enabled": False,
            "chief": "PLT",
            "app_credential_ref": "cred-github-app-pilot",
            "project_credential_ref": "cred-github-project-ro",
            "drafter_role_profile": "role:drafter-standard",
            "coverage_floor": 85.0,
            "golden_principles_required": True,
            "tests_required": True,
            "review_gate_required": True,
        },
    )
    assert status == 200, body
    assert body["version"] == 1
    assert body["enabled"] is False
    assert store.verify_audit_chain() is True

    # Audit log records actor, before=None, after version 1, valid sha256 chain hash
    st_a, audit = api.handle("GET", "/api/intake/config/repos/smartdock/audit", actor="owner-account", role="owner")
    assert st_a == 200
    assert len(audit["items"]) == 1
    assert audit["items"][0]["actor"] == "owner-account"
    assert audit["items"][0]["before_state"] is None
    assert audit["items"][0]["after_state"]["version"] == 1
    assert len(audit["items"][0]["chain_hash"]) == 64

    # Next intake pass reads live from store without restart
    loaded = cs.load_runtime_intake_configs(store)
    assert len(loaded) == 1
    assert loaded[0]["version"] == 1

    # One-time YAML seed does not overwrite non-empty store
    seeded = cs.seed_from_yaml_once(store, [{"slug": "legacy", "repo": "COPUR/legacy", "source": "kaneo", "chief": "PLT"}])
    assert seeded["seeded"] == 0


def test_stale_version_conflict_rejected_with_409() -> None:
    cs = _load_cs()
    store = cs.InMemoryIntakeConfigStore()
    api = cs.IntakeConfigAPI(store)

    base_payload = {
        "repo": "COPUR/SmartDock",
        "source": "github",
        "board_number": 38,
        "chief": "PLT",
        "drafter_role_profile": "role:drafter-standard",
        "coverage_floor": 85.0,
    }
    assert api.handle("PUT", "/api/intake/config/repos/smartdock", actor="owner", role="owner", csrf_valid=True, payload=base_payload)[0] == 200
    assert api.handle("PUT", "/api/intake/config/repos/smartdock", actor="owner", role="owner", csrf_valid=True, payload={**base_payload, "expected_version": 1, "board_number": 39})[0] == 200

    status, err = api.handle("PUT", "/api/intake/config/repos/smartdock", actor="owner", role="owner", csrf_valid=True, payload={**base_payload, "expected_version": 1, "board_number": 40})
    assert status == 409
    assert err["code"] == "version_conflict"
    assert store.get("smartdock")["version"] == 2
    assert len(store.audit_for("smartdock")) == 2


def test_corrupted_or_unreachable_store_fails_closed() -> None:
    cs = _load_cs()
    store = cs.InMemoryIntakeConfigStore()
    store.upsert("smartdock", {"repo": "COPUR/SmartDock", "source": "github", "chief": "PLT"}, actor="owner")
    # Tamper with audit chain
    store._audit[0]["chain_hash"] = "0" * 64
    diagnostics: list[str] = []
    loaded = cs.load_runtime_intake_configs(store, diagnostic_sink=diagnostics.append)
    assert loaded == []
    assert len(diagnostics) == 1

    class _BrokenStore:
        def verify_audit_chain(self) -> bool:
            raise RuntimeError("db unreachable")

        def list_all(self) -> list[dict[str, Any]]:
            raise RuntimeError("db unreachable")

    diagnostics2: list[str] = []
    assert cs.load_runtime_intake_configs(_BrokenStore(), diagnostic_sink=diagnostics2.append) == []
    assert len(diagnostics2) == 1


def test_viewer_read_only_and_owner_state_mutation_rbac_csrf() -> None:
    cs = _load_cs()
    store = cs.InMemoryIntakeConfigStore()
    api = cs.IntakeConfigAPI(store)

    api.handle(
        "PUT",
        "/api/intake/config/repos/smartdock",
        actor="owner-account",
        role="owner",
        csrf_valid=True,
        payload={"repo": "COPUR/SmartDock", "source": "github", "chief": "PLT", "app_credential_ref": "cred-app"},
    )

    assert api.handle("GET", "/api/intake/config/repos/smartdock", actor="audit-reader", role="viewer")[0] == 200
    assert api.handle("GET", "/api/intake/config/repos/smartdock/audit", actor="audit-reader", role="viewer")[0] == 200
    assert api.handle("GET", "/api/intake/credentials", actor="audit-reader", role="viewer")[0] == 200

    assert api.handle("PUT", "/api/intake/config/repos/smartdock", actor="audit-reader", role="viewer", csrf_valid=True, payload={"repo": "COPUR/SmartDock", "source": "github", "chief": "PLT"})[0] == 403
    assert api.handle("POST", "/api/intake/config/repos/smartdock/state", actor="audit-reader", role="viewer", csrf_valid=True, payload={"enabled": True, "reason": "go live", "expected_version": 1})[0] == 403

    # Missing CSRF rejected for owner
    assert api.handle("POST", "/api/intake/config/repos/smartdock/state", actor="owner-account", role="owner", csrf_valid=False, payload={"enabled": True, "reason": "go live", "expected_version": 1})[0] == 403
    # Valid CSRF + owner succeeds
    st, body = api.handle("POST", "/api/intake/config/repos/smartdock/state", actor="owner-account", role="owner", csrf_valid=True, payload={"enabled": True, "reason": "owner approved", "expected_version": 1})
    assert st == 200 and body["enabled"] is True and body["version"] == 2


def test_raw_secret_and_literal_model_name_refused_with_422() -> None:
    cs = _load_cs()
    store = cs.InMemoryIntakeConfigStore()
    api = cs.IntakeConfigAPI(store)

    fake_tok = "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8"
    st1, b1 = api.handle(
        "PUT",
        "/api/intake/config/repos/smartdock",
        actor="owner-account",
        role="owner",
        csrf_valid=True,
        payload={"repo": "COPUR/SmartDock", "source": "github", "chief": "PLT", "project_credential_ref": fake_tok},
    )
    assert st1 == 422
    assert fake_tok not in str(b1)
    assert store.get("smartdock") is None

    st2, b2 = api.handle(
        "PUT",
        "/api/intake/config/repos/smartdock",
        actor="owner-account",
        role="owner",
        csrf_valid=True,
        payload={"repo": "COPUR/SmartDock", "source": "github", "chief": "PLT", "drafter_role_profile": "gemini-2.5-pro"},
    )
    assert st2 == 422
    assert b2["code"] == "invalid_role_profile"


def test_lowering_coverage_floor_or_disabling_gates_rejected_with_422() -> None:
    cs = _load_cs()
    store = cs.InMemoryIntakeConfigStore()
    api = cs.IntakeConfigAPI(store)

    st1, b1 = api.handle(
        "PUT",
        "/api/intake/config/repos/smartdock",
        actor="owner-account",
        role="owner",
        csrf_valid=True,
        payload={"repo": "COPUR/SmartDock", "source": "github", "chief": "PLT", "coverage_floor": 80.0},
    )
    assert st1 == 422 and b1["code"] == "immutable_gate_violation"

    st2, b2 = api.handle(
        "PUT",
        "/api/intake/config/repos/smartdock",
        actor="owner-account",
        role="owner",
        csrf_valid=True,
        payload={"repo": "COPUR/SmartDock", "source": "github", "chief": "PLT", "golden_principles_required": False},
    )
    assert st2 == 422 and b2["code"] == "immutable_gate_violation"
