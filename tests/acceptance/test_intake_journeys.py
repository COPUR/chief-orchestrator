"""Gherkin journeys for multi-source intake (kaneo, jira, figma, chat, mcp), executed end to end.

The .feature files under tests/acceptance/features/ are parsed with the official Gherkin parser; every step must match a
step definition below (an unmatched step FAILS, nothing is skipped). Each scenario runs an in-process intake worker
(intake.worker.build_worker, the production builder) on a throwaway `intake-acc-*` queue of the ISOLATED ACCEPTANCE
Temporal (acctemporal, 127.0.0.1:7243). The live Temporal is never connected to. Jira and Figma are local fake servers
serving documented-shape fixtures; Kaneo reads go through an injected read-only runner. Phase 0: dry run throughout."""
import asyncio, json, pathlib, re, sys, threading, urllib.error, urllib.request, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
import intakefx as F
from orchestrator import acctemporal as AT, auth as A, config as C, web as W
from orchestrator.intake import activities as IA, chat as CH, core as IC, model as M, ports, service as SV, server as SR, tokens as T

FEATURES = pathlib.Path(__file__).parent / "features"
CFG0 = C.load(env={})
FK = F.FIGMA_FILE
KANEO_READY = ("Invoice list\n```gherkin\n" + F.GHERKIN + "```\nKPI: coverage >= 85\n")

ATTACH = b"Feature: Export\n  Scenario: csv export\n    Given 3 invoices\n    When I export\n    Then a CSV with 3 rows is downloaded\n"


def jira_routes():
    return {("POST", "/rest/api/3/search/jql"): (200, F.fixture("jira_search.json")),
            ("GET", "/rest/api/3/attachment/content/20001"): (200, ATTACH),
            ("POST", "/rest/api/3/issue/"): (200, {"id": "c-1"}),
            ("GET", "/rest/api/3/issue/"): (200, {"transitions": [{"id": "31", "name": "In Progress"}]})}


def figma_routes():
    return {("GET", f"/v1/files/{FK}/comments"): (200, F.fixture("figma_comments.json")),
            ("GET", f"/v1/files/{FK}/versions"): (200, F.fixture("figma_versions.json")),
            ("GET", f"/v1/images/{FK}"): (200, F.fixture("figma_images.json")),
            ("GET", f"/v1/files/{FK}"): (200, F.fixture("figma_file.json")),
            ("POST", f"/v1/files/{FK}/comments"): (200, {"id": "c-77"})}


def scenarios():
    out = []
    for f in sorted(FEATURES.glob("intake_*.feature")):
        doc = Parser().parse(TokenScanner(f.read_text()))
        feat = doc["feature"]
        for ch in feat["children"]:
            sc = ch.get("scenario")
            if sc:
                out.append(pytest.param(f.stem, sc, id=f"{f.stem}::{sc['name']}"))
    return out


@pytest.fixture(scope="module")
def acc():
    with AT.session_lock(CFG0):
        started = AT.ensure(CFG0)
        yield
        if started:
            AT.down(CFG0)


