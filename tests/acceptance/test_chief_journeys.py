"""Gherkin journeys for chief self-onboarding and pull-based live dispatch (Ali, 9 Dec 2026 15:34 + 15:35 Dubai).

The .feature file is parsed with the official Gherkin parser and every step must match a definition below (an unmatched
step FAILS). Each scenario runs the PRODUCTION CardWorkflow and the production live activities (chief_select,
chief_health, dispatch_live, requeue) in an in-process worker on a throwaway queue of the ISOLATED ACCEPTANCE Temporal
(127.0.0.1:7243; the live server is never connected to). The registry lives in tmp, Kaneo is a recording fake transport
behind the real allowlisted client, the clock of the registry is controlled by the test."""
import asyncio, concurrent.futures, json, pathlib, re, sys, threading, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio import activity
from temporalio.worker import Worker
from orchestrator import acctemporal as AT, activities as A, config as C, kaneo_assign as KA, worker as W
from orchestrator.chiefs import gateway as G, registry as R, tokens as T

FEATURE = pathlib.Path(__file__).parent / "features" / "chief_onboarding.feature"
CFG0 = C.load(env={})
DEN_PID, DEN_USER = "rnfye6azt9632o7r1ehm8157", "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw"


@activity.defn(name="kaneo_card")
def s_kaneo(card_key):
    return {"id": "t-" + card_key.lower(), "key": card_key, "title": "journey card", "status": "to-do", "description": ""}


@activity.defn(name="render_spec")
def s_spec(card, intention):
    return {"dir": "/tmp/none", "files": [], "kpis": []}


@activity.defn(name="escalate")
def s_esc(chief, key, reason):
    return A.escalate(chief, key, reason)


class Clock:
    t = 10_000.0

    def __call__(self):
        return self.t


class Kaneo:
    def __init__(self):
        self.calls = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET":
            tid = path.rsplit("/", 1)[1]
            return 200, {"id": tid, "projectId": DEN_PID, "number": int(re.sub(r"\D", "", tid) or 0), "assigneeId": None}
        return 200, {"ok": True}


def scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text()))
    return [pytest.param(ch["scenario"], id=ch["scenario"]["name"]) for ch in doc["feature"]["children"] if ch.get("scenario")]


@pytest.fixture(scope="module")
def acc():
    with AT.session_lock(CFG0):
        started = AT.ensure(CFG0)
        yield
        if started:
            AT.down(CFG0)


class World:
    def __init__(self, tmp):
        self.tmp, self.clk, self.kaneo, self.audit = tmp, Clock(), Kaneo(), []
        self.ttl = 60
        self.reg = R.ChiefRegistry(tmp / "chiefs", ttl_s=self.ttl, clock=self.clk)
        c = json.loads(json.dumps(CFG0))
        c["kaneo"]["writes_enabled"], c["intake"]["dry_run"] = True, False
        c["kaneo"]["audit_file"] = str(tmp / "kaneo-audit.jsonl")
        self.c = c
        self.var = tmp / "var"
        self.old_var = A.VAR
        A.VAR = self.var
        A.configure_live(registry=self.reg, kaneo=KA.KaneoClient(c, transport=self.kaneo), cfg=c)
        toks = {}
        for cid, fam in (("den-chief", "DEN"), ("con-chief", "CON")):
            tok, e = T.mint(cid, fam, ["chief.self"])
            toks[cid] = (tok, e)
        self.tokens = G.TokenRegistry({"chiefs": {k: v for _, e in toks.values() for k, v in e.items()}})
        self.ident = {cid: self.tokens.authenticate(t) for cid, (t, _) in toks.items()}
        self.signals = []
        self.gw = G.ChiefGateway(c, self.reg, signal=self.signal, audit=lambda **kw: self.audit.append(kw))
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.queue = f"chief-acc-{uuid.uuid4().hex[:8]}"
        self.handle, self.last = None, None

    def aw(self, coro, timeout=60):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=timeout)

    def boot(self):
        async def up():
            self.client = await AT.connect(CFG0)
            assert AT._t(CFG0)["target"] != CFG0["temporal"]["target"]
            self.ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            acts = [s_kaneo, s_spec, s_esc, A.chief_select, A.chief_health, A.dispatch_live, A.requeue]
            self.worker = Worker(self.client, task_queue=self.queue, workflows=W.WORKFLOWS, activities=acts, activity_executor=self.ex)
            self.wtask = asyncio.ensure_future(self.worker.run())
        self.aw(up())

    def signal(self, wid, kind, payload):
        self.signals.append((wid, kind))

        async def go():
            h = self.client.get_workflow_handle(wid)
            if kind == "complete":
                await h.execute_update("chief_report", payload)
            else:
                await h.signal(kind, payload)
        self.aw(go())
        return {"ok": True}

    def call(self, who, tool, **args):
        self.last = self.gw.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}, self.ident[who])
        return self.last

    def state(self):
        return self.aw(self.handle.query("status"))

    def wait_state(self, st, timeout=30):
        import time
        end = time.time() + timeout
        while time.time() < end:
            s = self.state()
            if s["state"] == st:
                return s
            time.sleep(0.1)
        raise AssertionError(f"card never reached {st!r}: {self.state()}")

    def close(self):
        if self.handle is not None:
            try:
                self.aw(self.handle.signal("abort", "journey over"))
            except Exception:
                pass

        async def down():
            await self.worker.shutdown()
        if getattr(self, "worker", None):
            self.aw(down())
            self.ex.shutdown(wait=False)
        A.configure_live()
        A.VAR = self.old_var
        self.loop.call_soon_threadsafe(self.loop.stop)


