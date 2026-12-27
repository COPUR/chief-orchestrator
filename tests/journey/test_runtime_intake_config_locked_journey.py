"""Locked journey tests for PLT-249 (UC-PLT-132 / PLT-FS-83 / PLT-F182).

Revised for Issues-only intake (v2 spec): real PostgreSQL store in chief_intake_cfg,
Issues-only config keys (no board fields), and real HTTP routes wired in web.py/auth.py/decisions.py.
"""

from __future__ import annotations

import importlib
import json
import secrets
import threading
from typing import Any
import urllib.error
import urllib.request

import pytest


def _load_cs() -> Any:
    try:
        return importlib.import_module("orchestrator.intake.config_store")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.intake.config_store module: {exc}")


def _issues_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "repo": "COPUR/SmartDock",
        "source": "github",
        "app_credential_ref": "github-app-default",
        "ready_label": "ready-for-agent",
        "status_labels": {
            "claimed": "agent:claimed",
            "in_progress": "agent:in-progress",
            "blocked": "agent:blocked",
        },
        "allowlist": ["owner"],
        "chief": "PLT",
        "queue": "chief-plt",
        "drafter_role_profile": "role:drafter-standard",
        "gates": {
            "coverage_floor": 85.0,
            "golden_principles_required": True,
            "tests_required": True,
            "review_gate_required": True,
        },
    }
    base.update(overrides)
    return base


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
        payload=_issues_payload(),
    )
    assert status == 200, body
    assert body["version"] == 1
    assert body["enabled"] is False
    assert body["ready_label"] == "ready-for-agent"
    assert body["status_labels"]["claimed"] == "agent:claimed"
    assert body["app_credential_ref"] == "github-app-default"
    assert "board_number" not in body
    assert "project_credential_ref" not in body
    assert "ready_status" not in body
    assert store.verify_audit_chain() is True

    # Board fields are rejected (422)
    for bad_key, bad_val in (("board_number", 38), ("project_credential_ref", "cred-proj"), ("ready_status", "Ready")):
        st_bad, err_bad = api.handle(
            "PUT",
            "/api/intake/config/repos/smartdock",
            actor="owner-account",
            role="owner",
            csrf_valid=True,
            payload=_issues_payload(**{bad_key: bad_val}),
        )
        assert st_bad == 422, (bad_key, err_bad)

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

    base_payload = _issues_payload()
    assert api.handle("PUT", "/api/intake/config/repos/smartdock", actor="owner", role="owner", csrf_valid=True, payload=base_payload)[0] == 200
    assert api.handle("PUT", "/api/intake/config/repos/smartdock", actor="owner", role="owner", csrf_valid=True, payload={**base_payload, "expected_version": 1, "ready_label": "ready-v2"})[0] == 200

    status, err = api.handle("PUT", "/api/intake/config/repos/smartdock", actor="owner", role="owner", csrf_valid=True, payload={**base_payload, "expected_version": 1, "ready_label": "ready-v3"})
    assert status == 409
    assert err["code"] == "version_conflict"
    assert store.get("smartdock")["version"] == 2
    assert len(store.audit_for("smartdock")) == 2


def test_corrupted_or_unreachable_store_fails_closed() -> None:
    cs = _load_cs()
    store = cs.InMemoryIntakeConfigStore()
    store.upsert("smartdock", _issues_payload(), actor="owner")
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
        payload=_issues_payload(),
    )

    assert api.handle("GET", "/api/intake/config/repos/smartdock", actor="audit-reader", role="viewer")[0] == 200
    assert api.handle("GET", "/api/intake/config/repos/smartdock/audit", actor="audit-reader", role="viewer")[0] == 200
    st_c, creds = api.handle("GET", "/api/intake/credentials", actor="audit-reader", role="viewer")
    assert st_c == 200 and "github-app-default" in creds["credentials"]

    assert api.handle("PUT", "/api/intake/config/repos/smartdock", actor="audit-reader", role="viewer", csrf_valid=True, payload=_issues_payload())[0] == 403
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
        payload=_issues_payload(app_credential_ref=fake_tok),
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
        payload=_issues_payload(drafter_role_profile="gemini-2.5-pro"),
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
        payload=_issues_payload(coverage_floor=80.0),
    )
    assert st1 == 422 and b1["code"] == "immutable_gate_violation"

    st2, b2 = api.handle(
        "PUT",
        "/api/intake/config/repos/smartdock",
        actor="owner-account",
        role="owner",
        csrf_valid=True,
        payload=_issues_payload(golden_principles_required=False),
    )
    assert st2 == 422 and b2["code"] == "immutable_gate_violation"


