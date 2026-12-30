import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sync

CFG = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sync_config.json")))

def bcfg(ws, slug, **extra):
    b = next(x for x in CFG["boards"] if x["kaneo_workspace"] == ws and x["kaneo_project"] == slug and not x.get("card_filter"))
    b = dict(b)
    b.update(extra)
    return b

def test_prefix_map_sends_merged_sources_to_survivors():
    assert sync.target_board_number(CFG, bcfg("agentive-ea", "XBF")) == 4
    assert sync.target_board_number(CFG, bcfg("agentive-ea", "DOM")) == 4
    assert sync.target_board_number(CFG, bcfg("agentive-ea", "DEC")) == 2
    assert sync.target_board_number(CFG, bcfg("copur-portfolio-ea", "ORCH")) == 27
    assert sync.target_board_number(CFG, bcfg("copur-portfolio-ea", "AOUI")) == 27
    assert sync.target_board_number(CFG, bcfg("daily-news-intelligence", "DNA")) == 16
    assert sync.target_board_number(CFG, bcfg("ev-pnc-tribe", "TEL")) == 21
    assert sync.target_board_number(CFG, bcfg("fintechbankx-banking", "DEC")) == 35
    assert sync.target_board_number(CFG, bcfg("colab-ml-training", "MLT")) == 8
    assert sync.target_board_number(CFG, bcfg("copur-portfolio-ea", "CHAT")) == 9
    assert sync.target_board_number(CFG, bcfg("copur-portfolio-ea", "SMD")) == 38

def test_lp_and_cbdc_card_routes_use_new_boards():
    passes = sync.expand_board_passes(CFG)
    lp = next(b for b in passes if b.get("card_filter") == "LP" and b["kaneo_project"] == "ELMS")
    cb = next(b for b in passes if b.get("card_filter") == "CBDC" and b["kaneo_project"] == "ELMS")
    assert sync.target_board_number(CFG, lp) == 39
    assert sync.target_board_number(CFG, cb) == 40
    assert CFG["card_board_map"] == {"LP": 39, "CBDC": 40}

def test_card_route_classifies_lp_and_cbdc_and_leaves_approvals():
    assert sync.card_route({"title": "[ELMS-80] LP-SEC [LEND][LP] Security"}) == "LP"
    assert sync.card_route({"title": "ci(ELMS-21): add Java 21", "description": "repo LoanPayment_POC"}) is None
    assert sync.card_route({"title": "[ELMS-21] [REPO] LoanPayment_POC"}) == "LP"
    assert sync.card_route({"title": "[PRT-10] [REPO] orangeTeamPOC"}) == "LP"
    assert sync.card_route({"title": "[ELMS-62] [DDH] Jisr domestic wholesale"}) == "CBDC"
    assert sync.card_route({"title": "feat(cbdc): CB-J1 citizen wallet"}) == "CBDC"
    assert sync.card_route({"title": "[DEC-5] Karar önerisi: Dijital dirhem"}) == "CBDC"
    assert sync.card_route({"title": "[ELMS-95] Approval: Gate B (conditional) for LP-KEYCLOAK"}) is None
    assert sync.card_route({"title": "[ELMS-7] replay cache"}) is None

def test_select_tasks_splits_excluded_routes():
    tasks = [
        {"title": "[ELMS-80] LP-SEC [LP] x", "number": 80},
        {"title": "[ELMS-62] [DDH] y", "number": 62},
        {"title": "[ELMS-7] replay", "number": 7},
    ]
    src = bcfg("fintechbankx-banking", "ELMS")
    kept = sync.select_tasks(src, tasks)
    assert [t["number"] for t in kept] == [7]
    lp = dict(src, card_filter="LP")
    assert [t["number"] for t in sync.select_tasks(lp, tasks)] == [80]

def test_shared_board_does_not_archive_other_prefix_drafts():
    b = bcfg("copur-portfolio-ea", "ORCH")
    board = {"items": [
        {"id": "D1", "title": "[PLT-1] keep", "fields": {"Kaneo ID": "PLT-1"}},
        {"id": "D2", "title": "[ORCH-2] gone", "fields": {"Kaneo ID": "ORCH-2"}},
    ]}
    actions = [
        {"op": "archive", "item": "D1"},
        {"op": "archive", "item": "D2"},
        {"op": "add_draft", "key": "ORCH-3"},
    ]
    kept = sync.scope_archive_actions(b, board, actions)
    assert [a.get("item") or a.get("key") for a in kept] == ["D2", "ORCH-3"]

def test_closed_board_is_skipped_without_writes(monkeypatch):
    calls = []
    class GH:
        pass
    cfg = {
        "kaneo_id_field": "Kaneo ID",
        "sync_marker": "m",
        "status_map": {},
        "skip_statuses": [],
        "prefix_board_map": {"agentive-ea/XBF": 4},
        "boards": [{"project_number": 3, "kaneo_workspace": "agentive-ea", "kaneo_project": "XBF",
                     "kaneo_project_id": "x", "issue_repo": "__none__"}],
    }
    def fetch(gh, number, include_archived=True):
        calls.append(("fetch", number))
        return {"id": "P", "number": number, "title": "ARCH", "closed": True, "fields": {}, "items": []}
    monkeypatch.setattr(sync, "fetch_board", fetch)
    monkeypatch.setattr(sync, "ensure_field", lambda *a, **k: (_ for _ in ()).throw(AssertionError("wrote closed board")))
    class K:
        def tasks(self, pid):
            raise AssertionError("should not read cards for a closed board")
        def projects(self):
            return []
    rep = sync.run(apply=True, cfg=cfg, kaneo=K(), gh=GH())
    assert rep["boards"][0]["skipped"] == "closed board"
    assert calls == [("fetch", 4)]
