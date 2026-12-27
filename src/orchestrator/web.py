"""Chief Arena: local gamified release GUI. Stdlib HTTP server bound to loopback (host/port from the config loader),
reads live from the event store, package files and Temporal. Login: local users hashed with PBKDF2 (stored in the macOS keychain), OIDC for Keycloak wired
+ RBAC (viewer / release-manager), server-side sessions, HttpOnly SameSite=Strict cookie, CSRF header, confirmation
and an AuditAction event for every planner action. No secrets are ever sent to the browser."""
from __future__ import annotations
import asyncio, http.cookies, json, pathlib, secrets, threading, time, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from . import arena_feed as AF, auth as A, config as C, decisions as D, events as E, gamify as G, packages as P, release as R

def dt_iso(t):
    import datetime as dt
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


UI = pathlib.Path(__file__).with_name("webui")
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/app.css": ("app.css", "text/css; charset=utf-8")}
CSP = "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"


_LOOP = {"loop": None, "lock": threading.Lock()}


def _loop():
    """One long-lived asyncio loop thread for Temporal calls (the SDK client must not be driven from many
    short-lived asyncio.run loops in server threads)."""
    with _LOOP["lock"]:
        if _LOOP["loop"] is None:
            lp = asyncio.new_event_loop()
            threading.Thread(target=lp.run_forever, daemon=True, name="temporal-loop").start()
            _LOOP["loop"] = lp
        return _LOOP["loop"]


def temporal_lanes(c):
    """Recent release workflows per enabled repo (ids are namespaced <repo>/...)."""
    from . import client as CL

    async def go():
        cl = await CL.connect(); out = {}
        for r in c["repos"]:
            if not r["enabled"]:
                continue
            q = f'WorkflowId STARTS_WITH "{r["slug"]}/"'
            out[r["slug"]] = [{"id": w.id, "type": w.workflow_type, "status": w.status.name if w.status else None,
                               "start": w.start_time.isoformat() if w.start_time else None}
                              async for w in cl.list_workflows(q, limit=20)]
        return out
    try:
        return asyncio.run_coroutine_threadsafe(go(), _loop()).result(timeout=15)
    except Exception as e:  # Temporal down must not take the GUI down
        return {"error": f"temporal: {type(e).__name__}"}


def reconcile_lanes(raw_lanes, stale_after_s=14400, now_ts=None):
    """Mark stale RUNNING Temporal lanes as STALE_CLEARED while preserving full workflow history."""
    if not isinstance(raw_lanes, dict) or "error" in raw_lanes:
        return raw_lanes
    import datetime as dt
    now_v = time.time() if now_ts is None else float(now_ts)
    out = {}
    for slug, rows in raw_lanes.items():
        if not isinstance(rows, list):
            out[slug] = rows
            continue
        items = []
        for w in rows:
            item = dict(w)
            st = str(item.get("status") or "UNKNOWN")
            stale = False
            if st == "RUNNING":
                raw_start = item.get("start")
                try:
                    parsed = dt.datetime.fromisoformat(str(raw_start).replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=dt.timezone.utc)
                    stale = (now_v - parsed.timestamp()) >= stale_after_s
                except (ValueError, TypeError):
                    stale = True
            item["reconciled_status"] = "STALE_CLEARED" if stale else st
            item["reconciled"] = stale
            item["history_preserved"] = True
            items.append(item)
        out[slug] = items
    return out


