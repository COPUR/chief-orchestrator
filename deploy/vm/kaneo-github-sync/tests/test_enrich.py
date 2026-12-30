import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import enrich, enrich_run

def c(title="", desc="", labels=None, links=None, status="to-do", number=1):
    return {"title": title, "description": desc, "labels": labels or [], "links": links or [], "status": status, "number": number}

def test_priority_from_label_title_description():
    assert enrich.derive_priority(c(labels=["P1", "backlog-import"])) == "P1"
    assert enrich.derive_priority(c(title="[reconcile] GitHub issue #10 açık: [P0][Economy] x")) == "P0"
    assert enrich.derive_priority(c(desc="**Kaynak önceliği:** P2 · x")) == "P2"
    assert enrich.derive_priority(c(desc="no marker", labels=[])) is None

def test_priority_not_inferred_from_kaneo_priority():
    card = c(title="something"); card["priority"] = "urgent"
    assert enrich.derive_priority(card) is None

def test_priority_option_mapping_uses_existing_options():
    assert enrich.priority_option("P0", ["P0 - Release blocker", "P1 - Production hardening"]) == "P0 - Release blocker"
    assert enrich.priority_option("P3", ["P0 - Release blocker", "P1 - Production hardening"]) is None
    assert enrich.priority_option("P3", ["P0", "P1", "P2", "P3"]) == "P3"

def test_workstream_from_xbf_title_tag():
    opts = ["ECA", "Security", "Documentation"]
    assert enrich.derive_workstream_xbf(c(title="[P0][Security] Harden"), opts) == "Security"
    assert enrich.derive_workstream_xbf(c(title="[P1][Docs/CI] Links"), opts) == "Documentation"
    assert enrich.derive_workstream_xbf(c(title="plain"), opts) is None

def test_wave_only_when_stated():
    opts = ["Wave 1 - Production boundary", "Wave 2 - Operational hardening"]
    assert enrich.derive_wave(c(desc="TODO Wave 2 — P1 Platform"), opts) == "Wave 2 - Operational hardening"
    assert enrich.derive_wave(c(desc="no wave"), opts) is None

def test_delivery_stage_from_status():
    opts = ["Backlog", "Ready", "In Progress", "In Review", "Blocked", "Done"]
    assert enrich.derive_delivery_stage(c(status="planned"), opts) == "Backlog"
    assert enrich.derive_delivery_stage(c(status="in-review"), opts) == "In Review"
    assert enrich.derive_delivery_stage(c(status="done"), opts) == "Done"

REPOS = {"OPF_Agentive_Platform_V4", "COPUR", "chief-orchestrator", "daily-ev-news-agent"}

def test_repo_from_linked_pr():
    r, prs, why = enrich.repo_candidates(c(links=["https://github.com/COPUR/OPF_Agentive_Platform_V4/pull/32"]), REPOS)
    assert r == "OPF_Agentive_Platform_V4" and prs == [("OPF_Agentive_Platform_V4", 32)]

def test_repo_from_label_and_ambiguous():
    assert enrich.repo_candidates(c(labels=["repo:daily-ev-news-agent"]), REPOS)[0] == "daily-ev-news-agent"
    assert enrich.repo_candidates(c(labels=["repo:daily-ev-news-agent", "product:OPF_Agentive_Platform_V4"]), REPOS)[0] is None
    assert enrich.repo_candidates(c(desc="mentions COPUR only"), REPOS)[0] is None

def test_repo_explicit_field():
    assert enrich.repo_candidates(c(desc="**Hedef repo:** COPUR/OPF_Agentive_Platform_V4 · x"), REPOS)[0] == "OPF_Agentive_Platform_V4"

def test_find_existing_matches_key_not_prefix():
    items = {"R": [{"title": "feat(opf-6): x", "body": "", "kind": "Issue"}, {"title": "OPF-61 other", "body": "", "kind": "Issue"},
                   {"title": "OPF-6 exact", "body": "", "kind": "PullRequest"}]}
    hits = enrich.find_existing("OPF-6", "R", items)
    assert sorted(h["title"] for h in hits) == ["OPF-6 exact", "feat(opf-6): x"]  # case-insensitive key match, OPF-61 excluded

def test_epic_inheritance_only_fills_from_parent():
    board = {"number": 2, "fields": {"Priority": {"options": [{"name": "P1 - Production hardening"}]},
                                     "Workstream": {"options": [{"name": "Resilience"}]}}}
    bcfg = {"kaneo_project": "OPF", "issue_repo": "OPF_Agentive_Platform_V4"}
    want = enrich_run.desired_fields(board, bcfg, [c(title="child")], {"Priority": "P1 - Production hardening", "Workstream": "Resilience"})
    assert want == {"Priority": "P1 - Production hardening", "Workstream": "Resilience"}
    assert enrich_run.desired_fields(board, bcfg, [c(title="child")], {}) == {}

