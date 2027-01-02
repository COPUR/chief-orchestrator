"""Tests for the detail fill: recorded Owner/Epic markers, issue labels and milestone."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import enrich, enrich_run


def c(title="", desc="", labels=None, number=1, cid=None, parents=None):
    return {"title": title, "description": desc, "labels": labels or [], "links": [], "status": "to-do",
            "number": number, "id": cid or "id%d" % number, "parent_ids": parents or []}


def text_board(number=27):
    f = {n: {"id": n, "name": n, "dataType": "TEXT"} for n in ("Workstream", "Agent-FTE Owners", "Delivery Wave")}
    f["Priority"] = {"options": [{"name": p} for p in ("P0", "P1", "P2", "P3")]}
    return {"number": number, "fields": f}


def test_owner_marker_read_verbatim():
    assert enrich.derive_owner_marker(c(desc="**Repository:** X  \n**Owner:** Planner agent  \n**Points:** 3")) == "Planner agent"
    assert enrich.derive_owner_marker(c(desc="no owner recorded")) is None


def test_epic_marker_read_verbatim():
    assert enrich.derive_epic_marker(c(desc="**Epic:** E5 Mobile app and route planner  \n**Owner:** Mobile agent")) == "E5 Mobile app and route planner"
    assert enrich.derive_epic_marker(c(desc="Epic without marker")) is None


def test_owner_fills_agent_fte_owners_only_from_marker():
    bcfg = {"kaneo_project": "NAV", "issue_repo": "__none__"}
    want = enrich_run.desired_fields(text_board(25), bcfg, [c(desc="**Owner:** Mobile agent")], {})
    assert want.get("Agent-FTE Owners") == "Mobile agent"
    assert "Agent-FTE Owners" not in enrich_run.desired_fields(text_board(25), bcfg, [c(desc="nothing")], {})


def test_epic_fills_text_workstream_when_no_other_source():
    bcfg = {"kaneo_project": "PLT", "issue_repo": "__none__"}
    want = enrich_run.desired_fields(text_board(27), bcfg, [c(desc="**Epic:** E3 OCPI eMSP core platform and infra")], {})
    assert want.get("Workstream") == "E3 OCPI eMSP core platform and infra"


def test_explicit_workstream_marker_beats_epic():
    bcfg = {"kaneo_project": "PLT", "issue_repo": "__none__"}
    want = enrich_run.desired_fields(text_board(27), bcfg, [c(desc="Workstream: Runtime\n**Epic:** E3 OCPI")], {})
    assert want.get("Workstream") == "Runtime"


def test_card_epic_marker_is_used_before_parent_inheritance():
    bcfg = {"kaneo_project": "PLT", "issue_repo": "__none__"}
    want = enrich_run.desired_fields(text_board(27), bcfg, [c(desc="**Epic:** E3 OCPI")], {"Workstream": "Parent WS"})
    assert want.get("Workstream") == "E3 OCPI"
    want = enrich_run.desired_fields(text_board(27), bcfg, [c(desc="no epic")], {"Workstream": "Parent WS"})
    assert want.get("Workstream") == "Parent WS"


def test_epic_not_used_for_select_workstream():
    board = text_board(3)
    board["fields"]["Workstream"] = {"options": [{"name": "ECA"}, {"name": "Runtime"}]}
    want = enrich_run.desired_fields(board, {"kaneo_project": "XBF", "issue_repo": "R"}, [c(desc="**Epic:** E3 OCPI")], {})
    assert "Workstream" not in want


def test_points_are_not_turned_into_tshirt_size():
    board = text_board(27)
    board["fields"]["T-shirt Size"] = {"options": [{"name": s} for s in ("S", "M", "L", "XL")]}
    want = enrich_run.desired_fields(board, {"kaneo_project": "PLT", "issue_repo": "__none__"}, [c(desc="**Points:** 3")], {})
    assert "T-shirt Size" not in want


def test_is_epic_card_from_title():
    assert enrich.is_epic_card(c(title="[EL-2 EPIC] registry"))
    assert not enrich.is_epic_card(c(title="[P6-02] SLOs and alerting"))


class FakeGH:
    def __init__(self, labels, milestones, issues):
        self.labels, self.milestones, self.issues = labels, milestones, issues
        self.mutations = []

    def gql(self, q, v=None):
        if "milestones(" in q:
            return {"repository": {"labels": {"nodes": [{"id": "L_" + n, "name": n} for n in self.labels]},
                                   "milestones": {"nodes": [{"id": "M_" + t, "title": t} for t in self.milestones]}}}
        if "issue(number" in q:
            return {"repository": {"issue": self.issues[v["n"]]}}
        self.mutations.append((q, v))
        return {}


def issue(n, labels=(), milestone=None):
    return {"id": "I%d" % n, "title": "t", "labels": {"nodes": [{"name": l} for l in labels]},
            "milestone": {"title": milestone} if milestone else None}


def item(n, key, fields, repo="OPF_Agentive_Platform_V4", body="<!-- kaneo-github-sync:created -->"):
    return {"id": "it%d" % n, "kind": "Issue", "archived": False, "repo": repo, "number": n, "title": "[%s] x" % key,
            "body": body, "fields": dict(fields, **{"Kaneo ID": key})}


CFG = {"sync_marker": "<!-- kaneo-github-sync:created -->", "kaneo_id_field": "Kaneo ID"}
OPF_LABELS = ["type:epic", "priority:P0", "priority:P1", "priority:P2", "area:security", "area:quality"]


def test_labels_from_priority_and_curated_area_mapping():
    gh = FakeGH(OPF_LABELS, ["V4 Production Readiness"], {89: issue(89)})
    board = {"items": [item(89, "OPF-51", {"Priority": "P1 - Production hardening", "Workstream": "Quality Engineering"})]}
    acts = enrich_run.plan_issue_meta(gh, CFG, board, {"OPF-51": c(title="x")}, "Kaneo ID")
    assert len(acts) == 1 and acts[0]["add_labels"] == ["priority:P1", "area:quality"]
    assert acts[0]["title"] is None  # titles are never rewritten


def test_no_labels_when_repo_has_no_taxonomy():
    gh = FakeGH(["bug"], [], {5: issue(5)})
    board = {"items": [item(5, "PLT-53", {"Priority": "P3"}, repo="EV_PNC_infra")]}
    assert enrich_run.plan_issue_meta(gh, CFG, board, {"PLT-53": c()}, "Kaneo ID") == []


def test_existing_labels_not_re_added_and_original_issues_untouched():
    gh = FakeGH(OPF_LABELS, [], {89: issue(89, ["priority:P1"]), 1: issue(1)})
    board = {"items": [item(89, "OPF-51", {"Priority": "P1 - Production hardening"}),
                       item(1, "OPF-6", {"Priority": "P0 - Release blocker"}, body="curated original")]}
    assert enrich_run.plan_issue_meta(gh, CFG, board, {}, "Kaneo ID") == []


def test_type_epic_only_for_epic_cards():
    gh = FakeGH(OPF_LABELS, [], {7: issue(7), 8: issue(8)})
    board = {"items": [item(7, "OPF-70", {}), item(8, "OPF-71", {})]}
    acts = enrich_run.plan_issue_meta(gh, CFG, board, {"OPF-70": c(title="[X EPIC] a"), "OPF-71": c(title="b")}, "Kaneo ID")
    assert [(a["number"], a["add_labels"]) for a in acts] == [(7, ["type:epic"])]


def test_milestone_from_card_text_or_parent_issue():
    gh = FakeGH(OPF_LABELS, ["V4 Production Readiness"], {1: issue(1, milestone="V4 Production Readiness"),
                                                        89: issue(89), 90: issue(90), 91: issue(91)})
    board = {"items": [item(1, "OPF-6", {}, body="curated"), item(89, "OPF-51", {}), item(90, "OPF-52", {}), item(91, "OPF-53", {})]}
    cards = {"OPF-51": c(desc="Parent epic in milestone V4 Production Readiness"),
             "OPF-52": c(desc="child", number=52), "OPF-53": c(desc="no milestone named")}
    acts = enrich_run.plan_issue_meta(gh, CFG, board, cards, "Kaneo ID", {"OPF-52": "OPF-6"})
    got = {a["number"]: a["milestone"] for a in acts}
    assert got == {89: "V4 Production Readiness", 90: "V4 Production Readiness"}


def test_apply_issue_meta_sets_labels_and_milestone_without_title_change():
    gh = FakeGH([], [], {})
    done = enrich_run.apply_issue_meta(gh, [{"issue_id": "I1", "add_labels": ["priority:P1"], "label_ids": ["L_priority:P1"],
                                            "milestone_id": "M_x", "title": None}])
    assert done["labels_added"] == 1 and done["milestones_set"] == 1 and done["errors"] == []
    assert not any("title:" in q for q, _ in gh.mutations)


def test_parent_keys_from_relation_and_description():
    cards = [c(number=18, cid="p"), c(number=51, parents=["p"]), c(number=52, desc="**Parent:** OPF-18 (`p`)")]
    pk = enrich_run.parent_keys_of({"kaneo_project": "OPF"}, cards)
    assert pk == {"OPF-51": "OPF-18", "OPF-52": "OPF-18"}
