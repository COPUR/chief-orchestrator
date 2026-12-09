"""Functional: the Chief Arena "Disk" tab, steward run/approve buttons and /metrics over HTTP, with RBAC + CSRF + confirmation."""
import json, pathlib, sys, threading
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "unit"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pytest
import jfx
from orchestrator import auth as A, config as C, events as E, web as W
from orchestrator.steward import audit as AU, core as K, inventory as INV
from test_web_functional import Client


@pytest.fixture(params=["darwin", "linux"])
def disk_app(request, fxrepo, tmp_path, monkeypatch):
    c = C.load(path=fxrepo.cfg_path, env={})
    sc = jfx.make_cfg(tmp_path, request.param, mutate=lambda d: d["inventory"].update(min_mib=1))
    c["lifecycle"], c["steward"] = sc["lifecycle"], sc["steward"]
    docker = jfx.FakeDocker(); jfx.populate(tmp_path, sc, docker)
    ctx = K.Context(sc, docker=docker, guard=lambda: {"ok": True})
    audit = AU.FileAudit(tmp_path / "audit.jsonl")
    INV.run(sc, ctx, audit)
    audit.append(AU.build("delete", module="node", kind="path", artifact="/x/node_modules", size=3 * 1024 ** 2, event="pr_closed", rule="node", outcome="ok"))
    pathlib.Path(sc["steward"]["var_dir"], "approvals.json").write_text(json.dumps([{"ref": "/x/model.gguf", "module": "local_models", "kind": "path", "size": 7, "rule": "local_models"}]))
    started = []
    users = A.Users({"ali": {"hash": A.hash_password("pw-manager", iterations=1000), "role": "release-manager"},
                     "vic": {"hash": A.hash_password("pw-viewer", iterations=1000), "role": "viewer"}})
    srv = W.make_server(c, users=users, store=E.store(c), lanes=lambda cfg: {}, port=0, steward=(ctx, audit),
                        starter=lambda cfg, args: started.append(args) or f"artifact-steward-gui-{len(started)}")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, audit, started, monkeypatch
    srv.shutdown()


def test_disk_tab_and_metrics_need_login(disk_app):
    srv, *_ = disk_app
    cl = Client(srv)
    assert cl.req("GET", "/api/disk")[0] == 401
    assert cl.req("GET", "/metrics")[0] == 401
    assert cl.req("POST", "/api/steward/run", {"confirm": True})[0] == 401


def test_viewer_sees_the_disk_tab_read_only(disk_app):
    srv, audit, started, _ = disk_app
    cl = Client(srv); assert cl.login("vic", "pw-viewer") == 200
    code, raw, _ = cl.req("GET", "/api/disk"); d = json.loads(raw)
    assert code == 200 and d["version"] == "0.1.0" and d["host"]["total_bytes"] > 0 and d["host"]["threshold_gib"] == 30
    assert d["host"]["refuse_heavy_gib"] == 20 and d["host"]["status"] in ("ok", "low")
    assert any(u["path"].endswith("mystery-tool") for u in d["unknown"])            # unknowns are listed
    assert d["per_stack"] and "local_models" in d["report_only"]                      # per-stack + report-only areas
    assert d["recent_deletes"][0]["artifact"] == "/x/node_modules" and d["weekly_reclaimed_bytes"] == 3 * 1024 ** 2
    assert d["awaiting_approval"][0]["ref"] == "/x/model.gguf" and d["audit_chain"]["ok"] and "images_bytes" in d["docker"]
    hdr = {"X-CSRF-Token": cl.csrf}
    assert cl.req("POST", "/api/steward/run", {"confirm": True}, hdr)[0] == 403
    assert cl.req("POST", "/api/steward/approve", {"confirm": True, "approve": ["/x/model.gguf"]}, hdr)[0] == 403
    assert started == []
    code, txt, h = cl.req("GET", "/metrics")
    assert code == 200 and "steward_bytes_reclaimed_total 3145728" in txt and "steward_audit_chain_ok 1" in txt and h["Content-Type"].startswith("text/plain")


def test_release_manager_runs_and_approves_with_csrf_confirmation_and_audit(disk_app):
    srv, audit, started, _ = disk_app
    cl = Client(srv); assert cl.login("ali", "pw-manager") == 200
    assert cl.req("POST", "/api/steward/run", {"confirm": True})[0] == 403                    # no CSRF
    hdr = {"X-CSRF-Token": cl.csrf}
    assert cl.req("POST", "/api/steward/run", {}, hdr)[0] == 400                               # no confirmation
    code, raw, _ = cl.req("POST", "/api/steward/run", {"confirm": True}, hdr)
    assert code == 200 and json.loads(raw)["dry_run"] is True and started[-1] == {"trigger": "gui", "dry_run": True, "actor": "ali"}
    assert cl.req("POST", "/api/steward/run", {"confirm": True, "dry_run": False}, hdr)[0] == 200 and started[-1]["dry_run"] is False
    assert cl.req("POST", "/api/steward/approve", {"confirm": True}, hdr)[0] == 400              # needs refs
    code, raw, _ = cl.req("POST", "/api/steward/approve", {"confirm": True, "approve": ["/x/model.gguf"]}, hdr)
    assert code == 200 and started[-1]["approve"] == ["/x/model.gguf"] and started[-1]["dry_run"] is False
    recs = AU.records(audit.rows())
    assert [r["action"] for r in recs if r["event"] == "gui"] == ["run", "run", "approve"]
    assert all(r["detail"]["actor"] == "ali" for r in recs if r["event"] == "gui") and AU.verify(audit.rows())["ok"]


def test_temporal_down_is_reported_not_crashed(disk_app):
    srv, audit, started, _ = disk_app
    srv.app.starter = lambda cfg, args: (_ for _ in ()).throw(ConnectionError("down"))
    cl = Client(srv); cl.login("ali", "pw-manager")
    code, raw, _ = cl.req("POST", "/api/steward/run", {"confirm": True}, {"X-CSRF-Token": cl.csrf})
    assert code == 503 and "ConnectionError" in raw


def test_metrics_scrape_token_from_env_only(disk_app):
    srv, audit, started, mp = disk_app
    cl = Client(srv)
    assert cl.req("GET", "/metrics", headers={"Authorization": "Bearer guess"})[0] == 401      # token unset: never anonymous
    mp.setenv("CHIEF_METRICS_TOKEN", "scrape-secret-1")
    assert cl.req("GET", "/metrics", headers={"Authorization": "Bearer nope"})[0] == 401
    code, txt, _ = cl.req("GET", "/metrics", headers={"Authorization": "Bearer scrape-secret-1"})
    assert code == 200 and "steward_host_free_bytes" in txt and "scrape-secret-1" not in txt


def test_disk_tab_survives_a_broken_docker_and_audit(disk_app, tmp_path):
    srv, audit, started, _ = disk_app
    app = srv.app
    ctx, _ = app._steward
    class Boom:
        def system_df(self):
            raise OSError("socket")
    class BadAudit:
        def rows(self):
            raise RuntimeError("pg down")
    ctx._docker = Boom(); app._steward = (ctx, BadAudit())
    cl = Client(srv); cl.login("vic", "pw-viewer")
    d = json.loads(cl.req("GET", "/api/disk")[1])
    assert d["docker"] == {"error": "OSError"} and d["audit_error"] == "RuntimeError" and d["recent_deletes"] == []
    assert "steward_deletes_total 0" in cl.req("GET", "/metrics")[1]
