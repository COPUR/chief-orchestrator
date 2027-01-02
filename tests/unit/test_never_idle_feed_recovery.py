"""Tests for never-idle next BA increments, unroutable legacy order skip, and T4 xhigh effort map."""

from __future__ import annotations

import asyncio
import json
import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_every_active_family_has_novel_second_increment_when_first_feature_exists():
    from orchestrator import chief_feed as cf

    refs_path = ROOT / "config" / "ba-choreography-refs.yaml"
    res = cf.verify_ba_refs_ids(refs_path)
    # CBDC explicitly has no complete specification; every other configured mapping must still verify.
    assert len(res.get("missing_specs", [])) == 1, res
    assert res["errors"] == res["missing_specs"], res
    assert res["missing_specs"][0].startswith("CBDC: spec missing for use_case_id UC-CB-03")
    assert not res["ok"]

    data = yaml.safe_load(refs_path.read_text(encoding="utf-8"))
    fams = data["families"]
    for fam in ("PLT", "DEN", "CON", "OPF", "MSF", "LEND"):
        meta = fams[fam]
        incs = meta.get("increments") or []
        assert len(incs) >= 2, f"{fam} needs >=2 concrete increments to prevent ba_no_novel_increment idle"
        first_slug = incs[0]["slug"]
        picked, status = cf._select_concrete_increment(meta, existing_feature_slugs={f"{first_slug}.feature"})
        assert status == "ok" and picked and picked["slug"] != first_slug, (
            f"{fam} failed to select novel second increment when {first_slug}.feature exists: status={status}"
        )


def test_chief_feed_next_approved_order_skips_unscored_legacy_order_when_debt_exists(tmp_path, monkeypatch):
    from orchestrator import chief_feed as cf
    from orchestrator import config as cfg_mod
    from orchestrator import debt_escalation as de

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    ledger_path = hold_dir / "ledger.json"

    legacy = orders_dir / "plt-187-legacy.md"
    legacy.write_text("ORDERS v2 | Family: chief-plt | Repository: COPUR/chief-orchestrator | Card: PLT-187\nCard: PLT-187\nDeliver: legacy\n", encoding="utf-8")

    modern = orders_dir / "plt-280-modern.md"
    modern.write_text("ORDERS v2 | Family: chief-plt | Repository: COPUR/chief-orchestrator | Card: PLT-280\nCard: PLT-280\nBand: S3\nDeliver: modern\n", encoding="utf-8")

    import hashlib
    approvals = tmp_path / "approvals.json"
    approvals.write_text(json.dumps({
        "PLT-187": {"card_key": "PLT-187", "approved_by": "Engineering Lead", "approved_at": "2026-12-29T20:00:00+03:00", "order_path": str(legacy), "order_sha256": hashlib.sha256(legacy.read_bytes()).hexdigest(), "verdict": "approved"},
        "PLT-280": {"card_key": "PLT-280", "approved_by": "Engineering Lead", "approved_at": "2026-12-29T20:05:00+03:00", "order_path": str(modern), "order_sha256": hashlib.sha256(modern.read_bytes()).hexdigest(), "verdict": "approved"},
    }), encoding="utf-8")

    debt_store = de.DebtLedgerStore(tmp_path / "debt.jsonl")
    debt_store.record_debt(family="PLT", repo="COPUR/chief-orchestrator", card_key="PLT-175", gate="gate_b", finding="gate_b:not_mergeable", severity="major", src_ref="COPUR/chief-orchestrator#175")
    from orchestrator import debt_scope
    monkeypatch.setattr(debt_scope, "known_links", lambda: {
        ("copur/chief-orchestrator", 175): {"PLT-187", "PLT-280"}
    })

    base_env = cfg_mod.chief_feed_env()
    monkeypatch.setattr(cfg_mod, "chief_feed_env", lambda *a, **k: {
        **base_env,
        "orders_dir": str(orders_dir),
        "approvals_path": str(approvals),
        "hold_dir": str(hold_dir),
        "ledger_path": str(ledger_path),
    })
    monkeypatch.setattr(cf, "_read_open_debts", lambda fam, repo, debt_store=None: debt_store.open_debt_for(family=fam, repo=repo) if debt_store else [{"debt_id": "DEBT-PLT-1", "family": "PLT", "repo": "COPUR/chief-orchestrator", "gate": "gate_b", "finding": "gate_b:not_mergeable", "severity": "major", "status": "open"}])

    nxt = asyncio.run(cf.chief_feed_next_approved_order("PLT", board_seen_card_keys=[], board_seen_attempt_keys=[]))
    assert nxt is not None, "expected chief_feed_next_approved_order to skip unscored PLT-187 and pick scored PLT-280"
    assert nxt["card_key"] == "PLT-280"
    assert nxt["routing_decision"]["tier"] == "T4"
    assert nxt["routing_decision"]["concrete_model"] == "gemini-4-neon-xhigh"
    assert nxt["routing_decision"]["effort"] == "xhigh"


def test_tier_effort_map_max_is_xhigh():
    from orchestrator import config as cfg_mod

    assert cfg_mod.chief_feed_env()["tier_effort_map"]["max"] == "xhigh"
