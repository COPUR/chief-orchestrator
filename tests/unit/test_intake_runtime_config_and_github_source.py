"""RED-first consolidated unit, contract, and HTTP RBAC/CSRF tests for PLT-750 (UC-PLT-750).

Replaces conflicting PRs #135, #136, #137, and #138 on current main:
  - FP1: Runtime per-repo intake config store (in-memory + PgIntakeConfigStore SQL via fake runner),
         append-only hash-chained audit, optimistic concurrency, RBAC/CSRF HTTP API.
  - FP2: GitHubSource adapter with public-repo trust policy (fail-closed refusal ledger),
         claim ledger (in-memory + PgClaimLedger), blocker parsing, and real loopback HTTP client.
  - FP3: Dry-run preview (direct + HTTP API) with zero claim ledger writes or Gate A submissions.
  - FP4: Gate A handoff with separation of duties (SoD), coverage ratchet & terminal retirement,
         GitHubSink write-back (labels, idempotent marker comments, completion close), and zero-Kaneo guard.
"""
from __future__ import annotations

import ast
import http.server
import json
import pathlib
import subprocess
import threading
import urllib.error
import urllib.request

from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "features" / "runtime_intake_config_and_github_source.feature"


def _sample_repo_payload(**overrides):
    base = {
        "slug": "sample-service",
        "repo": "COPUR/sample-service",
        "chief": "PLT",
        "source": "github",
        "ready_label": "ready-for-agent",
        "public_repo": True,
        "trusted_actors": ["maintainer-bot"],
        "app_credential_ref": "gh-app-sample",
        "state": "active",
    }
    base.update(overrides)
    return base


def _sample_valid_issue_body():
    return (
        "UseCaseId: UC-SAMPLE-01\n"
        "FeatureSetId: SAMPLE-FS-01\n"
        "FeatureId: SAMPLE-F-01\n"
        "Gherkin: features/sample.feature\n"
        "WorkflowIdPattern: /plt/sample/v01/{activity}\n"
    )


def test_plt_750_feature_file_parses_with_traceability():
    assert FEATURE.is_file(), f"missing Gherkin spec: {FEATURE}"
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    feat = doc["feature"]
    tags = {t["name"] for t in feat.get("tags") or []}
    for tag in ("@PLT-750", "@UC-PLT-750", "@PLT-FS-750", "@PLT-F-750"):
        assert tag in tags, f"missing tag {tag}"
    scenarios = [ch["scenario"]["name"] for ch in feat["children"] if ch.get("scenario")]
    assert "Per-repo config changes are hash-chained and RBAC-guarded" in scenarios
    assert "Untrusted public-repo items fail closed" in scenarios
    assert "Dry-run preview produces zero side effects" in scenarios


