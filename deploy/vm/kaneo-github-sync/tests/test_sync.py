import copy, io, json, logging, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sync

CFG = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sync_config.json")))
BCFG = next(b for b in CFG["boards"] if b["kaneo_project"] == "XBF")
MARK = CFG["sync_marker"]

def board(items, with_kid=True):
    fields = {"Status": {"id": "FS", "name": "Status", "dataType": "SINGLE_SELECT",
                         "options": [{"id": "o1", "name": "Todo"}, {"id": "o2", "name": "In Progress"}, {"id": "o3", "name": "Done"}]}}
    if with_kid:
        fields["Kaneo ID"] = {"id": "FK", "name": "Kaneo ID", "dataType": "TEXT"}
    return {"id": "P3", "number": 3, "title": "EA", "fields": fields, "items": items}

def issue(n, status="Todo", kid=None):
    f = {"Status": status}
    if kid: f["Kaneo ID"] = kid
    return {"id": "I%d" % n, "type": "ISSUE", "archived": False, "kind": "Issue", "content_id": None, "title": "issue %d" % n,
            "body": "", "number": n, "repo": "AgentiveArchitectureFW_v3", "state": "OPEN", "fields": f}

def draft(key, title, status="Todo", body=None, archived=False, kid=True):
    f = {"Status": status}
    if kid: f["Kaneo ID"] = key
    return {"id": "D" + key, "type": "DRAFT_ISSUE", "archived": archived, "kind": "DraftIssue", "content_id": "C" + key,
            "title": title, "body": body if body is not None else "x\n" + MARK, "number": None, "repo": None, "state": None, "fields": f}

def card(n, title, status="to-do", desc=""):
    return {"id": "t%d" % n, "number": n, "title": title, "status": status, "priority": "medium", "description": desc}

def test_status_mapping():
    sm = CFG["status_map"]
    assert sm["to-do"] == "Todo" and sm["planned"] == "Todo"
    assert sm["in-progress"] == "In Progress" and sm["in-review"] == "In Progress"
    assert sm["done"] == "Done"

def test_bound_issue_gets_status_and_kaneo_id():
    tasks = [card(19, "[reconcile] GitHub issue #1 open", "done", "https://github.com/X/AgentiveArchitectureFW_v3/issues/1")]
    acts, gaps = sync.plan_board(CFG, BCFG, board([issue(1)]), tasks)
    assert acts == [{"op": "update_fields", "item": "I1", "label": "Issue #1", "changes": {"Status": "Done", "Kaneo ID": "XBF-19"}}]
    assert gaps["board_items_without_card"] == []

def test_unbound_card_added_as_draft():
    acts, _ = sync.plan_board(CFG, BCFG, board([]), [card(5, "[CI] fix", "in-review")])
    assert len(acts) == 1 and acts[0]["op"] == "add_draft"
    assert acts[0]["title"] == "[XBF-5] [CI] fix"
    assert acts[0]["status"] == "In Progress"
    assert MARK in acts[0]["body"] and "Kaneo card: XBF-5" in acts[0]["body"]

def test_idempotent_when_in_sync():
    tasks = [card(19, "r", "to-do", "AgentiveArchitectureFW_v3/issues/1"), card(5, "[CI] fix")]
    items = [issue(1, "Todo", "XBF-19"), draft("XBF-5", "[XBF-5] [CI] fix")]
    acts, _ = sync.plan_board(CFG, BCFG, board(items), tasks)
    assert acts == []

def test_draft_updated_on_status_change():
    acts, _ = sync.plan_board(CFG, BCFG, board([draft("XBF-5", "[XBF-5] [CI] fix")]), [card(5, "[CI] fix", "done")])
    assert acts[0]["op"] == "update_draft" and acts[0]["changes"] == {"Status": "Done"}

def test_missing_sync_draft_archived_but_foreign_only_listed():
    items = [draft("XBF-9", "[XBF-9] gone"), draft("XBF-8", "[XBF-8] manual", body="hand made"), issue(7)]
    acts, gaps = sync.plan_board(CFG, BCFG, board(items), [])
    assert [a["op"] for a in acts] == ["archive"]
    assert acts[0]["item"] == "DXBF-9"
    listed = [g["item"] for g in gaps["board_items_without_card"]]
    assert any("manual" in x for x in listed) and any("#7" in x for x in listed)