class World:
    def __init__(self, tmp_path):
        self.tmp, self.servers, self.kaneo_rows, self.kaneo_cmds = tmp_path, [], [], []
        self.loop, self.worker, self.ex, self.http, self.web = None, None, None, None, None
        self.queue = f"intake-acc-{uuid.uuid4().hex[:8]}"
        self.overlay = {"intake": {"queue": self.queue, "sources": {}, "sinks": {}}}
        self.last, self.chat, self.cookie, self.csrf, self.session = None, None, None, None, None

    # ---------- infrastructure
    def run_kaneo(self, cmd, **kw):
        self.kaneo_cmds.append(cmd)
        import types
        return types.SimpleNamespace(returncode=0, stdout="".join("\x1f".join(r) + "\x1e" for r in self.kaneo_rows), stderr="")

    def boot(self):
        """Config + context + adapters + worker; done lazily at the first When, after every Given has shaped the overlay."""
        if self.loop:
            return
        if any(s == "jira" for s, _ in self.servers):
            jira_srv = dict(self.servers)["jira"]
            self.c = F.jira_cfg(self.tmp, **F.merge(self.overlay, {"intake": {"sinks": {"report-jira": {"enabled": False}}}}))
            base = jira_srv.url
        elif any(s == "figma" for s, _ in self.servers):
            self.c = F.figma_cfg(self.tmp, **F.merge(self.overlay, {"intake": {"sinks": {"report-figma": {"enabled": False}}}}))
            base = dict(self.servers)["figma"].url
        else:
            self.c, base = F.make_cfg(self.tmp, self.overlay), None
        self.ctx = F.make_ctx(self.tmp, self.c, run=self.run_kaneo, base_override=base)
        assert self.c["intake"]["dry_run"] is True                    # Phase 0
        IA.configure(self.ctx, ports.build(self.ctx))
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

        async def up():
            self.client = await AT.connect(CFG0)
            assert AT._t(CFG0)["target"] != CFG0["temporal"]["target"]
            self.worker, self.ex = __import__("orchestrator.intake.worker", fromlist=["x"]).build_worker(self.client, self.c, queue=self.queue)
            self.wtask = asyncio.ensure_future(self.worker.run())
        self.aw(up())

    def aw(self, coro, timeout=120):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=timeout)

    def starter(self):
        return IC.TemporalStarter(self.c, connect=lambda: AT.connect(CFG0))

    def close(self):
        if self.loop:
            async def down():
                await self.worker.shutdown()
            try:
                self.aw(down(), timeout=60)
            finally:
                self.ex.shutdown(wait=False)
                self.loop.call_soon_threadsafe(self.loop.stop)
        for _, s in self.servers:
            s.close()
        for s in (self.http, self.web):
            if s:
                s.shutdown(); s.server_close()
        IA.configure()

    # ---------- lookups
    def rec(self, source, sid):
        return self.ctx.store.get(M.WorkItem(source, sid, title="x").id)

    def wait_status(self, wid, status, workflow_id=None, timeout=60):
        import time
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            r = self.ctx.store.get(wid)
            if r["status"] == status:
                return r
            time.sleep(0.5)
        info = None
        if workflow_id:
            async def d():
                h = self.client.get_workflow_handle(workflow_id)
                return str((await h.describe()).status)
            info = self.aw(d())
        raise AssertionError(f"{wid} never reached {status}: {self.ctx.store.get(wid)['status']} (workflow {workflow_id}: {info})")

    def web_call(self, method, path, body=None, csrf=True):
        h = {"Content-Type": "application/json"}
        if self.cookie:
            h["Cookie"] = self.cookie
        if csrf and self.csrf:
            h["X-CSRF-Token"] = self.csrf
        req = urllib.request.Request(self.web_url + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                ck = r.headers.get("Set-Cookie")
                if ck:
                    self.cookie = ck.split(";")[0]
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def mcp(self, token, method, params=None):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
        h = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
        try:
            with urllib.request.urlopen(urllib.request.Request(self.http_url + "/mcp", data=body, method="POST", headers=h), timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())


STEPS = []


def step(pattern):
    def deco(fn):
        STEPS.append((re.compile("^" + pattern + "$"), fn))
        return fn
    return deco


# ---------- Given
@step(r"the intake worker runs on the acceptance Temporal")
def g_worker(w, ds):
    w.wants_worker = True


@step(r'a Kaneo card "([A-Z]+)-(\d+)" whose description has Gherkin acceptance and KPIs')
def g_kaneo_ready(w, ds, proj, n):
    w.overlay["intake"]["sources"]["kaneo"] = {"enabled": True, "projects": [proj]}
    w.kaneo_rows.append([f"t{n}", n, "Invoice list", "to-do", KANEO_READY, proj])


@step(r'a Kaneo card "([A-Z]+)-(\d+)" without acceptance or KPIs')
def g_kaneo_thin(w, ds, proj, n):
    w.overlay["intake"]["sources"]["kaneo"] = {"enabled": True, "projects": [proj]}
    w.kaneo_rows.append([f"t{n}", n, "Make it nicer", "to-do", "please make it nicer\nsecond line", proj])


@step(r'a fake Jira site serving issues "([^"]+)"')
def g_jira(w, ds, keys):
    data = F.fixture("jira_search.json")
    assert sorted(i["key"] for i in data["issues"]) == sorted(k.strip() for k in keys.split(","))
    w.servers.append(("jira", F.FakeServer(jira_routes())))
    w.overlay["intake"]["sinks"]["jira-status"] = {"enabled": True}


@step(r"a fake Figma file with a tagged comment and a Ready for dev frame")
def g_figma(w, ds):
    w.servers.append(("figma", F.FakeServer(figma_routes())))


@step(r'(release manager|viewer) "(\w+)" is signed in to the web GUI')
def g_web(w, ds, role, user):
    w.boot()
    if not w.web:
        users = A.Users({"rm": {"hash": A.hash_password("pw-rm", iterations=1000), "role": "release-manager"},
                         "vic": {"hash": A.hash_password("pw-v", iterations=1000), "role": "viewer"}})
        svc = IC.IntakeService(w.c, w.ctx.store, starter=w.starter())
        w.web = W.make_server(w.c, users=users, store=type("S", (), {"read": lambda self, r: []})(), lanes=lambda cfg: {}, port=0,
                              intake=(svc, CH.ChatSessions(svc)))
        threading.Thread(target=w.web.serve_forever, daemon=True).start()
        w.web_url = f"http://127.0.0.1:{w.web.server_address[1]}"
    w.cookie = w.csrf = w.session = None
    code, j = w.web_call("POST", "/api/login", {"user": user, "password": {"rm": "pw-rm", "vic": "pw-v"}[user]})
    assert code == 200
    w.csrf = j["csrf"]


@step(r'an MCP agent "([\w-]+)" holding roles "([^"]+)"')
def g_mcp(w, ds, agent, roles):
    w.tokens = getattr(w, "tokens", {})
    w.entries = getattr(w, "entries", {})
    tok, entry = T.mint(agent, roles.split(","))
    w.tokens[agent] = tok; w.entries.update(entry)
    F.put_secret(w.tmp, "chief.orch.intake-mcp-tokens", json.dumps({"agents": w.entries}))
    w.boot()
    if w.http:
        w.http.shutdown(); w.http.server_close()
    app = SV.build_http(w.c, w.ctx, starter=w.starter())
    w.http = SR.make_server(w.c, app, port=0)
    threading.Thread(target=w.http.serve_forever, daemon=True).start()
    w.http_url = f"http://127.0.0.1:{w.http.server_address[1]}"


# ---------- When
@step(r'the "(\w+)" source is polled')
def w_poll(w, ds, source):
    w.boot()
    w.last = w.aw(w.client.execute_workflow("IntakePollWorkflow", {"source": source}, id=f"intake-poll-acc-{uuid.uuid4().hex[:8]}",
                                            task_queue=w.queue))


@step(r'"(\w+)" says:')
def w_says(w, ds, user):
    body = {"message": ds}
    if w.session:
        body["session"] = w.session
    w.code, w.last = w.web_call("POST", "/api/intake/chat", body)
    if w.code == 200:
        w.session = w.last["session"]


@step(r'"(\w+)" says the standard Gherkin acceptance')
def w_says_gherkin(w, ds, user):
    w_says(w, F.GHERKIN + ("" if w.session else "title: Invoice CSV export\nfamily: DEN\n"), user)


@step(r'"(\w+)" confirms the draft')
def w_confirm(w, ds, user):
    w.code, w.last = w.web_call("POST", "/api/intake/confirm", {"session": w.session, "confirm": True})
    assert w.code == 200, w.last


@step(r'"(\w+)" submits the draft without confirming')
def w_noconfirm(w, ds, user):
    w.code, w.last = w.web_call("POST", "/api/intake/confirm", {"session": w.session})


@step(r'"([\w-]+)" calls "submit_work_item" for a complete item "([\w-]+)"')
def w_mcp_submit(w, ds, agent, sid):
    w.code, w.last = w.mcp(w.tokens[agent], "tools/call", {"name": "submit_work_item", "arguments": {
        "source_id": sid, "title": "Agent request", "family": "DEN", "acceptance": F.GHERKIN, "kpis": F.KPIS}})


@step(r'an agent without a token calls "(\w+)"')
def w_mcp_anon(w, ds, tool):
    w.code, w.last = w.mcp(None, "tools/call", {"name": tool, "arguments": {}})


# ---------- Then
@step(r'work item "([^"]+)" from "(\w+)" is "(\w+)"')
def t_status(w, ds, sid, source, status):
    assert w.rec(source, sid)["status"] == status


@step(r'work item "([^"]+)" from "(\w+)" was never handed off')
def t_no_handoff(w, ds, sid, source):
    r = w.rec(source, sid)
    assert "handoff" not in r and r["status"] != "handed_off"


@step(r'work item "([^"]+)" from "(\w+)" was handed off exactly once')
def t_once(w, ds, sid, source):
    wid = w.rec(source, sid)["item"]["id"]
    ev = [json.loads(l) for l in (pathlib.Path(w.ctx.store.root) / "audit.jsonl").read_text().splitlines()]
    assert sum(1 for e in ev if e.get("event") == "handoff" and e.get("id") == wid) == 1


@step(r'the hand-off for "([^"]+)" from "(\w+)" targets queue "([\w-]+)" as a recorded dry run')
def t_handoff(w, ds, sid, source, q):
    ho = w.rec(source, sid)["handoff"]
    assert ho["target_queue"] == q and ho["action"] == "would_start_card_workflow" and ho["dry_run"] is True


@step(r'the "([\w-]+)" write-back for "([^"]+)" from "(\w+)" is "(\w+)"')
def t_sink(w, ds, sink, sid, source, action):
    sinks = w.rec(source, sid).get("sinks") or []
    assert any(s.get("sink") == sink and s.get("action") == action for s in sinks), sinks


@step(r"no Kaneo write was attempted")
def t_no_kaneo_write(w, ds):
    assert w.kaneo_cmds and all("default_transaction_read_only=on" in " ".join(c) and c[-1].lower().startswith("select") for c in w.kaneo_cmds)


@step(r'nothing was written to the fake "(\w+)" site')
def t_no_writes(w, ds, source):
    srv = dict(w.servers)[source]
    writes = [(m, p) for m, p in srv.methods() if m in ("PUT", "DELETE", "PATCH") or (m == "POST" and not p.endswith("/search/jql"))]
    assert srv.calls and writes == []


@step(r'work item "([^"]+)" from "(\w+)" carries a design reference with an image export URL')
def t_design(w, ds, sid, source):
    ref = w.rec(source, sid)["item"]["design_refs"][0]
    assert ref["file_key"] == FK and ref["image_url"].startswith("https://") and not list(w.tmp.rglob("*.png"))


@step(r'the assistant asks for "(\w+)"')
def t_asks(w, ds, what):
    assert w.code == 200 and w.last["missing"] == [what] and w.last["reply"]


@step(r"the draft is complete")
def t_complete(w, ds):
    assert w.last["complete"] is True


@step(r'the chat work item reaches "(\w+)"')
def t_chat_done(w, ds, status):
    sub = w.last["submitted"]
    assert sub["workflow_id"] and w.ctx.store.get(sub["id"])["item"]["source"] == "chat"
    w.wait_status(sub["id"], status, sub["workflow_id"])


@step(r"the submission is refused with status (\d+)")
def t_refused(w, ds, code):
    assert w.code == int(code)


@step(r"no chat work item exists")
def t_no_chat(w, ds):
    assert w.ctx.store.list(source="chat") == []


@step(r'the MCP work item "([\w-]+)" reaches "(\w+)"')
def t_mcp_done(w, ds, sid, status):
    assert w.code == 200 and w.last["result"]["isError"] is False, w.last
    sc = w.last["result"]["structuredContent"]
    assert w.ctx.store.get(sc["id"])["item"]["source_id"] == sid
    w.wait_status(sc["id"], status, sc["workflow_id"])


@step(r'"([\w-]+)" sees status "(\w+)" through "get_work_item_status"')
def t_mcp_status(w, ds, agent, status):
    wid = w.last["result"]["structuredContent"]["id"]
    code, r = w.mcp(w.tokens[agent], "tools/call", {"name": "get_work_item_status", "arguments": {"id": wid}})
    assert code == 200 and r["result"]["structuredContent"]["status"] == status


@step(r"the MCP call is refused with JSON-RPC error (-?\d+)")
def t_mcp_rpc_err(w, ds, code):
    assert w.last["error"]["code"] == int(code)


@step(r"the MCP call is refused with HTTP (\d+)")
def t_mcp_http(w, ds, code):
    assert w.code == int(code)


def run_step(w, st):
    text = st["text"]
    ds = (st.get("docString") or {}).get("content")
    for rx, fn in STEPS:
        m = rx.match(text)
        if m:
            return fn(w, ds, *m.groups())
    pytest.fail(f"no step definition for: {st['keyword']}{text}")


def test_every_feature_file_parses_and_has_scenarios():
    names = {p.values[0] for p in scenarios()}
    assert names == {"intake_kaneo", "intake_jira", "intake_figma", "intake_chat", "intake_mcp"}


@pytest.mark.parametrize("feature,scenario", scenarios())
def test_intake_journey(feature, scenario, tmp_path, acc):
    w = World(tmp_path)
    try:
        for st in scenario["steps"]:
            run_step(w, st)
    finally:
        w.close()
