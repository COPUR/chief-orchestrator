"""Functional: the evaluate_approvals and pr_snapshot activities with the family gate, and merge_execute's audit marker."""
import json
import pytest

from orchestrator import activities as A
from orchestrator import mergegates as MG

HEAD = "a" * 40


def L(role, v="APPROVE", sha=HEAD):
    return f"[{role}] VERDICT: {v} head={sha}"


def test_pr_snapshot_collects_comments_files_repo_and_review_times(monkeypatch):
    view = {"number": 20, "state": "OPEN", "headRefOid": HEAD, "baseRefOid": "b", "mergeStateStatus": "CLEAN", "mergedAt": None,
            "statusCheckRollup": [{"context": "architect-approval-on-head", "state": "success"}],
            "reviews": [{"author": {"login": "COPUR"}, "state": "COMMENTED", "body": L("cicd-devsecops"), "commit": {"oid": HEAD},
                         "submittedAt": "2026-12-09T10:00:00Z"}],
            "comments": [{"author": {"login": "COPUR"}, "body": L("business-architect"), "createdAt": "2026-12-09T10:01:00Z"},
                         {"author": None, "body": None, "createdAt": None}],
            "files": [{"path": "src/security/Fapi2Filter.java"}, {}]}
    seen = []

    def fake(chief, args):
        seen.append(args)
        return (json.dumps(view), "id") if args[0] == "pr" else ("", "id")
    monkeypatch.setattr(A, "_gh", fake)
    s = A.pr_snapshot("MSF", "COPUR/MasruFi_Framework", 20)
    assert "comments" in seen[0][-1] and "files" in seen[0][-1]
    assert s["repo"] == "COPUR/MasruFi_Framework" and s["files"] == ["src/security/Fapi2Filter.java", ""]
    assert s["comments"][0] == {"author": "COPUR", "at": "2026-12-09T10:01:00Z", "body": L("business-architect")}
    assert s["comments"][1] == {"author": "", "at": "", "body": ""} and s["reviews"][0]["at"] == "2026-12-09T10:00:00Z"
    assert s["checks"][0] == {"name": "architect-approval-on-head", "workflow": "", "conclusion": "SUCCESS"}


def test_evaluate_approvals_uses_the_family_policy_from_the_loader():
    s = {"head": HEAD, "repo": "COPUR/MasruFi_Framework", "reviews": [], "files": ["src/security/Fapi2Filter.java"],
         "comments": [{"author": "COPUR", "body": L(r), "at": "t"} for r in ("cicd-devsecops", "business-architect", "data-architect")]}
    a = A.evaluate_approvals(s, "MSF")
    assert a["ok"] is False and a["failing"] == ["sensitive_roles"] and a["family"] == "MSF"
    s["comments"].append({"author": "COPUR", "body": L("security-architect"), "at": "u"})
    assert A.evaluate_approvals(s, "MSF")["ok"] is True
    assert A.evaluate_approvals({**s, "repo": "COPUR/MasruFi_Framework"}, "OPF")["failing"] == ["family_repo"]


def test_evaluate_approvals_refuses_a_family_that_is_not_enrolled():
    a = A.evaluate_approvals({"head": HEAD, "reviews": []}, "ZZZ")
    assert a["ok"] is False and a["failing"] == ["family_enrolled"] and "not enrolled" in a["error"]


@pytest.fixture()
def runs(monkeypatch, tmp_path):
    from orchestrator import config as C
    c = json.loads(json.dumps(C.load(env={"CHIEF_PROFILE": "live"})))
    ran, rcs = [], {}

    def run(cmd, env=None, cwd=None, timeout=600):
        ran.append(cmd)
        return rcs.get(cmd[2], 0), "ok", ""
    monkeypatch.setattr(A, "VAR", tmp_path / "var")
    monkeypatch.setattr(A, "_gh_env", lambda chief: ({}, "keychain:chief.den.github-pat"))
    A.configure_live(cfg=c, run=run)
    yield ran, rcs
    A.configure_live()


GOOD = dict(ci={"ok": True}, ap={"ok": True}, sec={"ok": True}, pol={"ok": True})
TDD = {"ok": True, "violations": [], "metrics": {"coverage_lines": 96.0, "ignore_pragmas_added": 0, "inherited_missing": 0}}
SNAP = {"pr": 35, "head": HEAD, "base": "b" * 40}


def test_merge_execute_posts_the_gate_marker_before_merging(runs):
    ran, _ = runs
    r = A.merge_execute("DEN", "COPUR/daily-ev-news-agent", SNAP, MG.merge_gates(tdd=TDD, **GOOD))
    assert r["action"] == "merged" and r["marker"] == "posted"
    assert ran[0] == ["gh", "pr", "comment", "35", "-R", "COPUR/daily-ev-news-agent", "--body",
                      f"[chief-orchestrator] MERGE-GATE: PASS head={HEAD}"]
    assert ran[1][:3] == ["gh", "pr", "merge"] and ran[1][-1] == HEAD


def test_marker_failure_is_recorded_and_blocked_gates_post_nothing(runs):
    ran, rcs = runs
    rcs["comment"] = 1
    r = A.merge_execute("DEN", "COPUR/daily-ev-news-agent", SNAP, MG.merge_gates(tdd=TDD, **GOOD))
    assert r["action"] == "merged" and r["marker"] == "failed"
    n = len(ran)
    r = A.merge_execute("DEN", "COPUR/daily-ev-news-agent", SNAP, MG.merge_gates(tdd=TDD, **{**GOOD, "ap": {"ok": False}}))
    assert r["action"] == "blocked" and len(ran) == n and "marker" not in r