STEPS = []


def step(rx):
    def deco(fn):
        STEPS.append((re.compile("^" + rx + "$"), fn)); return fn
    return deco


@step(r"the live dispatch worker runs on the acceptance Temporal")
def _boot(w):
    w.boot()


@step(r'the DEN chief "([^"]+)" registers itself through the chief gateway')
def _register(w, cid):
    r = w.call(cid, "register_chief", chief_id=cid, family="DEN", task_queue="chief-den", capabilities=["tdd", "bdd"],
               kaneo_user=DEN_USER, identity_ref="keychain:chief.den.orch-token")
    assert r["result"]["structuredContent"]["status"] == "live", r


@step(r'a DEN card "([^"]+)" is started for live dispatch')
def _start(w, key):
    w.handle = w.aw(w.client.start_workflow("CardWorkflow", {"chief": "DEN", "card_key": key, "repo": "COPUR/daily-ev-news-agent", "live": True,
                                                             "health_check_s": 1, "requeue_wait_s": 1, "intention": "den-mvp2"},
                                            id=f"card-{key}-{uuid.uuid4().hex[:6]}", task_queue=w.queue))
    w.wait_state("waiting_chief")


@step(r'the chief\'s next_work returns card "([^"]+)"')
def _next(w, key):
    import time
    for _ in range(100):
        r = w.call("den-chief", "next_work", family="DEN")["result"]["structuredContent"]
        if r["work"]:
            break
        time.sleep(0.1)
    assert r["work"]["card_key"] == key and r["work"]["workflow_id"] == w.handle.id
    assert pathlib.Path(r["work"]["orders"]).exists()


@step(r'the Kaneo card "([^"]+)" is assigned to the chief\'s Kaneo user with the orders comment')
def _kaneo(w, key):
    tid = "t-" + key.lower()
    writes = [c for c in w.kaneo.calls if c[0] in ("PUT", "POST")]
    assert ("PUT", f"/api/task/assignee/{tid}", {"userId": DEN_USER}) in writes
    assert any(c[1] == f"/api/comment/{tid}" and key in c[2]["content"] for c in writes)


@step(r'the heartbeat of "([^"]+)" lapses')
def _lapse(w, cid):
    w.clk.t += w.ttl + 5


@step(r'card "([^"]+)" is requeued with an escalation recorded')
def _requeued(w, key):
    import time
    for _ in range(200):
        if "requeued" in w.state()["steps"]:
            break
        time.sleep(0.1)
    assert "requeued" in w.state()["steps"]
    esc = [json.loads(l) for l in (w.var / "escalations.jsonl").read_text().splitlines()]
    assert any(e["card"] == key and "heartbeat" in e["reason"] for e in esc)
    assert w.reg.work_for("den-chief", key) is None


@step(r'card "([^"]+)" waits in the queue for a healthy chief')
def _queued(w, key):
    w.wait_state("queued")


@step(r'"([^"]+)" heartbeats again')
def _hb(w, cid):
    r = w.call(cid, "heartbeat", chief_id=cid)
    assert r["result"]["structuredContent"]["healthy"] is True
    w.wait_state("waiting_chief")


@step(r'the chief completes "([^"]+)" with a note and no pull request')
def _complete(w, key):
    r = w.call("den-chief", "complete_work", card_key=key, note="analysis only, nothing to merge")
    assert r["result"]["isError"] is False, r


@step(r'card "([^"]+)" ends as "([^"]+)" without a merge')
def _end(w, key, st):
    res = w.aw(w.handle.result())
    assert res["state"] == st and not any(s["step"] == "merge_execute" for s in res["steps"])
    w.handle = None


@step(r'the CON chief tries to heartbeat as "([^"]+)"')
def _con(w, cid):
    w.call("con-chief", "heartbeat", chief_id=cid)


@step(r"the gateway refuses it as forbidden")
def _forbidden(w):
    assert w.last["error"]["code"] == G.FORBIDDEN


@step(r"the refusal is audited")
def _audited(w):
    assert any(a.get("event") == "chief_deny" and a.get("actor") == "chief:con-chief" for a in w.audit)


@pytest.mark.parametrize("sc", scenarios())
def test_chief_journey(acc, tmp_path, sc):
    w = World(tmp_path)
    try:
        for st in sc["steps"]:
            for rx, fn in STEPS:
                m = rx.match(st["text"])
                if m:
                    fn(w, *m.groups()); break
            else:
                raise AssertionError(f"no step definition for: {st['keyword']}{st['text']}")
    finally:
        w.close()
