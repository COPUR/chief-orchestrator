"""RED->GREEN tests for BA increment dedupe guard, per-family open PR cap, and Gate B conflict skip."""
from __future__ import annotations

import json
from pathlib import Path

import yaml


def _make_refs(tmp_path: Path) -> Path:
    refs = {
        "families": {
            "DEN": {
                "repo": "COPUR/daily-ev-news-agent",
                "kaneo_project": "DEN",
                "repo_language": "python",
                "feature_dir": "features/den",
                "increments": [
                    {
                        "slug": "ev_news_source_dedup_guard",
                        "title": "EV news source dedup guard",
                        "use_case_id": "UC-DEN-01",
                        "feature_set_id": "DEN-FS-01",
                        "feature_id": "DEN-F01",
                        "story_points": 3,
                    },
                    {
                        "slug": "ev_news_feed_freshness_sla_guard",
                        "title": "EV news feed freshness SLA guard",
                        "use_case_id": "UC-DEN-02",
                        "feature_set_id": "DEN-FS-02",
                        "feature_id": "DEN-F02",
                        "story_points": 3,
                    },
                ],
            }
        }
    }
    p = tmp_path / "ba-refs.yaml"
    p.write_text(yaml.safe_dump(refs), encoding="utf-8")
    return p


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "specs.md").write_text(
        "UC-DEN-01 DEN-FS-01 DEN-F01\nUC-DEN-02 DEN-FS-02 DEN-F02\n", encoding="utf-8"
    )
    (repo / "features" / "den").mkdir(parents=True)
    return repo


def test_ba_generator_skips_increment_already_open_as_pr(tmp_path):
    from orchestrator import chief_feed as cf
    from orchestrator import debt_escalation as de

    refs_p = _make_refs(tmp_path)
    repo = _make_repo(tmp_path)
    intake = tmp_path / "intake"
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")
    debt = de.DebtLedgerStore(tmp_path / "debt.jsonl")

    open_prs = [
        {
            "number": 107,
            "title": "feat(DEN-136): EV news source dedup guard",
            "headRefName": "feature/den_136-ev_news_source_dedup_guard",
        },
        {
            "number": 108,
            "title": "feat(DEN-137): EV news feed freshness SLA guard",
            "headRefName": "feature/den_137-ev_news_feed_freshness_sla_guard",
        },
    ]
    res = cf.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=refs_p,
        intake_dir=intake,
        approvals_path=approvals,
        family_repo_root=repo,
        require_family_checkout=True,
        debt_store=debt,
        open_prs_fetcher=lambda _repo: open_prs,
        max_open_prs=5,
        kaneo_creator=lambda **kw: {"card_key": "DEN-199", "task_id": "t-199"},
    )
    assert res["status"] == "ba_no_novel_increment"
    assert res["route_via_gate_a"] is False
    assert list(intake.glob("ba-mvp-den-*.md")) == []


def test_ba_generator_skips_increment_already_in_flight_in_intake(tmp_path):
    from orchestrator import chief_feed as cf
    from orchestrator import debt_escalation as de

    refs_p = _make_refs(tmp_path)
    repo = _make_repo(tmp_path)
    intake = tmp_path / "intake"
    intake.mkdir()
    # Approved & dispatched draft already exists in intake (even if feature file isn't on main yet)
    existing = intake / "ba-mvp-den-den_136.md"
    existing.write_text(
        "ORDERS v2\nCard: DEN-136\nFamily: DEN\nFeatureId: DEN-F01\n"
        "Gherkin: features/den/ev_news_source_dedup_guard.feature\n"
        "Scope: EV news source dedup guard.\n",
        encoding="utf-8",
    )
    import hashlib
    sha = hashlib.sha256(existing.read_bytes()).hexdigest()
    approvals = tmp_path / "approvals.json"
    approvals.write_text(json.dumps({"DEN-136": {"order_sha256": sha}}), encoding="utf-8")
    debt = de.DebtLedgerStore(tmp_path / "debt.jsonl")

    res = cf.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=refs_p,
        intake_dir=intake,
        approvals_path=approvals,
        family_repo_root=repo,
        require_family_checkout=True,
        debt_store=debt,
        open_prs_fetcher=lambda _repo: [],
        max_open_prs=3,
        kaneo_creator=lambda **kw: {"card_key": "DEN-137", "task_id": "t-137"},
    )
    assert res["status"] == "submitted_to_gate_a"
    assert res["card_key"] == "DEN-137"
    assert "ev_news_feed_freshness_sla_guard" in Path(res["order_path"]).read_text(encoding="utf-8")