def test_archived_kaneo_card_archives_sync_draft():
    acts, _ = sync.plan_board(CFG, BCFG, board([draft("XBF-4", "[XBF-4] a")]), [card(4, "a", "archived")])
    assert acts[0]["op"] == "archive" and acts[0]["reason"] == "card archived in Kaneo"

def test_never_deletes():
    src = open(sync.__file__).read()
    assert "deleteProjectV2Item" not in src and "deleteProjectV2" not in src

def test_multiple_cards_one_issue_aggregate():
    tasks = [card(6, "a", "done", "AgentiveArchitectureFW_v3/issues/1"), card(7, "b", "to-do", "AgentiveArchitectureFW_v3/issues/1")]
    acts, _ = sync.plan_board(CFG, BCFG, board([issue(1)]), tasks)
    assert acts[0]["changes"]["Kaneo ID"] == "XBF-6, XBF-7"
    assert acts[0]["changes"]["Status"] == "In Progress"

def test_anonymize_paths_names_locations():
    s = sync.anonymize(("see /home/a" + ("lic" + "opur.guest/agent-work/x and /etc/agent-host/token.env and ~/foo/bar; A") + ("li Ç" + "opur in D") + "ubai and I" + "stanbul, UAE"))
    assert "/home" not in s and "/etc" not in s and "~/" not in s
    assert ("Ç" + "opur") not in s and ("A" + "li") not in s
    assert ("D" + "ubai") not in s and ("I" + "stanbul") not in s and "UAE" not in s
    assert "[path]" in s and "[location]" in s

def test_anonymize_keeps_normal_words():
    assert sync.anonymize("Alias alignment of quality") == "Alias alignment of quality"
    assert sync.anonymize("https://github.com/a/b/issues/1") == "https://github.com/a/b/issues/1"

def test_logger_redacts_by_default():
    sync.setup_logging()
    stream = io.StringIO()
    sync.log.handlers[0].setStream(stream)
    sync.log.info(("wrote /opt/agent-host/kaneo-github-sync/reports for A" + "li"))
    out = stream.getvalue()
    assert "/opt" not in out and ("A" + "li") not in out and "[path]" in out

def test_titles_masked_for_github():
    t = sync.draft_title("OPF-25", ("[OF] D" + "ubai rollout"))
    assert ("D" + "ubai") not in t and t.startswith("[OPF-25]")

class FakeKaneo:
    def tasks(self, pid): return [card(5, "x")]
    def projects(self): return [{"workspace": "agentive-ea", "slug": "XBF", "name": "X"}, {"workspace": "w", "slug": "DEN", "name": "D"}]

