"""Kaneo intake goes live (the owner, 9 Dec 2026 15:31, steps B and C), unit level:
- the Kaneo source reads through the Kaneo API (allowlisted GET of the project's cards) instead of SQL when via=api;
- new or changed cards start ONE CardWorkflow per card key (id card-<KEY>); a change to a running card signals it;
- only live families start workflows; dry families are recorded as before;
- Kaneo write-back (status comments, card creation) goes through the widened client when kaneo.writes_enabled."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator import kaneo_assign as KA
from orchestrator.intake import activities as IA, ports, model as M
from orchestrator.intake.adapters import kaneo as KN

DEN_PID = "rnfye6azt9632o7r1ehm8157"
READY = "Card\n```gherkin\n" + F.GHERKIN + "```\nKPI: coverage >= 85\n"


class FakeKaneo:
    def __init__(self, rows=None):
        self.rows, self.comments, self.created = rows or [], [], []

    def list_tasks(self, slug, statuses):
        return [r for r in self.rows if r["status"] in statuses and r["slug"] == slug]

    def comment(self, task_id, body, dry_run=False, card=None):
        self.comments.append((task_id, body, dry_run))
        return {"result": "planned" if dry_run else "commented", "task_id": task_id}

    def create_task(self, slug, title, description, status="to-do", user_id=None, dry_run=False):
        self.created.append((slug, title, dry_run))
        return {"result": "planned" if dry_run else "created", "card": None if dry_run else f"{slug}-501", "task_id": "t-501"}


def live_cfg(tmp_path, **over):
    return F.make_cfg(tmp_path, F.merge({
        "intake": {"dry_run": False, "handoff": {"mode": "start"},
                   "sources": {"kaneo": {"enabled": True, "projects": ["DEN"], "via": "api"}}},
        "kaneo": {"writes_enabled": True}}, over))


@pytest.fixture()
def fake(monkeypatch):
    fk = FakeKaneo([{"id": "t-den-5", "number": 5, "title": "Five", "description": READY, "status": "to-do", "slug": "DEN", "assignee": None},
                    {"id": "t-den-6", "number": 6, "title": "Six", "description": "", "status": "in-progress", "slug": "DEN", "assignee": None}])
    monkeypatch.setattr(KN, "kaneo_client", lambda c: fk)
    monkeypatch.setattr(IA, "kaneo_client", lambda c: fk)
    yield fk
    IA.configure()


def test_kaneo_source_via_api_lists_configured_statuses(tmp_path, fake):
    c = live_cfg(tmp_path)
    ctx = F.make_ctx(tmp_path, c)                                   # run= raises: no SQL subprocess may be used
    src = ports.build(ctx)["sources"]["kaneo"]
    items = src.poll(None).items
    assert [i.source_id for i in items] == ["DEN-5"]
    it = items[0]
    assert it.family == "DEN" and it.metadata["task_id"] == "t-den-5" and it.metadata["card_key"] == "DEN-5" and it.acceptance


def test_kaneo_source_sql_path_stays_the_default(tmp_path):
    c = F.make_cfg(tmp_path, {"intake": {"sources": {"kaneo": {"enabled": True, "projects": ["DEN"], "via": "sql"}}}})
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    ctx = F.make_ctx(tmp_path, c, run=run)
    ports.build(ctx)["sources"]["kaneo"].poll(None)
    assert seen and seen[0][0] == "docker"


def test_kaneo_sink_comments_live_when_writes_enabled(tmp_path, fake):
    c = live_cfg(tmp_path)
    ctx = F.make_ctx(tmp_path, c)
    sink = ports.build(ctx)["sinks"]["kaneo-status"]
    item = {"id": "wi-0000000000000001", "source": "kaneo", "metadata": {"card_key": "DEN-5", "task_id": "t-den-5"}}
    r = ports.emit(sink, {"type": "status", "item": item, "status": "handed_off", "detail": {}}, IA.SYSTEM, False, c)
    assert r["action"] == "commented" and fake.comments[0][0] == "t-den-5" and "handed_off" in fake.comments[0][1]


def test_kaneo_sink_refuses_when_writes_disabled_or_task_unknown(tmp_path, fake):
    c = live_cfg(tmp_path, kaneo={"writes_enabled": False})
    sink = ports.build(F.make_ctx(tmp_path, c))["sinks"]["kaneo-status"]
    item = {"id": "wi-0000000000000001", "source": "kaneo", "metadata": {"card_key": "DEN-5", "task_id": "t-den-5"}}
    with pytest.raises(ports.SinkRefused):
        ports.emit(sink, {"type": "status", "item": item, "status": "x", "detail": {}}, IA.SYSTEM, False, c)
    c2 = live_cfg(tmp_path)
    sink2 = ports.build(F.make_ctx(tmp_path, c2))["sinks"]["kaneo-status"]
    with pytest.raises(ports.SinkRefused):
        ports.emit(sink2, {"type": "status", "item": {"id": "wi-0000000000000002", "source": "kaneo", "metadata": {}}, "status": "x", "detail": {}},
                   IA.SYSTEM, False, c2)
    assert fake.comments == []


def item_for(c, source="kaneo", sid="DEN-5", fam="DEN", desc=READY):
    wi = M.WorkItem(source=source, source_id=sid, title="Five", description=desc, family=fam, kaneo_project="DEN",
                    acceptance=M.extract_gherkin(desc), kpis=M.parse_kpis(desc),
                    metadata={"card_key": sid, "task_id": "t-den-5"} if source == "kaneo" else {})
    return wi.to_dict()


class Starter:
    def __init__(self, exists=False):
        self.calls, self.exists = [], exists

    def __call__(self, wid, queue, inp):
        self.calls.append((wid, queue, inp))
        return "signalled_existing" if self.exists else "started"


def test_start_card_starts_one_workflow_per_card_key_on_the_family_queue(tmp_path, fake):
    c = live_cfg(tmp_path)
    st = Starter()
    IA.configure(F.make_ctx(tmp_path, c), card_starter=st)
    it = item_for(c)
    IA.ctx().store.upsert(it, owner="source:kaneo")
    r = IA.intake_start_card(it, {"card_key": "DEN-5", "action": "linked"})
    assert r["action"] == "started" and r["workflow_id"] == "card-DEN-5" and r["target_queue"] == "chief-den" and r["dry_run"] is False
    wid, q, inp = st.calls[0]
    assert (wid, q) == ("card-DEN-5", "chief-den")
    assert inp["live"] is True and inp["card_key"] == "DEN-5" and inp["chief"] == "DEN" and inp["repo"] == "COPUR/daily-ev-news-agent"
    assert inp["health_check_s"] == c["chiefs"]["health_check_s"] and inp["requeue_wait_s"] == c["chiefs"]["requeue_wait_s"]
    IA.configure(F.make_ctx(tmp_path, c), card_starter=Starter(exists=True))
    IA.ctx().store.upsert(it, owner="source:kaneo")
    assert IA.intake_start_card(it, {"card_key": "DEN-5"})["action"] == "signalled_existing"


def test_start_card_for_a_dry_family_is_only_recorded(tmp_path, fake):
    c = live_cfg(tmp_path, repos=None) if False else live_cfg(tmp_path)
    c["repos"] = [{**r, "live": False} for r in c["repos"]]
    st = Starter()
    IA.configure(F.make_ctx(tmp_path, c), card_starter=st)
    it = item_for(c)
    IA.ctx().store.upsert(it, owner="source:kaneo")
    r = IA.intake_start_card(it, {"card_key": "DEN-5"})
    assert r["action"] == "would_start_card_workflow" and r["dry_run"] is True and st.calls == []


def test_link_card_creates_a_kaneo_card_for_other_sources_when_live(tmp_path, fake):
    c = live_cfg(tmp_path)
    IA.configure(F.make_ctx(tmp_path, c))
    it = item_for(c, source="chat", sid="chat-1")
    IA.ctx().store.upsert(it, owner="local:a" "li")
    r = IA.intake_link_card(it)
    assert r == {"card_key": "DEN-501", "action": "created", "kaneo_project": "DEN", "dry_run": False}
    assert fake.created == [("DEN", "Five", False)]


def test_link_card_stays_recorded_when_writes_are_dry(tmp_path, fake):
    c = live_cfg(tmp_path, intake={"dry_run": True})
    IA.configure(F.make_ctx(tmp_path, c))
    it = item_for(c, source="chat", sid="chat-2")
    IA.ctx().store.upsert(it, owner="local:a" "li")
    assert IA.intake_link_card(it)["action"] == "would_create_card" and fake.created == []


def test_card_starter_uses_temporal_and_signals_an_existing_run():
    import asyncio
    from temporalio.exceptions import WorkflowAlreadyStartedError
    calls = []

    class H:
        async def signal(self, name, arg):
            calls.append(("signal", name, arg))

    class Cl:
        def __init__(self, exists):
            self.exists = exists

        async def start_workflow(self, wf, inp, id, task_queue):
            calls.append(("start", wf, id, task_queue))
            if self.exists:
                raise WorkflowAlreadyStartedError(id, wf)

        def get_workflow_handle(self, wid):
            return H()

    async def conn_new():
        return Cl(False)

    async def conn_old():
        return Cl(True)
    assert IA.CardStarter(conn_new)("card-DEN-5", "chief-den", {"card_key": "DEN-5"}) == "started"
    assert IA.CardStarter(conn_old)("card-DEN-5", "chief-den", {"card_key": "DEN-5"}) == "signalled_existing"
    assert calls[-1][0:2] == ("signal", "card_changed")


def test_live_poll_cap_covers_the_whole_backlog():
    """Live bug 9 Dec 2026: poll.max_items 50 (ordered by card number) hid DEN-107 behind 64 older Backlog cards."""
    from orchestrator import config as C
    live = C.load(env={"CHIEF_PROFILE": "live"})
    assert live["intake"]["poll"]["max_items"] >= 500
    assert C.load(env={})["intake"]["poll"]["max_items"] == 50          # Phase 0 base unchanged


def test_poll_cap_is_validated_by_the_loader():
    from orchestrator import config as C
    base = C.load(env={})
    for bad in (0, 1001, "50"):
        c = json.loads(json.dumps(base))
        c["intake"]["poll"]["max_items"] = bad
        with pytest.raises(C.ConfigError):
            C._validate_intake(c)