class App:
    def __init__(self, c, users, store, lanes, intake=None, arena_snapshot=None, intake_config_store=None):
        self.c, self.users, self.s, self.lanes = c, users, store, lanes
        self._intake, self._ilock = intake, threading.Lock()
        self._intake_config_store = intake_config_store
        self._arena_fn, self._alock = arena_snapshot, threading.Lock()
        self._arena_cache = None
        self.sessions = A.Sessions(c["web"]["session_ttl_s"])
        self.fails, self.lock = {}, threading.Lock()
        self.enabled = [r["slug"] for r in c["repos"] if r["enabled"]]

    def arena(self):
        with self._alock:
            now_v = time.monotonic()
            if self._arena_cache and (now_v - self._arena_cache[0]) < 15.0:
                return self._arena_cache[1]
            if self._arena_fn is not None:
                snap = self._arena_fn(self.c)
            elif any(str(r.get("repo") or "").startswith("COPUR/") for r in self.c["repos"]):
                snap = AF.collect_snapshot(self.c)
            else:
                snap = {"live_only": bool(self.c.get("arena", {}).get("live_only", True)), "as_of": dt_iso(time.time()),
                        "chiefs": {}, "bosses": [], "events": [], "io_usage": {"reads": 0, "writes": 0, "network_calls": 0, "latency_ms": 0.0}}
            self._arena_cache = (now_v, snap)
            return snap

    def repo(self, q):
        r = (q.get("repo") or [self.enabled[0] if self.enabled else ""])[0]
        if r not in self.enabled:
            raise KeyError(r)
        return r

    def evs(self, repo):
        return [r["event"] for r in self.s.read(repo)]

    def verdicts(self, repo):
        v = {}
        for e in self.evs(repo):
            if e["type"] in ("PackageVerified", "PackageRejected"):
                v[e["data"]["package_id"]] = ("verified" if e["type"] == "PackageVerified" else "rejected", e["data"])
        return v

    # ---- read views
    def v_repos(self, q):
        return {"repos": [{"slug": r["slug"], "chief": r.get("chief"), "enabled": r["enabled"], "queue": r["queue"]} for r in self.c["repos"]],
                "canvas_url": self.c["xp"].get("canvas_url")}

    def v_timeline(self, q):
        repo = self.repo(q); evs = self.evs(repo); proj = E.project(evs)
        feats = {k: {"versions": [h["version"] for h in v["history"]], "version": v["version"], "status": v["status"],
                     "paused": v["paused"], "pinned": v["pinned"], "first_mvp": v["first_mvp"], "tests": len(v["tests"]),
                     "history": [{"version": h["version"], "mvp": h["mvp"], "pr": h["pr"], "commit": (h["commit"] or "")[:12]} for h in v["history"]]}
                 for k, v in sorted(proj.items())}
        return {"repo": repo, "features": feats,
                "events": [{k: e.get(k) for k in ("type", "feature", "version", "mvp", "ts", "actor")} for e in evs if e.get("feature")]}

    def v_packages(self, q):
        repo = self.repo(q); vd = self.verdicts(repo); out = []
        for p in P.load_packages(self.c["release"]["packages_dir"], repo):
            b, d = vd.get(p["package_id"], ("built", {}))
            out.append({k: p[k] for k in ("package_id", "semver", "mvp", "source_sha", "paused", "rolled_back", "excluded_tests", "created")}
                       | {"features": [{"id": f["id"], "version": f["version"], "pinned": f["pinned"]} for f in p["features"]],
                          "tests": len(p["test_manifest"]), "badge": b, "against": d.get("against"),
                          "records": d.get("records", []), "regression": self._regression(repo, p["package_id"], d),
                          **self._evidence(repo, p["package_id"], d),
                          "report": f"/api/report?repo={repo}&package={p['package_id']}" if b != "built" else None})
        return {"repo": repo, "packages": out}

    def _regression_file(self, repo, pid):
        f = pathlib.Path(self.c["release"]["var_dir"]) / repo / f"{pid}.regression.json"
        return json.loads(f.read_text()) if f.exists() else None

    def _regression(self, repo, pid, d):
        return d.get("regression") or (lambda r: r and {"runner": r["runner"], "evidence": r["evidence"], "label": r["label"]})(self._regression_file(repo, pid))

    def _evidence(self, repo, pid, d):
        reg = d.get("regression") or self._regression_file(repo, pid) or {}
        ev = reg.get("evidence")      # re-executed | precheck | None (not run yet)
        return {"evidence": ev, "evidence_label": reg.get("label") or ("Regression not run yet" if ev is None else "")}

    def v_findings(self, q):
        """Security findings from the latest sweep per PR. CRITICAL blocks; HIGH is recorded and shown (Ali, 9 Dec 2026)."""
        f = pathlib.Path(self.c["paths"]["var_dir"]) / "sweep.dryrun.jsonl"
        prs = {}
        if f.exists():
            for line in f.read_text().splitlines():
                try:
                    rep = json.loads(line)
                except ValueError:
                    continue
                for p in rep.get("prs") or []:
                    rec = p.get("recorded")
                    if not rec:
                        continue
                    fi = rec.get("findings") or {"critical": rec.get("foxguard_critical_new") or 0, "high": rec.get("foxguard_high_new") or 0, "details": []}
                    cr, hi = int(fi.get("critical") or 0), int(fi.get("high") or 0)
                    prs[p["pr"]] = {"pr": p["pr"], "card": p.get("card"), "title": p.get("title", ""), "critical": cr, "high": hi,
                                    "details": fi.get("details", []), "status": "blocking" if cr else "recorded" if hi else "clean",
                                    "decision": p.get("decision")}
        rows = list(prs.values())
        return {"blocking_severity": "critical", "prs": rows, "totals": {"critical": sum(r["critical"] for r in rows), "high": sum(r["high"] for r in rows)},
                "as_of": dt_iso(f.stat().st_mtime) if f.exists() else None}

    def v_report(self, q):
        repo = self.repo(q); pid = (q.get("package") or [""])[0]
        p = pathlib.Path(self.c["release"]["var_dir"]) / repo / f"{pid}.verification.json"
        if "/" in pid or not p.exists():
            raise KeyError(pid)
        return json.loads(p.read_text())

    def v_matrix(self, q):
        repo = self.repo(q); rows = []
        for p in P.load_packages(self.c["release"]["packages_dir"], repo):
            f = pathlib.Path(self.c["release"]["var_dir"]) / repo / f"{p['package_id']}.regression.json"
            if f.exists():
                m = json.loads(f.read_text())["matrix"]
                if m:
                    rows.append({"package": p["package_id"], "cells": m})
        return {"repo": repo, "rows": rows}

    def v_leaderboard(self, q):
        evs = [e for r in self.enabled for e in self.evs(r)]
        rel = G.release_xp(evs, self.c["xp"])
        chiefs = {r["slug"]: str(r.get("chief") or r["slug"]).upper() for r in self.c["repos"]}
        snap = self.arena()
        if self.c.get("arena", {}).get("live_only"):
            chief_rel = {chiefs.get(slug, slug.upper()): rdata for slug, rdata in rel.items()}
            names = list(dict.fromkeys([*AF.ALL_CHIEFS, *chiefs.values()])) if any(
                str(r.get("repo") or "").startswith("COPUR/") for r in self.c["repos"]
            ) else list(dict.fromkeys(chiefs.values()))
            return {"repos": rel, "rows": G.live_leaderboard(names, chief_rel, snap.get("events") or [], self.c["xp"]),
                    "live_only": True, "as_of": snap.get("as_of"), "seed_as_of": None}
        return {"repos": rel, "rows": G.leaderboard(rel, self.c["xp"]["seed"], chiefs), "seed_as_of": self.c["xp"]["seed"].get("as_of")}

    def v_chiefs(self, q):
        snap = self.arena()
        return {"chiefs": snap.get("chiefs") or {}, "as_of": snap.get("as_of"), "live_only": snap.get("live_only", True)}

    def v_bosses(self, q):
        snap = self.arena()
        bosses = snap.get("bosses") or []
        return {"bosses": bosses, "total": len(bosses), "as_of": snap.get("as_of")}

    def v_events(self, q):
        repo = self.repo(q); rows = self.s.read(repo)
        return {"repo": repo, "chain": E.verify_chain(rows), "events": [r["event"] | {"seq": r["seq"], "hash": r["hash"][:12]} for r in rows][-200:]}

    # ---- planner (release-manager only)
    def plan(self, sess, body):
        if body.get("confirm") is not True:
            return 400, {"error": "confirmation required (confirm: true)"}
        repo = body.get("repo")
        if repo not in self.enabled:
            return 422, {"error": f"unknown or disabled repo {repo}"}
        rb = {k: (None if v in (None, "") else int(v)) for k, v in (body.get("rollback") or {}).items()}
        mvp = body.get("mvp") or max((e["mvp"] for e in self.evs(repo) if e.get("mvp")), key=E.mvp_num, default=None)
        if not mvp:
            return 422, {"error": f"{repo}: no MVP in the event log"}
        try:
            p = D.planner_action(self.c, self.s, {"user": sess["user"], "role": sess["role"], "via": "gui"}, repo, mvp,
                                 replay=list(body.get("replay") or []), pause=list(body.get("pause") or []), rollback=rb)
        except (P.PlanError, R.ReleaseError, E.EventError) as e:
            return 422, {"error": str(e)}
        return 200, {"plan": {k: v for k, v in p.items() if k != "events_view"}}

    # ---- chat intake (intake.submit to chat/confirm, intake.read to list)
    def intake(self):
        """(service, chat sessions); built on first use from the config loader unless injected (tests)."""
        with self._ilock:
            if self._intake is None:
                from .intake import chat as CH, core as IC
                from .client import connect
                ctx = IC.context(self.c)
                svc = IC.IntakeService(self.c, ctx.store, starter=IC.TemporalStarter(self.c, connect))
                self._intake = (svc, CH.ChatSessions(svc, refiner=_refiner(self.c, ctx)))
            return self._intake

    def intake_chat(self, sess, body):
        _, chats = self.intake()
        return 200, chats.turn(body.get("session"), sess["user"], body.get("message"))

    def intake_confirm(self, sess, body):
        from .intake.model import ValidationError
        svc, chats = self.intake()
        ident = {"user": sess["user"], "role": sess["role"], "roles": sorted(A.ROLES.get(sess["role"], ())), "via": "gui"}
        try:
            return 200, chats.confirm(body.get("session"), sess["user"], body.get("confirm"), ident)
        except PermissionError as e:
            return 400, {"error": str(e)}
        except ValidationError as e:
            return 422, {"error": str(e)}

    def intake_config_api(self):
        from .intake import config_store as CS
        if self._intake_config_store is None:
            self._intake_config_store = CS.InMemoryIntakeConfigStore()
        return CS.IntakeConfigAPI(self._intake_config_store)

    def v_intake_items(self, q):
        svc, _ = self.intake()
        return {"items": svc.list(limit=int((q.get("limit") or ["20"])[0]))}

    def login(self, body):
        u, pw = str(body.get("user", "")), str(body.get("password", ""))
        with self.lock:
            f = [t for t in self.fails.get(u, []) if t > time.time() - 300]
            self.fails[u] = f
            if len(f) >= 5:
                return 429, {"error": "too many attempts, wait 5 minutes"}, None
        role = self.users.authenticate(u, pw)
        if not role:
            with self.lock:
                self.fails[u].append(time.time())
            return 401, {"error": "invalid credentials"}, None
        sid, csrf = self.sessions.create(u, role)
        return 200, {"user": u, "role": role, "csrf": csrf}, sid