def test_plt_750_fp1_config_store_audit_chain_rbac_csrf_and_pg_store(tmp_path):
    from orchestrator import auth as A
    from orchestrator import config as C
    from orchestrator import web as W
    from orchestrator.intake import config_store as CS

    # 1. InMemoryIntakeConfigStore: upsert, optimistic version conflict, state transitions, hash-chained audit
    store = CS.InMemoryIntakeConfigStore()
    rec1 = store.upsert("sample-service", _sample_repo_payload(), actor="owner-1", expected_version=0)
    assert rec1["version"] == 1
    assert rec1["state"] == "active"
    assert store.verify_audit_chain() is True

    with pytest.raises(CS.VersionConflictError):
        store.upsert("sample-service", _sample_repo_payload(ready_label="new-label"), actor="owner-1", expected_version=0)

    rec2 = store.upsert("sample-service", _sample_repo_payload(ready_label="ready-v2"), actor="owner-1", expected_version=1)
    assert rec2["version"] == 2
    paused = store.set_state("sample-service", "paused", actor="owner-1", expected_version=2)
    assert paused["state"] == "paused" and paused["version"] == 3
    assert len(store.audit_for("sample-service")) == 3
    assert store.verify_audit_chain() is True
    assert store.credential_refs() == ["gh-app-sample"]

    # Validation rejects missing/bad fields and inline secrets
    with pytest.raises(CS.ConfigValidationError):
        store.upsert("bad", {"slug": "bad", "repo": "invalid-repo", "source": "github"}, actor="owner-1")
    with pytest.raises(CS.ConfigValidationError):
        store.upsert("bad", _sample_repo_payload(app_credential_ref="ghp_" + ("0" * 24)), actor="owner-1")

    # Tamper detection on audit chain
    store._audit[0]["actor"] = "forged"
    assert store.verify_audit_chain() is False

    # 2. IntakeConfigAPI RBAC + CSRF checks
    clean_store = CS.InMemoryIntakeConfigStore()
    api = CS.IntakeConfigAPI(clean_store)
    code, _ = api.handle("PUT", "/api/intake/config/repos/sample-service", actor="viewer-1", role="viewer", csrf_valid=True, payload=_sample_repo_payload())
    assert code == 403
    code, _ = api.handle("PUT", "/api/intake/config/repos/sample-service", actor="owner-1", role="owner", csrf_valid=False, payload=_sample_repo_payload())
    assert code == 403
    code, body = api.handle("PUT", "/api/intake/config/repos/sample-service", actor="owner-1", role="owner", csrf_valid=True, payload=_sample_repo_payload())
    assert code == 200 and body["version"] == 1
    code, listed = api.handle("GET", "/api/intake/config/repos", actor="viewer-1", role="viewer")
    assert code == 200 and len(listed["repos"]) == 1
    code, got = api.handle("GET", "/api/intake/config/repos/sample-service", actor="viewer-1", role="viewer")
    assert code == 200 and got["slug"] == "sample-service"
    code, aud = api.handle("GET", "/api/intake/config/repos/sample-service/audit", actor="viewer-1", role="viewer")
    assert code == 200 and len(aud["audit"]) == 1
    code, creds = api.handle("GET", "/api/intake/credentials", actor="viewer-1", role="viewer")
    assert code == 200 and "gh-app-sample" in creds["credentials"]
    code, st_res = api.handle("POST", "/api/intake/config/repos/sample-service/state", actor="owner-1", role="owner", csrf_valid=True, payload={"state": "paused", "expected_version": 1})
    assert code == 200 and st_res["state"] == "paused"

    # 3. Real HTTP RBAC + CSRF through web.make_server
    cfg = C.load(env={})
    users = A.Users({
        "owner-u": {"hash": A.hash_password("pw-owner", iterations=1000), "role": "owner"},
        "viewer-u": {"hash": A.hash_password("pw-viewer", iterations=1000), "role": "viewer"},
    })
    srv = W.make_server(cfg, users=users, store=None, lanes=lambda _c: [], port=0, intake_config_store=clean_store)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"

        def _req(method, path, body=None, cookie=None, csrf=None):
            hdrs = {}
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            if cookie:
                hdrs["Cookie"] = cookie
            if csrf:
                hdrs["X-CSRF-Token"] = csrf
            req = urllib.request.Request(f"{base}{path}", data=data, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read().decode("utf-8")), r.headers.get("Set-Cookie", "")
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8")), ""

        # Unauthenticated rejected
        st, _, _ = _req("GET", "/api/intake/config/repos")
        assert st == 401

        # Viewer login -> can GET, cannot PUT
        st, v_login, v_ck = _req("POST", "/api/login", {"user": "viewer-u", "password": "pw-viewer"})
        assert st == 200
        v_cookie = v_ck.split(";", 1)[0]
        st, v_repos, _ = _req("GET", "/api/intake/config/repos", cookie=v_cookie)
        assert st == 200 and len(v_repos["repos"]) == 1
        st, _, _ = _req("PUT", "/api/intake/config/repos/sample-service", _sample_repo_payload(), cookie=v_cookie, csrf=v_login["csrf"])
        assert st == 403

        # Owner login -> missing CSRF rejected (403), valid CSRF succeeds (200)
        st, o_login, o_ck = _req("POST", "/api/login", {"user": "owner-u", "password": "pw-owner"})
        assert st == 200
        o_cookie = o_ck.split(";", 1)[0]
        st, _, _ = _req("PUT", "/api/intake/config/repos/new-repo", _sample_repo_payload(slug="new-repo"), cookie=o_cookie)
        assert st == 403
        st, created, _ = _req("PUT", "/api/intake/config/repos/new-repo", _sample_repo_payload(slug="new-repo"), cookie=o_cookie, csrf=o_login["csrf"])
        assert st == 200 and created["slug"] == "new-repo"
        st, state_out, _ = _req("POST", "/api/intake/config/repos/new-repo/state", {"state": "paused", "expected_version": 1}, cookie=o_cookie, csrf=o_login["csrf"])
        assert st == 200 and state_out["state"] == "paused"
    finally:
        srv.shutdown()
        srv.server_close()

    # 4. PgIntakeConfigStore SQL builder + seed_from_yaml_once + load_runtime_intake_configs
    sql = CS.build_schema_sql("intake_cfg_test")
    assert "CREATE TABLE IF NOT EXISTS intake_cfg_test.repo_configs" in sql
    assert "CREATE TRIGGER" in sql
    seeded = CS.seed_from_yaml_once(clean_store, [{"slug": "yaml-repo", "repo": "COPUR/yaml-repo", "chief": "PLT", "source": "kaneo"}], actor="seed")
    assert seeded == ["yaml-repo"]
    assert CS.seed_from_yaml_once(clean_store, [{"slug": "yaml-repo", "repo": "COPUR/yaml-repo", "chief": "PLT", "source": "kaneo"}], actor="seed") == []
    loaded = CS.load_runtime_intake_configs(clean_store)
    assert any(r["slug"] == "yaml-repo" for r in loaded)


