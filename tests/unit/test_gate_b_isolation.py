"""Gate B isolates per-PR merge failures and verifies required checks before merging."""
from __future__ import annotations

import copy
import json
import subprocess

import pytest

from orchestrator import config as CFG
from orchestrator import debt_escalation as DE
from orchestrator import gate_b_prod as GBP
from orchestrator.gate_b_checks import gh_required_check_snapshot, is_transient_gate_b_error


def github_data(head="sha1", checks=None, required=None, strict=False, behind=0):
    if checks is None:
        checks = [check("build")]
    if required is None:
        required = [{"context": "build", "integrationId": None}]
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "headRefOid": head,
                    "baseRefName": "release/next",
                    "mergeable": "MERGEABLE",
                    "mergeStateStatus": "CLEAN",
                    "baseRef": {
                        "branchProtectionRule": None,
                        "refUpdateRule": None,
                        "rules": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [{
                                "type": "REQUIRED_STATUS_CHECKS",
                                "parameters": {
                                    "strictRequiredStatusChecksPolicy": strict,
                                    "requiredStatusChecks": required,
                                },
                            }],
                        },
                        "comparison": {"behindBy": behind},
                    },
                },
                "object": {
                    "oid": head,
                    "statusCheckRollup": {
                        "contexts": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": checks,
                        }
                    },
                },
            }
        }
    }


def check(name, conclusion="SUCCESS", status="COMPLETED", ident=1, app=15368):
    return {
        "__typename": "CheckRun", "databaseId": ident, "name": name,
        "status": status, "conclusion": conclusion,
        "checkSuite": {"app": {"databaseId": app}},
    }


def snapshot(data, head="sha1"):
    return gh_required_check_snapshot(
        "COPUR/example", 1, head, gh_app_bin="gh-app",
        runner=lambda cmd, timeout=30: (0, json.dumps(data), ""),
    )


def pr(n, **over):
    result = {
        "repo": "COPUR/example", "repo_language": "python", "pr_number": n,
        "head_sha": f"sha{n}", "card_key": f"PLT-{n}", "owning_chief": "PLT",
        "author": "author", "ci_status": "green",
        "audit": {"marker": True}, "coverage_bundle_pct": 90.0,
        "coverage_modules": {}, "manifest_intact": True, "gherkin_ok": True,
        "java_25_ok": True, "dep_adoption_ok": True, "open_blockers": 0,
        "mergeable": True,
    }
    result.update(over)
    return result


class Harness:
    def __init__(self, tmp_path):
        self.store = GBP.GateBDecisionStore(tmp_path / "decisions.json")
        self.ledger = GBP.GateBProductionLedger(tmp_path / "ledger.jsonl")
        self.debt = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
        self.data = {}
        self.merge_errors = {}
        self.merges = []

    def data_for(self, n, head):
        if n not in self.data:
            self.data[n] = github_data(head=head)
        d = self.data[n]
        return d

    def fetch(self, repo, n, head):
        d = self.data_for(n, head)
        if isinstance(d, Exception):
            raise d
        return snapshot(d, head=head)

    def merge(self, repo, n, head):
        self.merges.append((n, head))
        err = self.merge_errors.get(n)
        if err:
            raise err
        return {"merge_sha": f"merged-{head}"}

    def sweep(self, prs):
        return GBP.run_gate_b_production_sweep(
            prs=prs, paused=False, store=self.store, ledger=self.ledger,
            head_sha_fetcher=lambda r, n: (_ for _ in ()).throw(AssertionError("unexpected extra fetch")),
            merger=self.merge, held_prs=set(), debt_store=self.debt,
            required_checks_fetcher=self.fetch,
        )["results"]