GETS = {"/api/repos": "v_repos", "/api/timeline": "v_timeline", "/api/packages": "v_packages", "/api/matrix": "v_matrix",
        "/api/leaderboard": "v_leaderboard", "/api/findings": "v_findings", "/api/events": "v_events", "/api/report": "v_report",
        "/api/intake/items": "v_intake_items", "/api/chiefs": "v_chiefs", "/api/bosses": "v_bosses"}
GET_ACTION = {"/api/intake/items": "intake.read"}


def _refiner(c, ctx):
    from .intake import chat as CH
    ch = c["intake"]["chat"]
    if ch["refiner"] == "ollama" and ch["ollama"]["enabled"]:
        cl = ctx.http(ch["ollama"]["url"], {})
        cl.o = {**cl.o, "timeout_s": ch["ollama"]["timeout_s"], "max_retries": 0}
        return CH.OllamaRefiner(cl, ch["ollama"]["model"])
    return CH.TemplateRefiner()


def handler(app):
    class H(BaseHTTPRequestHandler):
        server_version = "ChiefArena"
        sys_version = ""

        def log_message(self, *a):  # no request logging to stderr (paths may carry ids)
            pass

        def _send(self, code, obj=None, ctype="application/json", raw=None, cookie=None):
            body = raw if raw is not None else json.dumps(obj, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", CSP); self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer"); self.send_header("Cache-Control", "no-store")
            if cookie is not None:
                self.send_header("Set-Cookie", cookie)
            self.end_headers(); self.wfile.write(body)

        def _sess(self):
            ck = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
            return app.sessions.get(ck["sid"].value) if "sid" in ck else None, (ck["sid"].value if "sid" in ck else None)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 65536:
                return None
            try:
                b = json.loads(self.rfile.read(n))
                return b if isinstance(b, dict) else None
            except ValueError:
                return None

        def do_GET(self):
            u = urllib.parse.urlparse(self.path); q = urllib.parse.parse_qs(u.query)
            if u.path in STATIC:
                f, ct = STATIC[u.path]
                return self._send(200, raw=(UI / f).read_bytes(), ctype=ct)
            if u.path == "/auth/oidc/login":
                if app.c["auth"]["mode"] != "oidc":
                    return self._send(503, {"error": "OIDC is not active: auth.mode is local until the ELMS Keycloak realm runs"})
                url, verifier = A.oidc_authorize_url(app.c["auth"]["oidc"], secrets.token_urlsafe(16))
                return self._send(501, {"error": "OIDC callback (code exchange + JWKS verification) not enabled yet", "authorize": url.split("?")[0]})
            sess, _ = self._sess()
            if not sess:
                return self._send(401, {"error": "login required"})
            ident = {"user": sess["user"], "role": sess["role"], "via": "gui"}
            if u.path.startswith("/api/intake/config/") or u.path == "/api/intake/credentials":
                if not D.decide(ident, "intake.config.read", u.path):
                    return self._send(403, {"error": "forbidden"})
                code, obj = app.intake_config_api().handle("GET", u.path, actor=sess["user"], role=sess["role"])
                return self._send(code, obj)
            if not D.decide(ident, GET_ACTION.get(u.path, "read"), u.path):
                return self._send(403, {"error": "forbidden"})
            if u.path == "/api/me":
                return self._send(200, {"user": sess["user"], "role": sess["role"], "can_plan": A.can(sess["role"], "plan")})
            if u.path == "/api/lanes":
                return self._send(200, reconcile_lanes(app.lanes(app.c), stale_after_s=app.c["arena"]["stale_running_after_s"]))
            if u.path not in GETS:
                return self._send(404, {"error": "not found"})
            try:
                return self._send(200, getattr(app, GETS[u.path])(q))
            except KeyError as e:
                return self._send(404, {"error": f"unknown {e}"})

        def do_POST(self):
            u = urllib.parse.urlparse(self.path); body = self._body()
            if u.path == "/api/login":
                if body is None:
                    return self._send(400, {"error": "json body required"})
                code, obj, sid = app.login(body)
                ck = f"sid={sid}; HttpOnly; SameSite=Strict; Path=/; Max-Age={app.c['web']['session_ttl_s']}" if sid else None
                return self._send(code, obj, cookie=ck)
            sess, sid = self._sess()
            if not sess:
                return self._send(401, {"error": "login required"})
            if not secrets.compare_digest(self.headers.get("X-CSRF-Token", ""), sess["csrf"]):
                return self._send(403, {"error": "csrf"})
            if u.path == "/api/logout":
                app.sessions.drop(sid)
                return self._send(200, {"ok": True}, cookie="sid=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
            if u.path == "/api/plan":
                if not D.decide({"user": sess["user"], "role": sess["role"], "via": "gui"}, "plan", (body or {}).get("repo")):
                    return self._send(403, {"error": "release-manager role required"})
                code, obj = app.plan(sess, body or {})
                return self._send(code, obj)
            if u.path in ("/api/intake/chat", "/api/intake/confirm"):
                if not D.decide({"user": sess["user"], "role": sess["role"], "via": "gui"}, "intake.submit", u.path):
                    return self._send(403, {"error": "intake.submit role required"})
                code, obj = (app.intake_chat if u.path.endswith("chat") else app.intake_confirm)(sess, body or {})
                return self._send(code, obj)
            if u.path.startswith("/api/intake/config/repos/") and u.path.endswith("/state"):
                if not D.decide({"user": sess["user"], "role": sess["role"], "via": "gui"}, "intake.config.write", u.path):
                    return self._send(403, {"error": "owner role required"})
                code, obj = app.intake_config_api().handle("POST", u.path, actor=sess["user"], role=sess["role"], csrf_valid=True, payload=body or {})
                return self._send(code, obj)
            if u.path.startswith("/api/intake/config/repos/") and u.path.endswith("/dry-run"):
                if not D.decide({"user": sess["user"], "role": sess["role"], "via": "gui"}, "intake.config.read", u.path):
                    return self._send(403, {"error": "forbidden"})
                slug = u.path[len("/api/intake/config/repos/") : -len("/dry-run")].strip("/")
                cfg_rec = app.intake_config_api()._store.get(slug)
                if cfg_rec is None:
                    return self._send(404, {"code": "not_found"})
                from .intake.adapters.github import GitHubSource
                return self._send(200, GitHubSource().dry_run_repo(cfg_rec))
            return self._send(404, {"error": "not found"})

        def do_PUT(self):
            u = urllib.parse.urlparse(self.path); body = self._body()
            sess, _ = self._sess()
            if not sess:
                return self._send(401, {"error": "login required"})
            if not secrets.compare_digest(self.headers.get("X-CSRF-Token", ""), sess["csrf"]):
                return self._send(403, {"error": "csrf"})
            if u.path.startswith("/api/intake/config/repos/"):
                if not D.decide({"user": sess["user"], "role": sess["role"], "via": "gui"}, "intake.config.write", u.path):
                    return self._send(403, {"error": "owner role required"})
                code, obj = app.intake_config_api().handle("PUT", u.path, actor=sess["user"], role=sess["role"], csrf_valid=True, payload=body or {})
                return self._send(code, obj)
            return self._send(404, {"error": "not found"})
    return H


def make_server(c, users=None, store=None, lanes=None, port=None, intake=None, arena_snapshot=None, intake_config_store=None):
    if users is None:
        users = A.Users(A.load_users(c["auth"]["keychain_service"]))
    app = App(c, users, store if store is not None else E.store(c), lanes or temporal_lanes, intake=intake, arena_snapshot=arena_snapshot, intake_config_store=intake_config_store)
    srv = ThreadingHTTPServer((c["web"]["host"], c["web"]["port"] if port is None else port), handler(app))
    srv.daemon_threads = True
    return srv


def main():
    c = C.cfg(); srv = make_server(c)
    print(f"Chief Arena on http://{c['web']['host']}:{srv.server_address[1]}/", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