def test_pg_intake_config_store_real_postgres_trigger_and_chain() -> None:
    cs = _load_cs()
    schema = f"chief_intake_cfg_t{secrets.token_hex(4)}"
    pg = cs.PgIntakeConfigStore(container="ah-acc-db", db="temporal", user="temporal", schema=schema)
    try:
        pg.ensure_schema()
        # One-time YAML seed on empty DB
        seed_res = cs.seed_from_yaml_once(pg, [{"slug": "legacy-kaneo", "repo": "COPUR/legacy", "source": "kaneo", "chief": "PLT"}])
        assert seed_res["seeded"] == 1
        assert cs.seed_from_yaml_once(pg, [{"slug": "legacy-2", "repo": "COPUR/legacy2", "source": "kaneo", "chief": "PLT"}])["seeded"] == 0

        # Upsert SmartDock Issues-only config
        rec1 = pg.upsert("smartdock", _issues_payload(), actor="owner-account")
        assert rec1["version"] == 1 and rec1["enabled"] is False
        rec2 = pg.set_state("smartdock", enabled=True, reason="owner go-live", actor="owner-account", expected_version=1)
        assert rec2["version"] == 2 and rec2["enabled"] is True

        # Optimistic concurrency conflict on stale version
        with pytest.raises(cs.VersionConflictError):
            pg.upsert("smartdock", _issues_payload(ready_label="stale"), actor="owner-account", expected_version=1)

        # Audit chain valid on real PostgreSQL
        assert pg.verify_audit_chain() is True
        assert len(pg.audit_for("smartdock")) == 2
        assert len(cs.load_runtime_intake_configs(pg)) == 2

        # Trigger blocks UPDATE and DELETE on repo_intake_audit
        with pytest.raises(cs.IntakeConfigStoreError, match="append-only"):
            pg._psql([], f"update {schema}.repo_intake_audit set reason = 'tampered' where seq = 1;")
        with pytest.raises(cs.IntakeConfigStoreError, match="append-only"):
            pg._psql([], f"delete from {schema}.repo_intake_audit where seq = 1;")
    finally:
        pg.drop_test_schema()


def test_web_http_routes_rbac_csrf_and_config_crud(tmp_path: Any) -> None:
    cs = _load_cs()
    from orchestrator import auth as A, config as C, events as E, web as W

    cfg = C.cfg()
    cfg["web"]["host"] = "127.0.0.1"
    users = A.Users({
        "owner-account": {"role": "owner", "hash": A.hash_password("owner-pass", iterations=1000)},
        "audit-reader": {"role": "viewer", "hash": A.hash_password("viewer-pass", iterations=1000)},
    })
    store = cs.InMemoryIntakeConfigStore()
    srv = W.make_server(
        cfg,
        users=users,
        store=E.FileStore(tmp_path),
        lanes=lambda _c: {},
        port=0,
        intake_config_store=store,
    )
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    def _req(method: str, path: str, body: dict[str, Any] | None = None, cookie: str = "", csrf: str = "") -> tuple[int, dict[str, Any], str]:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if cookie:
            headers["Cookie"] = cookie
        if csrf:
            headers["X-CSRF-Token"] = csrf
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode()), resp.headers.get("Set-Cookie", "")
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode()), ""

    try:
        # Login owner & viewer
        st_lo, lo, ck_o = _req("POST", "/api/login", {"user": "owner-account", "password": "owner-pass"})
        assert st_lo == 200 and lo["role"] == "owner"
        owner_sid = ck_o.split(";")[0]
        owner_csrf = lo["csrf"]

        st_lv, lv, ck_v = _req("POST", "/api/login", {"user": "audit-reader", "password": "viewer-pass"})
        assert st_lv == 200 and lv["role"] == "viewer"
        viewer_sid = ck_v.split(";")[0]
        viewer_csrf = lv["csrf"]

        # Owner PUT creates config over real HTTP
        st_put, b_put, _ = _req("PUT", "/api/intake/config/repos/smartdock", _issues_payload(), cookie=owner_sid, csrf=owner_csrf)
        assert st_put == 200 and b_put["version"] == 1 and b_put["enabled"] is False

        # Owner POST state enables over real HTTP
        st_en, b_en, _ = _req("POST", "/api/intake/config/repos/smartdock/state", {"enabled": True, "reason": "go live", "expected_version": 1}, cookie=owner_sid, csrf=owner_csrf)
        assert st_en == 200 and b_en["enabled"] is True and b_en["version"] == 2

        # Viewer GET succeeds on repos, repo, audit, credentials
        assert _req("GET", "/api/intake/config/repos", cookie=viewer_sid)[0] == 200
        assert _req("GET", "/api/intake/config/repos/smartdock", cookie=viewer_sid)[0] == 200
        assert _req("GET", "/api/intake/config/repos/smartdock/audit", cookie=viewer_sid)[0] == 200
        st_cr, b_cr, _ = _req("GET", "/api/intake/credentials", cookie=viewer_sid)
        assert st_cr == 200 and "github-app-default" in b_cr["credentials"]

        # Viewer PUT / POST denied (403)
        assert _req("PUT", "/api/intake/config/repos/smartdock", _issues_payload(), cookie=viewer_sid, csrf=viewer_csrf)[0] == 403
        assert _req("POST", "/api/intake/config/repos/smartdock/state", {"enabled": False, "reason": "no", "expected_version": 2}, cookie=viewer_sid, csrf=viewer_csrf)[0] == 403

        # Missing CSRF rejected (403)
        assert _req("PUT", "/api/intake/config/repos/smartdock", _issues_payload(), cookie=owner_sid)[0] == 403
    finally:
        srv.shutdown()
        srv.server_close()
