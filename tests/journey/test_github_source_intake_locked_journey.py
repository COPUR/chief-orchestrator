"""Locked journey tests for PLT-250 (UC-PLT-133 / PLT-FS-84 / PLT-F183).

Revised for Issues-only intake (v2 spec): @register_source("github") on SourcePort,
real GitHub HTTP client via app_credential_ref (no board/project_credential_ref),
real PostgreSQL claim_ledger & refusal ledger in chief_intake_cfg, and /dry-run route.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import json
import secrets
import threading
from typing import Any
import urllib.request

import pytest


def _load_gh() -> Any:
    try:
        return importlib.import_module("orchestrator.intake.adapters.github")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.intake.adapters.github module: {exc}")


def _repo_cfg(**overrides: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "slug": "smartdock",
        "repo": "COPUR/SmartDock",
        "source": "github",
        "enabled": True,
        "app_credential_ref": "github-app-default",
        "ready_label": "ready-for-agent",
        "status_labels": {
            "claimed": "agent:claimed",
            "in_progress": "agent:in-progress",
            "blocked": "agent:blocked",
        },
        "allowlist": ["owner"],
        "chief": "PLT",
    }
    cfg.update(overrides)
    return cfg


def _start_mock_github(routes: dict[str, Any]) -> tuple[ThreadingHTTPServer, str, list[str]]:
    seen_paths: list[str] = []

    class _H(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def do_GET(self) -> None:
            seen_paths.append(self.path)
            payload = routes.get(self.path, [])
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", seen_paths


def test_open_issues_claimed_once_via_app_credential_with_smd_and_gh_keys_ignoring_prs() -> None:
    gh = _load_gh()
    from orchestrator.intake import ports

    assert ports.REGISTRY.get("source", "github") is gh.GitHubSource
    assert issubclass(gh.GitHubSource, ports.SourcePort)

    routes = {
        "/repos/COPUR/SmartDock/issues?state=open&labels=ready-for-agent&per_page=100": [
            {
                "number": 24,
                "title": "SMD-24: Dock telemetry",
                "body": "## Use-case mapping\n- UseCaseId: UC-SMD-02\nBlocked by: none",
                "user": {"login": "owner", "type": "User"},
                "updated_at": "2026-12-27T01:00:00Z",
                "labels": [{"name": "ready-for-agent"}],
            },
            {
                "number": 45,
                "title": "Add port health probe",
                "body": "## Use-case mapping\n- UseCaseId: UC-SMD-04\nBlocked by: none",
                "user": {"login": "owner", "type": "User"},
                "updated_at": "2026-12-27T01:00:00Z",
                "labels": [{"name": "ready-for-agent"}],
            },
            {
                "number": 90,
                "title": "PR that must be ignored",
                "body": "PR body",
                "pull_request": {"url": "https://api.github.com/repos/COPUR/SmartDock/pulls/90"},
                "user": {"login": "owner", "type": "User"},
                "updated_at": "2026-12-27T01:00:00Z",
                "labels": [{"name": "ready-for-agent"}],
            },
        ],
        "/repos/COPUR/SmartDock/issues/24/events?per_page=100": [
            {"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "owner", "type": "User"}, "created_at": "2026-12-27T01:00:00Z"}
        ],
        "/repos/COPUR/SmartDock/issues/45/events?per_page=100": [
            {"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "owner", "type": "User"}, "created_at": "2026-12-27T01:00:00Z"}
        ],
    }
    srv, base_url, seen_paths = _start_mock_github(routes)
    schema = f"chief_intake_cfg_t{secrets.token_hex(4)}"
    ledger = gh.PgClaimLedger(container="ah-acc-db", db="temporal", user="temporal", schema=schema)
    try:
        ledger.ensure_schema()
        client = gh.GitHubHTTPClient(base_url=base_url, secret_reader=lambda ref: f"tok-{ref}")
        src = gh.GitHubSource(client=client, ledger=ledger)
        res = src.poll_repo(_repo_cfg())
        keys = [c["card_key"] for c in res["claimed"]]
        assert keys == ["SMD-24", "GH-45"]
        assert all(c["namespace"] == "agentops" for c in res["claimed"])
        assert all(c["workflow_id"].startswith("gh-intake-smartdock-") for c in res["claimed"])
        assert all("/comments" not in p for p in seen_paths)
        assert all("/issues/90/" not in p for p in seen_paths)
    finally:
        srv.shutdown()
        srv.server_close()
        ledger.drop_test_schema()


def test_missing_label_config_or_unlabelled_issues_fails_closed() -> None:
    gh = _load_gh()
    schema = f"chief_intake_cfg_t{secrets.token_hex(4)}"
    ledger = gh.PgClaimLedger(container="ah-acc-db", db="temporal", user="temporal", schema=schema)
    try:
        ledger.ensure_schema()
        src = gh.GitHubSource(ledger=ledger)
        res_no_label = src.poll_repo(_repo_cfg(ready_label=""))
        assert res_no_label["claimed"] == []
        res_no_status = src.poll_repo(_repo_cfg(status_labels={}))
        assert res_no_status["claimed"] == []
    finally:
        ledger.drop_test_schema()


def test_untrusted_label_actor_bot_or_app_and_post_label_edit_refused_in_pg() -> None:
    gh = _load_gh()
    routes = {
        "/repos/COPUR/SmartDock/issues?state=open&labels=ready-for-agent&per_page=100": [
            {
                "number": 41,
                "title": "SMD-41: Bot labeled",
                "body": "Body",
                "user": {"login": "owner", "type": "User"},
                "updated_at": "2026-12-27T01:00:00Z",
                "labels": [{"name": "ready-for-agent"}],
            },
            {
                "number": 43,
                "title": "SMD-43: External labeled",
                "body": "Body",
                "user": {"login": "external-user", "type": "User"},
                "updated_at": "2026-12-27T01:00:00Z",
                "labels": [{"name": "ready-for-agent"}],
            },
            {
                "number": 42,
                "title": "SMD-42: Edited after label",
                "body": "Injected text",
                "user": {"login": "external-user", "type": "User"},
                "updated_at": "2026-12-27T01:05:00Z",
                "labels": [{"name": "ready-for-agent"}],
            },
        ],
        "/repos/COPUR/SmartDock/issues/41/events?per_page=100": [
            {"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "chief-orchestrator[bot]", "type": "Bot"}, "created_at": "2026-12-27T01:00:00Z"}
        ],
        "/repos/COPUR/SmartDock/issues/43/events?per_page=100": [
            {"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "external-user", "type": "User"}, "created_at": "2026-12-27T01:00:00Z"}
        ],
        "/repos/COPUR/SmartDock/issues/42/events?per_page=100": [
            {"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "owner", "type": "User"}, "created_at": "2026-12-27T01:00:00Z"}
        ],
    }
    srv, base_url, seen_paths = _start_mock_github(routes)
    schema = f"chief_intake_cfg_t{secrets.token_hex(4)}"
    ledger = gh.PgClaimLedger(container="ah-acc-db", db="temporal", user="temporal", schema=schema)
    try:
        ledger.ensure_schema()
        client = gh.GitHubHTTPClient(base_url=base_url, secret_reader=lambda ref: f"tok-{ref}")
        src = gh.GitHubSource(client=client, ledger=ledger)
        res = src.poll_repo(_repo_cfg())
        assert res["claimed"] == []
        by_num = {r["issue_number"]: r["reason"] for r in res["refused"]}
        assert by_num[41] == "refused_untrusted_label_actor"
        assert by_num[43] == "refused_untrusted_label_actor"
        assert by_num[42] == "refused_edited_after_ready_label"
        assert len(ledger.list_refusals("smartdock")) == 3
        assert all("/comments" not in p for p in seen_paths)
    finally:
        srv.shutdown()
        srv.server_close()
        ledger.drop_test_schema()


def test_duplicate_poll_already_claimed_and_unmerged_blocker_held_in_pg() -> None:
    gh = _load_gh()
    routes = {
        "/repos/COPUR/SmartDock/issues?state=open&labels=ready-for-agent&per_page=100": [
            {
                "number": 24,
                "title": "SMD-24: Dock telemetry",
                "body": "## Use-case mapping\nBlocked by: none",
                "user": {"login": "owner", "type": "User"},
                "updated_at": "2026-12-27T01:00:00Z",
                "labels": [{"name": "ready-for-agent"}],
            },
            {
                "number": 25,
                "title": "SMD-25: Dock alerts",
                "body": "## Use-case mapping\nBlocked by: #12, SMD-14",
                "user": {"login": "owner", "type": "User"},
                "updated_at": "2026-12-27T01:00:00Z",
                "labels": [{"name": "ready-for-agent"}],
            },
        ],
        "/repos/COPUR/SmartDock/issues/24/events?per_page=100": [
            {"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "owner", "type": "User"}, "created_at": "2026-12-27T01:00:00Z"}
        ],
        "/repos/COPUR/SmartDock/issues/25/events?per_page=100": [
            {"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "owner", "type": "User"}, "created_at": "2026-12-27T01:00:00Z"}
        ],
    }
    srv, base_url, _ = _start_mock_github(routes)
    schema = f"chief_intake_cfg_t{secrets.token_hex(4)}"
    ledger = gh.PgClaimLedger(container="ah-acc-db", db="temporal", user="temporal", schema=schema)
    try:
        ledger.ensure_schema()
        client = gh.GitHubHTTPClient(base_url=base_url, secret_reader=lambda ref: f"tok-{ref}")
        src = gh.GitHubSource(client=client, ledger=ledger, blocker_merged_checker=lambda ref: ref == "SMD-14")
        r1 = src.poll_repo(_repo_cfg())
        assert [c["card_key"] for c in r1["claimed"]] == ["SMD-24"]
        assert any(r["card_key"] == "SMD-25" and r["reason"] == "refused_unmerged_blocker" for r in r1["refused"])

        # Second poll after restart: SMD-24 is already_claimed, SMD-25 still held
        src2 = gh.GitHubSource(client=client, ledger=ledger, blocker_merged_checker=lambda ref: ref == "SMD-14")
        r2 = src2.poll_repo(_repo_cfg())
        assert r2["claimed"] == []
        assert [c["card_key"] for c in r2["already_claimed"]] == ["SMD-24"]
    finally:
        srv.shutdown()
        srv.server_close()
        ledger.drop_test_schema()


def test_dry_run_preview_http_route_on_disabled_repo_zero_side_effects() -> None:
    gh = _load_gh()
    routes = {
        "/repos/COPUR/SmartDock/issues?state=open&labels=ready-for-agent&per_page=100": [
            {
                "number": 24,
                "title": "SMD-24: Dock telemetry",
                "body": "## Use-case mapping\nBlocked by: none",
                "user": {"login": "owner", "type": "User"},
                "updated_at": "2026-12-27T01:00:00Z",
                "labels": [{"name": "ready-for-agent"}],
            },
            {
                "number": 25,
                "title": "SMD-25: Dock alerts",
                "body": "## Use-case mapping\nBlocked by: #12",
                "user": {"login": "owner", "type": "User"},
                "updated_at": "2026-12-27T01:00:00Z",
                "labels": [{"name": "ready-for-agent"}],
            },
        ],
        "/repos/COPUR/SmartDock/issues/24/events?per_page=100": [
            {"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "owner", "type": "User"}, "created_at": "2026-12-27T01:00:00Z"}
        ],
        "/repos/COPUR/SmartDock/issues/25/events?per_page=100": [
            {"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "owner", "type": "User"}, "created_at": "2026-12-27T01:00:00Z"}
        ],
    }
    srv, base_url, _ = _start_mock_github(routes)
    schema = f"chief_intake_cfg_t{secrets.token_hex(4)}"
    ledger = gh.PgClaimLedger(container="ah-acc-db", db="temporal", user="temporal", schema=schema)
    try:
        ledger.ensure_schema()
        client = gh.GitHubHTTPClient(base_url=base_url, secret_reader=lambda ref: f"tok-{ref}")
        src = gh.GitHubSource(client=client, ledger=ledger, blocker_merged_checker=lambda _ref: False)
        preview = src.dry_run_repo(_repo_cfg(enabled=False))
        assert [c["card_key"] for c in preview["would_claim"]] == ["SMD-24"]
        assert any(r["card_key"] == "SMD-25" and r["reason"] == "refused_unmerged_blocker" for r in preview["refused"])
        # Zero writes to PostgreSQL claim_ledger or refusals
        assert ledger.list_claims("smartdock") == []
        assert ledger.list_refusals("smartdock") == []
    finally:
        srv.shutdown()
        srv.server_close()
        ledger.drop_test_schema()