@pytest.mark.parametrize("message", [
    "HTTP 405: Method Not Allowed",
    "HTTP 422: Validation Failed",
    "GraphQL: 6 of 6 required status checks are expected. (mergePullRequest)",
    "X Pull request is not mergeable",
    "GraphQL: Base branch policy prohibits the merge (mergePullRequest)",
    "HTTP 403: Resource not accessible by integration",
])
def test_merge_rejection_records_debt_backs_off_and_continues(tmp_path, message):
    h = Harness(tmp_path)
    h.merge_errors[1] = RuntimeError(message)
    first = h.sweep([pr(1), pr(2)])
    assert first[0]["status"] == "debt_recorded"
    assert first[0]["detail"] == message
    assert first[0]["merge_backoff"] is True
    assert first[1]["status"] == "merged"
    assert any(message[:30] in d["finding"] for d in h.debt.open_debt_for(family="PLT"))
    debt_count = len(h.debt._read_events())
    ledger_count = len(h.ledger.read_all())

    h.merge_errors.clear()
    second = h.sweep([pr(1), pr(2)])
    assert second[0]["status"] == "idempotent_replay"
    assert [n for n, _ in h.merges] == [1, 2]
    assert len(h.debt._read_events()) == debt_count
    assert len(h.ledger.read_all()) == ledger_count

    nodes = h.data[1]["data"]["repository"]["object"]["statusCheckRollup"]["contexts"]["nodes"]
    nodes.append(check("additional"))
    third = h.sweep([pr(1)])
    assert third[0]["status"] == "merged"
    assert h.merges[-1] == (1, "sha1")


def test_changed_head_retries_rejected_pr(tmp_path):
    h = Harness(tmp_path)
    h.merge_errors[1] = RuntimeError("HTTP 405")
    h.sweep([pr(1)])
    h.merge_errors.clear()
    h.data[1] = github_data(head="new-head")
    out = h.sweep([pr(1, head_sha="new-head")])
    assert out[0]["status"] == "merged"
    assert h.merges[-1] == (1, "new-head")


def test_missing_required_check_is_not_green_until_it_reports(tmp_path):
    h = Harness(tmp_path)
    h.data[1] = github_data(
        required=[{"context": "build"}, {"context": "never-reported"}],
    )
    out = h.sweep([pr(1), pr(2)])
    assert out[0]["status"] == "debt_recorded"
    assert out[0]["reasons"] == ["required_checks_not_green"]
    assert out[0]["detail"] == "never-reported=missing"
    assert out[0]["gates"]["ci_green"] is False
    assert out[1]["status"] == "merged"
    assert h.sweep([pr(1)])[0]["status"] == "idempotent_replay"

    h.data[1]["data"]["repository"]["object"]["statusCheckRollup"]["contexts"]["nodes"].append(check("never-reported"))
    assert h.sweep([pr(1)])[0]["status"] == "merged"


def test_classic_protection_app_binding_and_commit_statuses():
    d = github_data(checks=[check("build", app=999)], required=[])
    base = d["data"]["repository"]["pullRequest"]["baseRef"]
    base["branchProtectionRule"] = {
        "requiresStatusChecks": True,
        "requiresStrictStatusChecks": False,
        "requiredStatusCheckContexts": ["build", "external", "legacy"],
        "requiredStatusChecks": [
            {"context": "build", "app": {"databaseId": 15368}},
            {"context": "external", "app": None},
        ],
    }
    base["refUpdateRule"] = {"requiredStatusCheckContexts": ["another"]}
    nodes = d["data"]["repository"]["object"]["statusCheckRollup"]["contexts"]["nodes"]
    nodes.append({"__typename": "StatusContext", "context": "external", "state": "SUCCESS"})
    nodes.append({"__typename": "StatusContext", "context": "legacy", "state": "FAILURE"})
    out = snapshot(d)
    assert out["problems"] == ["another=missing", "build=missing", "legacy=failure"]

    nodes.append(check("build", app=15368))
    nodes[-2]["state"] = "SUCCESS"
    nodes.append(check("another", conclusion="SKIPPED"))
    assert snapshot(d)["problems"] == []


@pytest.mark.parametrize("status,conclusion,expected", [
    ("IN_PROGRESS", None, ["build=in_progress"]),
    ("COMPLETED", "FAILURE", ["build=failure"]),
    ("COMPLETED", "SUCCESS", []),
])
def test_latest_check_run_wins(status, conclusion, expected):
    d = github_data(checks=[
        check("build", "SUCCESS", ident=1),
        check("build", conclusion, status=status, ident=2),
    ])
    assert snapshot(d)["problems"] == expected


def test_strict_behind_branch_drift_and_conflicts():
    out = snapshot(github_data(strict=True, behind=1))
    assert out["code"] == "branch_behind"
    assert "behind release/next" in out["problems"][0]
    assert snapshot(github_data(strict=False, behind=1))["problems"] == []

    assert snapshot(github_data(head="other"))["code"] == "head_sha_drifted"

    d = github_data()
    d["data"]["repository"]["pullRequest"]["mergeable"] = "CONFLICTING"
    assert snapshot(d)["code"] == "not_mergeable"

    d = github_data()
    d["data"]["repository"]["object"]["oid"] = "different"
    assert snapshot(d)["problems"] == ["build=missing"]