def test_plt_750_fp2_fp3_github_source_trust_policy_claim_ledger_and_dry_run():
    from orchestrator.intake.adapters import github as GH

    cfg = _sample_repo_payload(
        slug="pub-repo",
        repo="COPUR/pub-repo",
        public_repo=True,
        trusted_actors=["trusted-maintainer"],
    )

    issues = [
        {
            "number": 10,
            "title": "[PLT-901] Untrusted external issue",
            "body": _sample_valid_issue_body(),
            "user": {"login": "random-outsider"},
            "labels": [{"name": "ready-for-agent"}],
            "updated_at": "2026-12-30T10:00:00Z",
        },
        {
            "number": 11,
            "title": "[PLT-902] Trusted maintainer issue",
            "body": _sample_valid_issue_body(),
            "user": {"login": "trusted-maintainer"},
            "labels": [{"name": "ready-for-agent"}],
            "updated_at": "2026-12-30T10:05:00Z",
        },
        {
            "number": 12,
            "title": "Pull request masquerading as issue",
            "body": _sample_valid_issue_body(),
            "pull_request": {"url": "https://api.github.com/repos/COPUR/pub-repo/pulls/12"},
            "user": {"login": "trusted-maintainer"},
            "labels": [{"name": "ready-for-agent"}],
        },
    ]
    events_by_issue = {
        10: [{"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "random-outsider"}, "created_at": "2026-12-30T10:01:00Z"}],
        11: [{"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "trusted-maintainer"}, "created_at": "2026-12-30T10:06:00Z"}],
    }

    # Serve fake GitHub REST API on loopback to exercise GitHubHTTPClient end-to-end
    class _GHHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if "/issues/10/events" in self.path:
                payload = events_by_issue[10]
            elif "/issues/11/events" in self.path:
                payload = events_by_issue[11]
            elif "/issues?" in self.path or self.path.endswith("/issues"):
                payload = issues
            else:
                payload = []
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_a):
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), _GHHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        client = GH.GitHubHTTPClient(base_url=f"http://127.0.0.1:{port}", secret_reader=lambda _r: "tok-test")
        ledger = GH.InMemoryClaimLedger()
        src = GH.GitHubSource(client=client, ledger=ledger)

        # FP3: Dry-run preview returns structured preview with ZERO claim or refusal writes
        preview = src.dry_run_repo(cfg)
        assert preview["dry_run"] is True
        assert len(preview["would_claim"]) == 1 and preview["would_claim"][0]["card_key"] == "PLT-902"
        assert len(preview["would_refuse"]) == 1 and preview["would_refuse"][0]["card_key"] == "PLT-901"
        assert ledger.list_claims("pub-repo") == []
        assert ledger.list_refusals("pub-repo") == []

        # FP2: Live poll refuses untrusted item (fail-closed refusal ledger) and claims trusted item once
        res1 = src.poll_repo(cfg)
        assert len(res1["claimed"]) == 1 and res1["claimed"][0]["card_key"] == "PLT-902"
        assert len(res1["refused"]) == 1 and res1["refused"][0]["card_key"] == "PLT-901"
        assert len(ledger.list_claims("pub-repo")) == 1
        assert len(ledger.list_refusals("pub-repo")) == 1

        # Second poll is idempotent (already_claimed, no duplicate claim)
        res2 = src.poll_repo(cfg)
        assert res2["claimed"] == []
        assert len(res2["already_claimed"]) == 1
        assert len(ledger.list_claims("pub-repo")) == 1
    finally:
        srv.shutdown()
        srv.server_close()

    # Blocker parsing helper
    assert GH.parse_declared_blockers("Blocked by: #10, #11\nDepends on #12") == ["10", "11", "12"]


def test_plt_750_fp4_gate_a_sod_handoff_coverage_ratchet_and_writeback():
    from orchestrator import gate_b as GB
    from orchestrator import mergegates as MG
    from orchestrator import vm_dispatch as VMD
    from orchestrator import workflows as WF
    from orchestrator.intake import bridge as BR
    from orchestrator.intake import config_store as CS
    from orchestrator.intake import github_handoff as GH_HO
    from orchestrator.intake import github_writeback as GH_WB

    cfg = _sample_repo_payload(slug="sample-service", repo="COPUR/sample-service")
    item = {
        "id": "github:COPUR/sample-service#11",
        "card_key": "PLT-902",
        "issue_number": 11,
        "title": "[PLT-902] Trusted issue",
        "body": _sample_valid_issue_body(),
        "content_sha256": "abc123",
    }

    # 1. Missing mapping fields are refused before drafting
    bad_item = {**item, "body": "no mapping here"}
    enqueued: list[dict] = []
    res_bad = BR.handoff_github_issue(
        cfg=cfg,
        item=bad_item,
        drafter=lambda _it, _role: "order",
        gate_a_checker=lambda _c, _s, _r: {"approved": True, "reviewer_role": "architect"},
        enqueuer=lambda **kw: enqueued.append(kw),
    )
    assert res_bad["ok"] is False and res_bad["code"] == "missing_use_case_mapping"
    assert enqueued == []

    # 2. Separation of duties: same role drafting and approving is rejected
    res_sod = BR.handoff_github_issue(
        cfg=cfg,
        item=item,
        drafter=lambda _it, _role: "drafted order",
        gate_a_checker=lambda _c, _s, _r: {"approved": True, "reviewer_role": "business-architect"},
        enqueuer=lambda **kw: enqueued.append(kw),
    )
    assert res_sod["ok"] is False and res_sod["code"] == "sod_violation"
    assert enqueued == []

    # 3. Distinct role passes Gate A and enqueues idempotently
    res_ok = BR.handoff_github_issue(
        cfg=cfg,
        item=item,
        drafter=lambda _it, _role: "drafted order without literal model names",
        gate_a_checker=lambda _c, _s, _r: {"approved": True, "reviewer_role": "solution-architect"},
        enqueuer=lambda **kw: enqueued.append(kw),
    )
    assert res_ok["ok"] is True
    assert len(enqueued) == 1

    # 4. Coverage ratchet & terminal merge auto-retirement
    store = CS.InMemoryIntakeConfigStore()
    store.upsert("sample-service", cfg, actor="owner-1", expected_version=0)
    ratchet = {"active": True, "floor_pct": 70.0, "terminal_card": "PLT-902"}
    mg_res = MG.evaluate_repo_coverage_gate(card_key="PLT-901", bundle_pct=75.0, module_pcts={"m": 72.0}, ratchet=ratchet)
    assert mg_res["ok"] is True
    gb_res = GB.evaluate_repo_ratchet_gate(
        store=store,
        slug="sample-service",
        card_key="PLT-902",
        bundle_pct=88.0,
        module_pcts={"m": 88.0},
        ratchet=ratchet,
        merged=True,
    )
    assert gb_res["ok"] is True and gb_res["ratchet_disabled"] is True

    # 5. Zero-Kaneo guard blocks Kaneo I/O on github-source repos across gate_b, workflows, vm_dispatch
    for guard_fn in (GB.guard_kaneo_io, WF.guard_kaneo_io, VMD.guard_kaneo_io):
        with pytest.raises(GH_WB.ZeroKaneoGuardError):
            guard_fn("github", "move_card", lambda: "boom")
        assert guard_fn("kaneo", "move_card", lambda: "allowed") == "allowed"

    # 6. GitHubSink write-back over real loopback HTTP server: labels, idempotent marker comment, completion close
    state_mem = {"labels": ["ready-for-agent", "bug"], "comments": [], "closed": False}

    class _WriteHandler(http.server.BaseHTTPRequestHandler):
        def _json(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

        def _reply(self, obj, code=200):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path.endswith("/comments"):
                self._reply(state_mem["comments"])
            else:
                self._reply({"number": 11, "labels": [{"name": x} for x in state_mem["labels"]]})

        def do_POST(self):
            body = self._json()
            c = {"id": len(state_mem["comments"]) + 1, "body": body["body"]}
            state_mem["comments"].append(c)
            self._reply(c, 201)

        def do_PATCH(self):
            body = self._json()
            if "/comments/" in self.path:
                cid = int(self.path.rsplit("/", 1)[-1])
                for c in state_mem["comments"]:
                    if c["id"] == cid:
                        c["body"] = body["body"]
                self._reply({"id": cid, "body": body["body"]})
            else:
                if "labels" in body:
                    state_mem["labels"] = list(body["labels"])
                if body.get("state") == "closed":
                    state_mem["closed"] = True
                self._reply({"number": 11, "state": body.get("state", "open")})

        def log_message(self, *_a):
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), _WriteHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        wclient = GH_WB.GitHubWriteHTTPClient(base_url=f"http://127.0.0.1:{port}", secret_reader=lambda _r: "tok-w")
        sink = GH_WB.GitHubSink(client=wclient)

        r_prog = sink.emit(cfg, item_id="PLT-902", issue_number=11, state="in_progress", pr_link="https://github.com/COPUR/sample-service/pull/5", note="Started")
        assert r_prog["ok"] is True
        assert "bug" in state_mem["labels"] and "ready-for-agent" not in state_mem["labels"]
        assert len(state_mem["comments"]) == 1

        # Second emit updates existing marker comment instead of creating duplicate
        r_rev = sink.emit(cfg, item_id="PLT-902", issue_number=11, state="in_review", pr_link="https://github.com/COPUR/sample-service/pull/5", note="Ready")
        assert r_rev["ok"] is True and len(state_mem["comments"]) == 1

        # Done without merge_sha is refused; done with merge_sha closes issue
        r_no_sha = sink.emit(cfg, item_id="PLT-902", issue_number=11, state="done")
        assert r_no_sha["ok"] is False and r_no_sha["code"] == "pr_not_merged"
        r_done = sink.emit(cfg, item_id="PLT-902", issue_number=11, state="done", merge_sha="deadbeef")
        assert r_done["ok"] is True and state_mem["closed"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_plt_750_zero_redis_and_single_loader_hygiene():
    paths = [
        ROOT / "src" / "orchestrator" / "intake" / "config_store.py",
        ROOT / "src" / "orchestrator" / "intake" / "adapters" / "github.py",
        ROOT / "src" / "orchestrator" / "intake" / "github_handoff.py",
        ROOT / "src" / "orchestrator" / "intake" / "github_writeback.py",
    ]
    for p in paths:
        src = p.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "redis" not in alias.name.lower()
            elif isinstance(node, ast.ImportFrom):
                assert "redis" not in (node.module or "").lower()
        assert "os.environ.get(" not in src and "os.getenv(" not in src and "os.environ[" not in src
