from __future__ import annotations

import json
import pathlib

import pytest

from orchestrator import chief_feed as CF
from orchestrator import debt_escalation as DE
from orchestrator import debt_reconcile as DR
from orchestrator import debt_scope as DS
from orchestrator import gate_b_prod as GBP
from orchestrator import kaneo_merge_sync as KS
from orchestrator import model_routing as MR

REPO = "COPUR/example-framework"
OTHER = "COPUR/other-framework"


class FakeKaneo:
    def __init__(self):
        self.tasks = {
            "ELMS-1": {"id": "task1", "number": 1, "status": "to-do", "title": "Implement transfer"},
            "ELMS-2": {"id": "task2", "number": 2, "status": "archived", "title": "Old transfer"},
            "ELMS-3": {"id": "task3", "number": 3, "status": "decision-needed", "title": "Choose design"},
            "ELMS-4": {"id": "task4", "number": 4, "status": "in-progress", "title": "[EPIC] Transfers"},
        }
        self.comments = []
        self.moves = []
        self.fail_move = False

    def project_id(self, slug):
        if slug != "ELMS":
            raise ValueError("unknown project")
        return "project"

    def list_tasks(self, slug, statuses):
        return [dict(t) for t in self.tasks.values() if t["status"] in statuses]

    def _get(self, tid):
        return next((k, t) for k, t in self.tasks.items() if t["id"] == tid)

    def _card_project(self, tid):
        k, t = self._get(tid)
        return k, dict(t)

    def set_status(self, tid, status, card=None):
        if self.fail_move:
            return {"result": "failed"}
        self._get(tid)[1]["status"] = status
        self.moves.append((card, status))
        return {"result": "moved"}

    def comment(self, tid, body, card=None):
        self.comments.append((card, body))
        return {"result": "commented"}


def dispatch(card="ELMS-1", pr=10, *, status="done", repo=REPO, order="", ts="2026-12-30T10:00:00+03:00"):
    return {
        "card_key": card,
        "status": "ok",
        "timestamp_tsi": ts,
        "order": order,
        "result": {"structured_output": {
            "card": card, "status": status, "pr_url": f"https://github.com/{repo}/pull/{pr}",
        }},
    }


def test_merged_pr_marks_linked_card_done_once_with_link(tmp_path):
    client = FakeKaneo()
    state = tmp_path / "sync.json"
    links = KS.collect_links([], [dispatch()])
    pending = KS.sync_merged_cards(links, client=client, merged_prs=lambda repo: set(), state_path=state)
    assert pending["moved"] == []
    assert client.tasks["ELMS-1"]["status"] == "to-do"

    out = KS.sync_merged_cards(links, client=client, merged_prs=lambda repo: {10}, state_path=state)
    url = f"https://github.com/{REPO}/pull/10"
    assert out == {"moved": [{"card": "ELMS-1", "pr_url": url}], "errors": []}
    assert client.tasks["ELMS-1"]["status"] == "done"
    assert len(client.comments) == 1 and url in client.comments[0][1]

    # A later deliberate reopening is not overwritten by the same old merge.
    client.tasks["ELMS-1"]["status"] = "in-progress"
    again = KS.sync_merged_cards(links, client=client, merged_prs=lambda repo: {10}, state_path=state)
    assert again["moved"] == []
    assert client.moves == [("ELMS-1", "done")]
    assert len(client.comments) == 1


def test_sync_preserves_archived_owner_decision_epic_and_reused_cards(tmp_path):
    client = FakeKaneo()
    links = [
        {"card": "ELMS-1", "repo": REPO, "pr": 10, "task_id": "another-task"},
        {"card": "ELMS-2", "repo": REPO, "pr": 11},
        {"card": "ELMS-3", "repo": REPO, "pr": 12},
        {"card": "ELMS-4", "repo": REPO, "pr": 13},
        {"card": "PLT-1", "repo": REPO, "pr": 14},
    ]
    out = KS.sync_merged_cards(links, client=client, merged_prs=lambda r: {10, 11, 12, 13, 14},
                               state_path=tmp_path / "s.json")
    assert out == {"moved": [], "errors": []}
    assert client.moves == [] and client.comments == []