def test_paginated_checks_and_rules():
    first = github_data(checks=[], required=[])
    second = github_data(checks=[check("build")], required=[])
    page = first["data"]["repository"]["object"]["statusCheckRollup"]["contexts"]["pageInfo"]
    page.update(hasNextPage=True, endCursor="next")
    second["data"]["repository"]["pullRequest"]["baseRef"]["rules"]["pageInfo"]["hasNextPage"] = True
    calls = []

    def run(cmd, timeout=30):
        calls.append(cmd)
        if cmd[2] == "graphql":
            return 0, json.dumps(second if "cursor=next" in cmd else first), ""
        assert cmd[2] == "repos/COPUR/example/rules/branches/release%2Fnext"
        return 0, json.dumps([
            {"type": "required_status_checks", "parameters": {
                "required_status_checks": [{"context": "build"}, {"context": "absent"}],
            }},
            {"type": "deletion"},
        ]), ""

    out = gh_required_check_snapshot("COPUR/example", 1, "sha1", gh_app_bin="gh-app", runner=run)
    assert out["problems"] == ["absent=missing"]
    assert len(calls) == 3


@pytest.mark.parametrize("response,match", [
    ((1, "", "HTTP 404: Not Found"), "404"),
    ((0, "not-json", ""), "invalid JSON"),
    ((0, json.dumps({"errors": [{"message": "bad"}]}), ""), "bad"),
    ((0, json.dumps({"data": {"repository": None}}), ""), "pull request not found"),
])
def test_preflight_errors_fail_closed(response, match):
    with pytest.raises(RuntimeError, match=match):
        gh_required_check_snapshot("COPUR/example", 1, "sha1", gh_app_bin="gh-app", runner=lambda cmd, timeout=30: response)


def test_invalid_pagination_and_missing_base():
    d = github_data()
    d["data"]["repository"]["object"]["statusCheckRollup"]["contexts"]["pageInfo"] = {"hasNextPage": True}
    with pytest.raises(RuntimeError, match="pagination"):
        snapshot(d)
    d = github_data()
    d["data"]["repository"]["pullRequest"]["baseRef"] = None
    with pytest.raises(RuntimeError, match="base branch"):
        snapshot(d)


@pytest.mark.parametrize("error", [
    RuntimeError("HTTP 500: Internal Server Error"),
    RuntimeError("HTTP 502"),
    RuntimeError("HTTP 408: Request Timeout"),
    subprocess.TimeoutExpired(["gh"], 30),
    TimeoutError("timed out"),
    ConnectionError("connection reset"),
])
def test_transient_error_finishes_other_prs_then_fails_for_temporal_retry(tmp_path, error):
    h = Harness(tmp_path)
    h.merge_errors[1] = error
    with pytest.raises(type(error)):
        h.sweep([pr(1), pr(2)])
    assert [n for n, _ in h.merges] == [1, 2]
    assert h.store.get("COPUR/example", 1, "sha1") is None
    assert h.store.get("COPUR/example", 2, "sha2")["status"] == "merged"

    h.merge_errors.clear()
    out = h.sweep([pr(1), pr(2)])
    assert [r["status"] for r in out] == ["merged", "idempotent_replay"]


def test_error_classification_does_not_match_ids():
    assert not is_transient_gate_b_error(RuntimeError("gh_squash_merge failed for COPUR/example#500: HTTP 405"))
    assert not is_transient_gate_b_error(RuntimeError("HTTP 422: invalid"))
    assert is_transient_gate_b_error(RuntimeError("status code: 503"))


def test_preflight_permanent_and_transient_errors(tmp_path):
    h = Harness(tmp_path)
    h.data[1] = RuntimeError("HTTP 403: forbidden")
    out = h.sweep([pr(1), pr(2)])
    assert out[0]["reasons"] == ["github_pr_error"]
    assert out[1]["status"] == "merged"
    assert h.sweep([pr(1)])[0]["status"] == "idempotent_replay"

    h.data[1] = RuntimeError("HTTP 503")
    with pytest.raises(RuntimeError, match="503"):
        h.sweep([pr(1), pr(3)])
    assert h.store.get("COPUR/example", 3, "sha3")["status"] == "merged"

    h.data[1] = RuntimeError("HTTP 404: Not Found")
    assert h.sweep([pr(1)])[0]["detail"] == "HTTP 404: Not Found"
    h.data[1] = github_data()
    assert h.sweep([pr(1)])[0]["status"] == "merged"