def test_dry_run_makes_no_writes(monkeypatch, tmp_path):
    calls = []
    class FakeGH:
        def gql(self, q, v=None):
            calls.append(q)
            assert "mutation" not in q
            return {"viewer": {"projectV2": {"id": "P", "number": v["n"], "title": "B",
                "fields": {"nodes": [{"id": "FS", "name": "Status", "dataType": "SINGLE_SELECT", "options": [{"id": "o1", "name": "Todo"}]}]},
                "items": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}
    cfg = copy.deepcopy(CFG); cfg["boards"] = [b for b in cfg["boards"] if b["kaneo_project"] in ("OPF", "XBF")]
    rp = tmp_path / "r.json"
    r = sync.run(False, cfg, FakeKaneo(), FakeGH(), str(rp))
    assert r["mode"] == "dry-run" and r["boards"][0]["planned"]["add"] == 1
    assert r["kaneo_projects_without_board"] == ["w/DEN (D)"]
    assert rp.exists()



# ---- follow-up: one board per Kaneo project (owner decision 12:34) ----
import ensure_boards

PROJECTS = [
    {"workspace": "agentive-ea", "slug": "OPF", "name": "OPF Agentive Open Finance Platform", "id": "p-opf"},
    {"workspace": "daily-news-intelligence", "slug": "DEN", "name": "Daily EV News", "id": "p-den"},
    {"workspace": "daily-news-intelligence", "slug": "DEC", "name": "Tribe decisions", "id": "p-dec1"},
    {"workspace": "ev-pnc-tribe", "slug": "DEC", "name": "Tribe decisions", "id": "p-dec2"},
    {"workspace": "copur-portfolio-ea", "slug": "PRT", "name": "COPUR Portfolio", "id": "p-prt"},
]

class FakeBoardsGH:
    def __init__(self, boards):
        self.boards = boards
        self.next = max([b["number"] for b in boards] + [0]) + 1
        self.created = []
        self.made_public = []
    def gql(self, q, v=None):
        if "createProjectV2(" in q:
            n = self.next; self.next += 1
            self.boards.append({"id": "P%d" % n, "number": n, "title": v["t"], "closed": False})
            self.created.append(v["t"])
            return {"createProjectV2": {"projectV2": {"id": "P%d" % n, "number": n, "title": v["t"]}}}
        if "updateProjectV2(" in q:
            # visibility change on a newly created board (owner decision 14:59: boards public)
            assert "public:true" in q.replace(" ", "") and "public:false" not in q.replace(" ", "")
            self.made_public.append(v["p"])
            return {"updateProjectV2": {"projectV2": {"id": v["p"], "public": True}}}
        assert "mutation" not in q
        return {"viewer": {"id": "U", "projectsV2": {"nodes": list(self.boards)}}}

def _cfg():
    c = copy.deepcopy(CFG)
    c["boards"] = [b for b in c["boards"] if b["kaneo_project"] == "OPF"]
    return c

def test_board_titles_neutral_and_disambiguated():
    t = {p["id"]: ensure_boards.board_title(p, PROJECTS) for p in PROJECTS}
    assert t["p-den"] == "DEN Daily EV News Delivery"
    assert t["p-dec1"] == "DEC Tribe decisions (Daily News Intelligence) Delivery"
    assert t["p-dec2"] == "DEC Tribe decisions (EV PnC Tribe) Delivery"
    assert t["p-prt"] == "PRT Portfolio Delivery"
    assert len(set(t.values())) == len(t)
    for v in t.values():
        assert "COPUR" not in v and sync.anonymize(v) == v

def test_ensure_boards_dry_run_creates_nothing():
    gh = FakeBoardsGH([{"id": "P2", "number": 2, "title": "OPF Agentive Platform V4 Delivery", "closed": False}])
    plan, new_cfg = ensure_boards.ensure(False, _cfg(), gh, PROJECTS)
    assert gh.created == []
    assert sum(x["action"] == "would-create" for x in plan) == 4
    assert len(new_cfg) == 1

def test_ensure_boards_apply_then_rerun_is_idempotent():
    gh = FakeBoardsGH([{"id": "P2", "number": 2, "title": "OPF Agentive Platform V4 Delivery", "closed": False}])
    plan, new_cfg = ensure_boards.ensure(True, _cfg(), gh, PROJECTS)
    assert len(gh.created) == 4 and len(new_cfg) == 5
    assert len(gh.made_public) == 4  # every newly created board is made public
    cfg2 = _cfg(); cfg2["boards"] = new_cfg
    plan2, new_cfg2 = ensure_boards.ensure(True, cfg2, gh, PROJECTS)
    assert len(gh.created) == 4
    assert all(x["action"] == "already-mapped" for x in plan2)
    assert len(new_cfg2) == 5

def test_ensure_boards_reuses_board_with_same_title():
    gh = FakeBoardsGH([{"id": "P2", "number": 2, "title": "OPF Agentive Platform V4 Delivery", "closed": False},
                       {"id": "P9", "number": 9, "title": "DEN Daily EV News Delivery", "closed": False}])
    plan, new_cfg = ensure_boards.ensure(True, _cfg(), gh, PROJECTS)
    den = next(x for x in plan if x["kaneo"].endswith("/DEN"))
    assert den["action"] == "reuse-existing" and den["board"] == 9
    assert "DEN Daily EV News Delivery" not in gh.created

def test_db_fallback_on_api_404(monkeypatch):
    k = sync.Kaneo("http://127.0.0.1:1/api", "x")
    def boom(pid): raise RuntimeError("kaneo GET failed: HTTP 404")
    monkeypatch.setattr(k, "_tasks_api", boom)
    monkeypatch.setattr(sync, "kaneo_db_tasks", lambda pid: [{"id": "a", "number": 1, "title": "t", "status": "to-do"}])
    assert len(k.tasks("pid")) == 1

def test_new_board_config_has_no_issue_binding():
    cfg = sync.load_config()
    for b in cfg["boards"]:
        if b["kaneo_project"] not in ("OPF", "XBF"):
            assert b["issue_repo"] == "__none__"
    keys = [(b["kaneo_workspace"], b["kaneo_project"]) for b in cfg["boards"]]
    assert len(keys) == len(set(keys))