def test_failed_kaneo_or_github_call_is_retried(tmp_path):
    client = FakeKaneo()
    state = tmp_path / "s.json"
    links = KS.collect_links([{"status": "merged", "repo": REPO, "pr_number": 10, "card_key": "ELMS-1"}], [])

    def unavailable(repo):
        raise RuntimeError("unavailable")

    out = KS.sync_merged_cards(links, client=client, merged_prs=unavailable, state_path=state)
    assert out["errors"] and not client.moves
    client.fail_move = True
    out = KS.sync_merged_cards(links, client=client, merged_prs=lambda r: {10}, state_path=state)
    assert out["errors"] == ["ELMS-1: status change failed"]
    assert not client.comments
    client.fail_move = False
    out = KS.sync_merged_cards(links, client=client, merged_prs=lambda r: {10}, state_path=state)
    assert len(out["moved"]) == 1


def test_collect_links_ignores_blocked_reverted_mismatched_and_superseded(tmp_path):
    order = tmp_path / "order.md"
    order.write_text(f"ORDERS v2\nCard: ELMS-1\nRepository: {REPO}\nTaskId: task1\n\nWork\n")
    assert KS.collect_links([], [dispatch(order=str(order))]) == [
        {"card": "ELMS-1", "repo": REPO, "pr": 10, "task_id": "task1"}
    ]
    assert KS.collect_links([], [dispatch(status="blocked")]) == []
    assert KS.collect_links([], [dispatch(repo=OTHER, order=str(order))]) == []
    assert KS.collect_links([{"status": "merged", "repo": REPO, "pr_number": 10, "revert_pr": 11}],
                            [dispatch()]) == []
    assert KS.collect_links([], [dispatch(), dispatch(pr=12, status="blocked", ts="2026-12-31T10:00:00+03:00")]) == []


@pytest.mark.parametrize("pr,expected", [
    ({"headRefName": "feat/elms_103-backlog", "title": "Transfer"}, "ELMS-103"),
    ({"headRefName": "feature/transfer", "title": "feat: transfer (ELMS-6)"}, "ELMS-6"),
    ({"headRefName": "feature/transfer", "title": "ELMS-6 and ELMS-7"}, ""),
    ({"headRefName": "dependabot/pip/elms-6", "title": "bump ELMS-6"}, ""),
    ({"headRefName": "revert/x", "title": 'Revert "ELMS-6"'}, ""),
    ({"headRefName": "feature/transfer", "title": "RFC-9449"}, ""),
])
def test_infer_card_requires_unambiguous_reference(pr, expected):
    assert DS.infer_card(pr, {"ELMS", "PLT"}) == expected


def test_inferred_merge_does_not_close_card_with_newer_work():
    records = [{"status": "merged", "repo": REPO, "pr_number": 10, "card_key": ""}]
    merged = {REPO.lower(): [{"number": 10, "headRefName": "feat/elms-1-transfer", "title": "Transfer",
                              "mergedAt": "2026-12-30T12:00:00Z"}]}
    assert KS.add_inferred_links([], records, [], merged, {"ELMS"})[0]["card"] == "ELMS-1"
    later = dispatch(pr=20, ts="2026-12-31T10:00:00+03:00")
    assert KS.add_inferred_links([], records, [later], merged, {"ELMS"}) == []


def debt(store, *, card="", src=f"{REPO}#10", repo=REPO, finding="gate_b:ci_failed", gate="gate_b"):
    return store.record_debt(family="CBDC", repo=repo, card_key=card, gate=gate, finding=finding,
                             severity="major", src_ref=src)


def make_order(tmp_path, *, card="ELMS-103", extra=""):
    p = tmp_path / "order.md"
    p.write_text(f"ORDERS v2\nCard: {card}\nFamily: CBDC\nRepository: {REPO}\n"
                 f"Band: S1\nCapabilityTier: low\nEffort: low\n{extra}\nWork\n")
    return {"card_key": card, "order_path": str(p), "repo": REPO, "band": "S1"}


