"""PLT-BA and BDAT-BA are active architecture feeds with verified, distinct backlogs."""
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from orchestrator import chief_feed as CF, config as CFG, worker as W
from orchestrator.gate_a_automation import RepoRegistry


@pytest.mark.parametrize("family", ["PLT-BA", "BDAT-BA"])
def test_architecture_feed_generates_verified_work_without_writing_shared_checkout(tmp_path, monkeypatch, family):
    refs = Path(CFG.ROOT) / "config/ba-choreography-refs.yaml"
    meta = yaml.safe_load(refs.read_text())["families"][family]
    shared = tmp_path / "shared"
    shared.mkdir()
    staged = tmp_path / "staged"
    monkeypatch.setattr(CFG, "isolated_ba_spec_root", lambda fam: staged / fam)
    orders = tmp_path / "orders"
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    counter = iter(range(900, 920))

    def generate():
        return CF.generate_ba_mvp_iteration(
            family=family, ba_refs_path=refs, intake_dir=orders, approvals_path=approvals,
            family_repo_root=shared, require_family_checkout=True, require_kaneo=True,
            kaneo_creator=lambda **kw: {"card_key": f"PLT-{next(counter)}", "task_id": "task"},
            open_prs_fetcher=lambda repo: [],
        )

    verified = CF.verify_ba_refs_ids(refs, family_repo_roots={family: shared}, family=family)
    assert verified["ok"], verified
    assert verified["families"] == [family]
    import hashlib, json
    approved = {}
    titles = []
    for _ in range(4):
        result = generate()
        assert result["status"] == "submitted_to_gate_a", result
        order = Path(result["order_path"])
        text = order.read_text()
        assert f"Family: {family}\n" in text
        assert f"Repository: {meta['repo']}\n" in text
        assert staged in Path(result["feature_path"]).parents
        approved[result["card_key"]] = {"order_sha256": hashlib.sha256(order.read_bytes()).hexdigest()}
        approvals.write_text(json.dumps(approved))
        titles.append(next(line for line in text.splitlines() if line.startswith("Scope:")))
        registry = RepoRegistry.from_orchestrator_yaml(Path(CFG.ROOT) / "config/orchestrator.yaml")
        assert registry.validate(result["card_key"], family, meta["repo"]) == (True, "ok")
    assert len(set(titles)) == 4
    assert list(shared.iterdir()) == []


def test_architecture_feeds_fail_when_committed_specification_is_missing(tmp_path):
    refs = Path(CFG.ROOT) / "config/ba-choreography-refs.yaml"
    data = yaml.safe_load(refs.read_text())
    data["families"]["PLT-BA"]["increments"][0]["feature_id"] = "BA-F999"
    changed = tmp_path / "refs.yaml"
    changed.write_text(yaml.safe_dump(data))
    result = CF.verify_ba_refs_ids(changed, family_repo_roots={"PLT-BA": tmp_path}, family="PLT-BA")
    assert not result["ok"]
    assert any("BA-F999" in e for e in result["errors"])


def test_platform_feed_does_not_pick_up_platform_architecture_drafts(tmp_path):
    p = tmp_path / "ba-mvp-plt-ba-plt_900.md"
    p.write_text("ORDERS v2\nCard: PLT-900\nFamily: PLT-BA\nFeatureId: BA-F01\nGherkin: a.feature\nScope: architecture\n")
    assert CF._find_pending_ba_draft(tmp_path, "plt", None) is None
    assert CF._collect_in_flight_ba_keys(tmp_path, "PLT") == (set(), set())
    assert CF._family_mapping_fields(tmp_path, "PLT") == {}
    assert CF._find_pending_ba_draft(tmp_path, "plt-ba", None) == (p, "PLT-900")


def test_architecture_schedules_are_active_and_served_by_platform_worker():
    env = CFG.chief_feed_env({})
    active = CF.resolve_active_feed_families(env)
    assert {"PLT-BA", "BDAT-BA"} <= set(active)
    explicit = CFG.chief_feed_env({"CHIEF_FEED_FAMILIES": "DEN"})
    assert CF.resolve_active_feed_families(explicit) == ("DEN",)
    with patch.object(W, "Worker", side_effect=lambda client, **kw: kw["task_queue"]):
        for queue, extra in [("chief-plt", ["chief-plt-ba", "chief-bdat-ba"]), ("chief-den", [])]:
            workers = W.build_workers(MagicMock(), {"worker": {"queue": queue}, "intake": {}},
                                      ex=MagicMock(), serve_architecture_feeds=True)
            assert workers == [queue] + extra