def test_ba_generator_enforces_per_family_open_pr_cap(tmp_path):
    from orchestrator import chief_feed as cf
    from orchestrator import debt_escalation as de

    refs_p = _make_refs(tmp_path)
    repo = _make_repo(tmp_path)
    intake = tmp_path / "intake"
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")
    debt = de.DebtLedgerStore(tmp_path / "debt.jsonl")

    open_prs = [
        {"number": 1, "title": "other pr 1", "headRefName": "feat/other-1"},
        {"number": 2, "title": "other pr 2", "headRefName": "feat/other-2"},
        {"number": 3, "title": "other pr 3", "headRefName": "feat/other-3"},
    ]
    res = cf.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=refs_p,
        intake_dir=intake,
        approvals_path=approvals,
        family_repo_root=repo,
        require_family_checkout=True,
        debt_store=debt,
        open_prs_fetcher=lambda _repo: open_prs,
        max_open_prs=3,
        kaneo_creator=lambda **kw: {"card_key": "DEN-200", "task_id": "t-200"},
    )
    assert res["status"] == "ba_open_pr_cap_reached"
    assert res["open_pr_count"] == 3
    assert res["max_open_prs"] == 3
    assert res["route_via_gate_a"] is False


def test_gate_b_stops_retrying_already_skipped_conflicting_pr_head(tmp_path):
    from orchestrator import debt_escalation as de
    from orchestrator import gate_b_prod as gbp

    store = gbp.GateBDecisionStore(tmp_path / "decisions.json")
    ledger = gbp.GateBProductionLedger(tmp_path / "ledger.jsonl")
    debt = de.DebtLedgerStore(tmp_path / "debt.jsonl")
    comments = []
    escalations = []

    pr = {
        "repo": "COPUR/chief-orchestrator",
        "pr_number": 175,
        "head_sha": "2a30eccb90",
        "card_key": "PLT-276",
        "owning_chief": "PLT",
        "ci_status": "green",
        "mergeable": False,
        "audit": {"marker": True, "sha": "2a30eccb90", "auditor": "reviewer-a", "verdict": "PASS", "coverage_ok": True, "integrity_ok": True},
        "coverage_bundle_pct": 90.0,
        "coverage_modules": {},
        "manifest_intact": True,
        "gherkin_ok": True,
        "repo_language": "python",
        "dep_adoption_ok": True,
    }
    first = gbp.evaluate_and_merge_pr_prod(
        pr=pr,
        held_prs=set(),
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: "2a30eccb90",
        merger=lambda r, n, s: {"merged": True},
        pr_commenter=lambda r, n, m: comments.append(m),
        rework_escalator=lambda f, rec: escalations.append(rec),
        debt_store=debt,
        nonblocking_gates=True,
    )
    assert first["status"] == "not_mergeable_skipped"
    assert len(debt.open_debt_for(family="PLT")) == 1
    assert len(escalations) == 1

    second = gbp.evaluate_and_merge_pr_prod(
        pr=pr,
        held_prs=set(),
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: "2a30eccb90",
        merger=lambda r, n, s: {"merged": True},
        pr_commenter=lambda r, n, m: comments.append(m),
        rework_escalator=lambda f, rec: escalations.append(rec),
        debt_store=debt,
        nonblocking_gates=True,
    )
    assert second["status"] == "idempotent_replay"
    assert len(escalations) == 1
    assert len(comments) == 1


def test_ba_generator_respects_pause_flag_and_fails_closed_on_pr_check_error(tmp_path, monkeypatch):
    from orchestrator import chief_feed as cf
    from orchestrator import debt_escalation as de

    refs_p = _make_refs(tmp_path)
    repo = _make_repo(tmp_path)
    intake = tmp_path / "intake"
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")
    debt = de.DebtLedgerStore(tmp_path / "debt.jsonl")

    monkeypatch.setenv("CHIEF_FEED_BA_PAUSED", "1")
    paused = cf.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=refs_p,
        intake_dir=intake,
        approvals_path=approvals,
        family_repo_root=repo,
        require_family_checkout=True,
        debt_store=debt,
        open_prs_fetcher=lambda _repo: [],
    )
    assert paused["status"] == "ba_generation_paused"
    assert paused["route_via_gate_a"] is False

    monkeypatch.delenv("CHIEF_FEED_BA_PAUSED", raising=False)
    def _boom(_repo):
        raise RuntimeError("gh unavailable")

    err = cf.generate_ba_mvp_iteration(
        family="DEN",
        ba_refs_path=refs_p,
        intake_dir=intake,
        approvals_path=approvals,
        family_repo_root=repo,
        require_family_checkout=True,
        debt_store=debt,
        open_prs_fetcher=_boom,
    )
    assert err["status"] == "ba_open_pr_check_failed"
    assert err["route_via_gate_a"] is False