@pytest.mark.parametrize("debt_card,src,debt_repo,extra,expected", [
    ("", f"{REPO}#10", REPO, "", False),                       # unrelated PR in the same repository
    ("ELMS-2", f"{REPO}#10", REPO, "", False),                 # another card
    ("", f"{OTHER}#10", OTHER, "ReworkPr: 10\n", False),       # same PR number, different repository
    ("ELMS-103", f"{REPO}#10", REPO, "", True),                # same card
    ("", f"{REPO}#10", REPO, "ReworkPr: 10\n", True),          # rework of the same PR
    ("", f"{REPO}#10", REPO, f"PullRequest: https://github.com/{REPO}/pull/10\n", True),
    ("", REPO, REPO, "", True),                                # repository-wide debt
    ("", OTHER, OTHER, "", False),
])
def test_dispatch_attaches_only_related_gate_b_debt(tmp_path, monkeypatch, debt_card, src, debt_repo, extra, expected):
    monkeypatch.setattr(CF, "family_floored_slot_busy", lambda *a, **k: False)
    store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    d = debt(store, card=debt_card, src=src, repo=debt_repo)
    order = make_order(tmp_path, extra=extra)
    # Even a legacy order without its own repo field is scoped by the order file.
    order.pop("repo")
    out = CF.attach_open_debt_to_approved_order("CBDC", order, debt_store=store, pr_state=lambda r, n: "open")
    if expected:
        assert out["debt_ids"] == [d["debt_id"]]
        assert out["routing_decision"]["debt_escalation"] is True
    else:
        assert not out.get("debt_ids")
        assert "Debt to clear:" not in pathlib.Path(out["order_path"]).read_text()
    assert [x["debt_id"] for x in store.open_debt_for(family="CBDC")] == [d["debt_id"]]


def test_previous_pr_of_same_card_matches(tmp_path, monkeypatch):
    index = DS.dispatch_links([dispatch(card="ELMS-103", pr=10)])
    monkeypatch.setattr(DS, "known_links", lambda: index)
    store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    d = debt(store)
    assert DS.DebtScope(order=make_order(tmp_path)).matches(d)
    assert not DS.DebtScope(order=make_order(tmp_path, card="ELMS-104")).matches(d)


def test_saved_pr_links_are_incremental(tmp_path, monkeypatch):
    monkeypatch.setattr(DS, "links_path", lambda: tmp_path / "links.json")
    DS.save_links({f"{REPO.lower()}#10": "ELMS-1"})
    DS.save_links({f"{REPO.lower()}#11": "ELMS-2"})
    assert DS.load_saved_links() == {f"{REPO.lower()}#10": "ELMS-1", f"{REPO.lower()}#11": "ELMS-2"}


def test_final_routing_recheck_removes_unrelated_debt_without_unrelated_replacement(tmp_path, monkeypatch):
    store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    unrelated = debt(store, src=f"{REPO}#10")
    other = debt(store, src=f"{REPO}#11")
    monkeypatch.setitem(CF._RUNTIME_HOOKS, "debt_store", store)
    monkeypatch.setitem(CF._RUNTIME_HOOKS, "pr_state_lookup", lambda r, n: "open")
    monkeypatch.setitem(DR._HOOKS, "gate_b_history", [])
    monkeypatch.setitem(DR._HOOKS, "gate_a_approvals", {})
    order = make_order(tmp_path)
    decision = MR.compute_routing_decision(card_key="ELMS-103", family="CBDC", role="implementer", band="S1",
                                           debt_ids=[unrelated["debt_id"]])
    payload = {**order, "family": "CBDC", "debt_ids": [unrelated["debt_id"]]}
    out = DR.recheck_routing_debt(payload, decision)
    assert not out.get("debt_ids")
    assert out.get("debt_escalation") is False
    assert other["debt_id"] not in str(out)

    related = debt(store, card="ELMS-103", src=f"{REPO}#12")
    decision2 = MR.compute_routing_decision(card_key="ELMS-103", family="CBDC", role="implementer", band="S1",
                                            debt_ids=[related["debt_id"]])
    kept = DR.recheck_routing_debt({**order, "family": "CBDC", "debt_ids": [related["debt_id"]]}, decision2)
    assert kept["debt_ids"] == [related["debt_id"]]