def test_initial_preflight_transient_and_drift(tmp_path):
    h = Harness(tmp_path)
    h.data[1] = RuntimeError("HTTP 502")
    with pytest.raises(RuntimeError, match="502"):
        h.sweep([pr(1)])
    h.data[2] = github_data(head="moved")
    out = h.sweep([pr(2)])
    assert out[0]["reasons"] == ["head_sha_drifted"]
    assert h.merges == []


def test_legacy_permanent_skip_is_reconsidered_once(tmp_path):
    h = Harness(tmp_path)
    for n in (1, 2):
        h.store.put("COPUR/example", n, f"sha{n}", {"status": "not_mergeable_skipped", "reasons": ["not_mergeable"]})
    h.data[1] = github_data(strict=True, behind=1)
    out = h.sweep([pr(1), pr(2, mergeable=False)])
    assert out[0]["reasons"] == ["branch_behind"]
    assert out[1]["status"] == "idempotent_replay"
    assert h.sweep([pr(1)])[0]["status"] == "idempotent_replay"
    assert h.merges == []


def test_unexpected_pr_error_is_isolated(tmp_path):
    h = Harness(tmp_path)
    out = h.sweep([pr(1, coverage_bundle_pct="invalid"), pr(2)])
    assert out[0]["reasons"] == ["github_pr_error"]
    assert out[1]["status"] == "merged"


@pytest.fixture
def activity_env(tmp_path, monkeypatch):
    env = dict(CFG.gate_b_prod_env({}))
    env.update(
        decision_store_path=str(tmp_path / "decisions.json"),
        ledger_path=str(tmp_path / "ledger.jsonl"),
        held_prs=set(),
    )
    h = Harness(tmp_path)
    monkeypatch.setattr(CFG, "gate_b_prod_env", lambda *a, **kw: env)
    monkeypatch.setattr(CFG, "load", lambda *a, **kw: {"repos": []})
    monkeypatch.setattr(GBP, "_GATE_B_HOOKS", {
        "debt_store": h.debt,
        "merger": h.merge,
        "required_checks_fetcher": h.fetch,
    })
    return h


def test_activity_isolates_repository_and_collection_errors(activity_env, monkeypatch):
    h = activity_env
    monkeypatch.setattr(GBP, "configured_scan_repos", lambda cfg: ["COPUR/broken", "COPUR/example"])

    def lister(repo):
        if repo == "COPUR/broken":
            raise RuntimeError("HTTP 404: Not Found")
        return [
            {"number": 9, "headRefOid": "sha9", "statusCheckRollup": ["invalid"]},
            pr(2),
            {"number": 10, "isDraft": True},
        ]

    GBP._GATE_B_HOOKS["pr_lister"] = lister
    out = GBP.gate_b_production_sweep_activity({"paused": False})
    by = {r["pr_number"]: r for r in out["results"]}
    assert by[0]["reasons"] == ["repo_scan_error"]
    assert by[9]["reasons"] == ["github_pr_error"]
    assert by[2]["status"] == "merged"


def test_activity_collection_transient_error_retries_after_processing(activity_env, monkeypatch):
    h = activity_env
    monkeypatch.setattr(GBP, "configured_scan_repos", lambda cfg: ["COPUR/broken", "COPUR/example"])

    def lister(repo):
        if repo == "COPUR/broken":
            raise RuntimeError("HTTP 502: Bad Gateway")
        return [pr(2)]

    GBP._GATE_B_HOOKS["pr_lister"] = lister
    with pytest.raises(RuntimeError, match="502"):
        GBP.gate_b_production_sweep_activity({"paused": False})
    assert h.store.get("COPUR/example", 2, "sha2")["status"] == "merged"

    with pytest.raises(RuntimeError, match="502"):
        GBP._collect_live_open_prs({"repos": []}, gh_app_bin="gh-app", env_cfg={})


def test_collected_check_state_is_stable():
    raw = {
        "number": 1, "headRefOid": "sha1", "mergeable": "MERGEABLE",
        "statusCheckRollup": [
            {"name": "z", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"context": "a", "state": "SUCCESS"},
        ],
    }
    out = GBP.collect_pr_gate_inputs("COPUR/example", copy.deepcopy(raw), owning_chief="PLT", trusted_auditors=set())
    assert out["check_state"] == [["a", "", "SUCCESS"], ["z", "COMPLETED", "SUCCESS"]]
