import copy, os, sys
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sync
from test_sync import CFG, BCFG, MARK, board, card, draft, issue

ARCHIVED = "2026-12-30T10:00:00Z"

def archived_draft():
    d = draft("XBF-4", "[XBF-4] old title", status="Done", archived=True)
    d["updated_at"] = ARCHIVED
    return d

def ev(old, new, at):
    return {"task_id": "t4", "old": old, "new": new, "at": at}

def plan(items, tasks, events=()):
    return sync.plan_board(CFG, BCFG, board(items), sync.attach_reopen_history(CFG, tasks, events))[0]

@pytest.mark.parametrize("status,events", [
    ("in-progress", []),
    ("done", []),
    ("in-progress", [ev("done", "in-progress", "2026-12-29T10:00:00Z")]),
    ("in-progress", [ev("done", "in-progress", ARCHIVED)]),
    ("in-progress", [ev("to-do", "in-progress", "2026-12-30T11:00:00Z")]),
    ("done", [ev("done", "in-progress", "2026-12-30T11:00:00Z"),
              ev("in-progress", "done", "2026-12-30T12:00:00Z")]),
])
def test_archived_draft_stays_archived_without_later_reopen(status, events):
    assert plan([archived_draft()], [card(4, "changed title", status)], events) == []

@pytest.mark.parametrize("old", ["done", "rejected", "archived"])
def test_reopen_after_archive_unarchives(old):
    acts = plan([archived_draft()], [card(4, "a", "in-progress")],
                [ev(old, "in-progress", "2026-12-30T14:00:01+03:00")])
    assert len(acts) == 1
    assert acts[0]["op"] == "update_draft"
    assert acts[0]["changes"]["unarchive"] is True

def test_missing_archive_time_preserves_archive():
    d = archived_draft()
    del d["updated_at"]
    assert plan([d], [card(4, "a", "in-progress")],
                [ev("done", "in-progress", "2026-12-30T11:00:00Z")]) == []

def test_archived_converted_issue_is_not_recreated():
    i = issue(7, kid="XBF-4")
    i.update(archived=True, updated_at=ARCHIVED)
    assert plan([i], [card(4, "a", "in-progress")]) == []
    acts = plan([i], [card(4, "a", "in-progress")],
                [ev("done", "in-progress", "2026-12-30T11:00:00Z")])
    assert [(a["op"], a["item"], a["changes"]) for a in acts] == [
        ("update_draft", i["id"], {"unarchive": True})]

@pytest.mark.parametrize("mode", ["preserved", "reopened", "unavailable"])
def test_sync_run_uses_kaneo_history(monkeypatch, mode):
    cfg = copy.deepcopy(CFG)
    b = copy.deepcopy(BCFG)
    b.pop("card_filter", None)
    b.pop("card_exclude", None)
    cfg["boards"] = [b]
    cfg["card_route_sources"] = {}
    d = archived_draft()
    applied = []

    class K:
        def tasks(self, pid):
            return [card(4, "a", "in-progress")]
        def projects(self):
            return []

    def history(pid):
        assert pid == b["kaneo_project_id"]
        if mode == "unavailable":
            raise RuntimeError("unavailable")
        if mode == "reopened":
            return [ev("done", "in-progress", "2026-12-30T11:00:00Z")]
        return [ev("done", "in-progress", "2026-12-29T11:00:00Z")]

    monkeypatch.setattr(sync, "fetch_board", lambda *a, **k: board([copy.deepcopy(d)]))
    monkeypatch.setattr(sync, "kaneo_status_events", history)
    monkeypatch.setattr(sync, "apply_actions", lambda gh, bd, actions, idf: applied.extend(actions) or {})
    sync.run(apply=True, cfg=cfg, kaneo=K(), gh=object())
    if mode == "reopened":
        assert len(applied) == 1 and applied[0]["changes"]["unarchive"] is True
    else:
        assert applied == []

def test_fetch_board_keeps_item_update_time():
    class GH:
        def gql(self, query, variables=None):
            assert "updatedAt" in query
            return {"viewer": {"projectV2": {
                "id": "P", "number": 3, "title": "B", "closed": False,
                "fields": {"nodes": []},
                "items": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                          "nodes": [{"id": "D", "type": "DRAFT_ISSUE", "isArchived": True,
                                     "updatedAt": ARCHIVED, "content": {"__typename": "DraftIssue"},
                                     "fieldValues": {"nodes": []}}]}}}}
    it = sync.fetch_board(GH(), 3)["items"][0]
    assert it["archived"] and it["updated_at"] == ARCHIVED