def test_scheduled_sweep_runs_sync_but_paused_and_explicit_sweeps_do_not(tmp_path, monkeypatch):
    from orchestrator import config as C

    env = dict(C.gate_b_prod_env())
    env.update({"ledger_path": str(tmp_path / "ledger.jsonl"),
                "decision_store_path": str(tmp_path / "decisions.json"), "paused": False})
    monkeypatch.setattr(GBP._cfg_mod, "gate_b_prod_env", lambda *a, **k: env)
    monkeypatch.setattr(GBP._cfg_mod, "load", lambda *a, **k: {})
    monkeypatch.setattr(GBP, "_collect_live_open_prs", lambda *a, **k: [])
    calls = []

    def sync(cfg, **kwargs):
        calls.append(kwargs)
        return {"moved": [], "errors": []}

    monkeypatch.setitem(GBP._GATE_B_HOOKS, "kaneo_merge_sync", sync)
    monkeypatch.setitem(GBP._GATE_B_HOOKS, "debt_store", DE.DebtLedgerStore(tmp_path / "debt.jsonl"))
    assert "kaneo_sync" not in GBP.gate_b_production_sweep_activity({"paused": True})
    assert "kaneo_sync" not in GBP.gate_b_production_sweep_activity({"paused": False, "prs": []})
    assert calls == []
    out = GBP.gate_b_production_sweep_activity({"paused": False})
    assert len(calls) == 1 and out["kaneo_sync"] == {"moved": [], "errors": []}

    def fail(cfg, **kwargs):
        raise RuntimeError("kaneo unavailable")

    monkeypatch.setitem(GBP._GATE_B_HOOKS, "kaneo_merge_sync", fail)
    out = GBP.gate_b_production_sweep_activity({"paused": False})
    assert out["mode"] == "production"
    assert "kaneo unavailable" in json.dumps(out["kaneo_sync"])


def test_live_sync_reads_gate_b_merges_through_github_app(tmp_path, monkeypatch):
    from orchestrator import config as C
    from orchestrator import kaneo_assign as K
    from orchestrator import vm_dispatch as V

    ledger = GBP.GateBProductionLedger(tmp_path / "ledger.jsonl")
    ledger.append({"status": "merged", "repo": REPO, "pr_number": 10, "card_key": ""})
    client = FakeKaneo()
    kaneo = {"expected_owners": {"project": {"project": "ELMS"}}}
    monkeypatch.setattr(V, "_load_idempotency_store", lambda p: {})
    monkeypatch.setattr(C, "chief_feed_env", lambda: {"kaneo_base_url": "http://localhost"})
    monkeypatch.setattr(CF, "_resolve_kaneo_api_key", lambda env: "test")
    monkeypatch.setattr(V, "_vm_kaneo_transport", lambda base, key: None)
    monkeypatch.setattr(K, "KaneoClient", lambda cfg, transport=None: client)
    calls = []

    def gh(cmd, timeout=30):
        calls.append(cmd)
        return 0, json.dumps([{"number": 10, "state": "MERGED", "title": "Transfer (ELMS-1)",
                               "headRefName": "feat/elms-1-transfer", "mergedAt": "2026-12-30T12:00:00Z"}]), ""

    monkeypatch.setattr(GBP, "_default_gh_runner", gh)
    out = KS.run_live_sync({"kaneo": kaneo}, ledger=ledger, gh_bin="gh-app")
    assert out["moved"] == [{"card": "ELMS-1", "pr_url": f"https://github.com/{REPO}/pull/10"}]
    assert calls[0][0] == "gh-app"
    assert "writes_enabled" not in kaneo
    calls.clear()
    assert KS.run_live_sync({"kaneo": kaneo}, ledger=ledger, gh_bin="gh-app") == {"moved": [], "errors": []}
    assert calls == []


def test_persisted_dispatch_and_pr_links_feed_debt_scoping(tmp_path, monkeypatch):
    from orchestrator import config as C
    from orchestrator import test_isolation

    state = tmp_path / "dispatch.json"
    state.write_text(json.dumps({"a": dispatch(card="ELMS-1", pr=10)}))
    monkeypatch.setattr(test_isolation, "under_test", lambda: False)
    monkeypatch.setattr(C, "cfg", lambda: {"vm_dispatch": {"state_file": str(state)}})
    monkeypatch.setattr(DS, "links_path", lambda: tmp_path / "links.json")
    DS.save_links({f"{REPO.lower()}#11": "ELMS-2"})
    assert DS.known_links() == {
        (REPO.lower(), 10): {"ELMS-1"},
        (REPO.lower(), 11): {"ELMS-2"},
    }


def test_legacy_pipe_separated_header_scopes_debt():
    scope = DS.DebtScope(text=f"ORDERS v2 | Family: chief-plt | Repository: {REPO} | Card: ELMS-1")
    assert scope.repo == REPO.lower()
    assert scope.card == "ELMS-1"
    assert scope.matches({"gate": "gate_b", "repo": REPO, "src_ref": "", "card_key": ""})
