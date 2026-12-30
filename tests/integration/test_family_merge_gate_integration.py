"""Integration: a family PR from gh JSON to merge decision through the real loader, snapshot, gate evaluation, merge gates
and merge_execute (live DEN profile, gh calls captured): verdicts on an old head block, fresh verdicts on the head merge."""
import json
import pytest

from orchestrator import activities as A
from orchestrator import config as C
from orchestrator import mergegates as MG

OLD, HEAD = "1" * 40, "2" * 40


def L(role, sha):
    return f"[{role}] VERDICT: APPROVE head={sha}"


@pytest.fixture()
def world(monkeypatch, tmp_path):
    c = json.loads(json.dumps(C.load(env={"CHIEF_PROFILE": "live"})))
    state = {"head": OLD, "comments": [], "checks": [{"name": "CI", "workflowName": "CI", "conclusion": "success"}]}
    ran = []

    def gh(chief, args):
        if args[0] == "pr":
            return json.dumps({"number": 40, "state": "OPEN", "headRefOid": state["head"], "baseRefOid": "b" * 40,
                               "mergeStateStatus": "CLEAN", "mergedAt": None, "statusCheckRollup": state["checks"], "reviews": [],
                               "comments": state["comments"], "files": [{"path": ".github/workflows/architect-approval.yml"}]}), "id"
        return "", "id"

    def run(cmd, env=None, cwd=None, timeout=600):
        ran.append(cmd)
        return 0, "ok", ""
    monkeypatch.setattr(A, "_gh", gh)
    monkeypatch.setattr(A, "_gh_env", lambda chief: ({}, "keychain:chief.den.github-pat"))
    monkeypatch.setattr(A, "VAR", tmp_path / "var")
    A.configure_live(cfg=c, run=run)
    yield state, ran, c
    A.configure_live()


def decide(repo="COPUR/daily-ev-news-agent", chief="DEN"):
    snap = A.pr_snapshot(chief, repo, 40)
    ap = A.evaluate_approvals(snap, chief)
    tdd = {"ok": True, "violations": [], "metrics": {"coverage_lines": 95.0, "ignore_pragmas_added": 0, "inherited_missing": 0}}
    gates = MG.merge_gates({"ok": True}, ap, tdd, {"ok": True}, {"ok": True})
    return ap, A.merge_execute(chief, repo, snap, gates)


def test_old_head_verdicts_block_and_fresh_head_verdicts_merge(world):
    state, ran, _ = world
    state["comments"] = [{"author": {"login": "COPUR"}, "body": L(r, OLD), "createdAt": "2026-12-09T10:00:00Z"}
                         for r in ("cicd-devsecops", "business-architect", "technology-architect")]
    state["head"] = HEAD                                     # a new push after the verdicts
    ap, r = decide()
    assert ap["failing"] == ["required_roles", "bdat_quorum", "sensitive_roles"] and r["action"] == "blocked" and ran == []
    state["comments"] += [{"author": {"login": "COPUR"}, "body": L(x, HEAD), "createdAt": "2026-12-09T11:00:00Z"}
                          for x in ("cicd-devsecops", "business-architect", "technology-architect")]
    ap, r = decide()
    assert ap["ok"] is True and r["action"] == "merged" and r["marker"] == "posted"
    assert ran[0][-1] == f"[chief-orchestrator] MERGE-GATE: PASS head={HEAD}" and ran[1][-1] == HEAD
    rows = [json.loads(x) for x in (A.VAR / "merge-decisions.live.jsonl").read_text().splitlines()]
    assert [x["action"] for x in rows] == ["blocked", "merged"]


def test_require_status_waits_for_the_ci_check(world):
    state, ran, c = world
    c["merge_gate"]["families"]["DEN"]["require_status"] = True
    state["head"] = HEAD
    state["comments"] = [{"author": {"login": "COPUR"}, "body": L(x, HEAD), "createdAt": "t"}
                         for x in ("cicd-devsecops", "business-architect", "security-architect")]
    ap, r = decide()
    assert ap["failing"] == ["bdat_quorum", "ci_status"]     # security is not a BDAT role; status still missing
    state["comments"].append({"author": {"login": "COPUR"}, "body": L("data-architect", HEAD), "createdAt": "u"})
    ap, r = decide()
    assert ap["failing"] == ["ci_status"] and r["action"] == "blocked"
    state["checks"].append({"context": "architect-approval-on-head", "state": "success"})
    ap, r = decide()
    assert ap["ok"] is True and r["action"] == "merged"
