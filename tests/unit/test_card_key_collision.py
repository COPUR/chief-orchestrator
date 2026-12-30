
"""Card keys allocated by the BA generator and cap-rework planner are never reused."""
import json
from pathlib import Path

import yaml

from orchestrator import chief_feed as CF, config as CFG


def _setup(tmp_path):
    refs = Path(CFG.ROOT) / "config/ba-choreography-refs.yaml"
    orders = tmp_path / "orders"
    orders.mkdir()
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    return refs, orders, approvals


def _generate(refs, orders, approvals, creator, family="PLT-BA", **kw):
    return CF.generate_ba_mvp_iteration(
        family=family, ba_refs_path=refs, intake_dir=orders, approvals_path=approvals,
        require_kaneo=True, kaneo_creator=creator, open_prs_fetcher=lambda repo: [], **kw
    )


def _seq_creator(keys):
    it = iter(keys)
    calls = []

    def creator(**kw):
        k = next(it)
        calls.append(k)
        return {"card_key": k, "task_id": "task-" + k.lower()}

    creator.calls = calls
    return creator


def test_ba_generator_skips_key_already_used_by_intake_idea_order(tmp_path):
    refs, orders, approvals = _setup(tmp_path)
    (orders / "50-plt-793-idea-v-draft.md").write_text("ORDERS v2\nCard: PLT-793\nFamily: PLT\n")
    creator = _seq_creator(["PLT-793", "PLT-794"])
    res = _generate(refs, orders, approvals, creator)
    assert res["status"] == "submitted_to_gate_a", res
    assert res["card_key"] == "PLT-794"
    assert creator.calls == ["PLT-793", "PLT-794"]
    assert "Card: PLT-793\n" in (orders / "50-plt-793-idea-v-draft.md").read_text()
    assert not list(orders.glob("ba-mvp-plt-ba-plt_793*"))


def test_ba_generator_skips_key_found_only_in_filename_or_quarantine(tmp_path):
    refs, orders, approvals = _setup(tmp_path)
    (orders / "ba-mvp-plt-ba-plt_793.card.md").write_text("# companion\n")
    q = tmp_path / "intake-quarantine"
    q.mkdir()
    (q / "old-plt-794.md").write_text("ORDERS v2\n")
    creator = _seq_creator(["PLT-793", "PLT-794", "PLT-795"])
    res = _generate(refs, orders, approvals, creator)
    assert res["card_key"] == "PLT-795", res


def test_ba_generator_skips_key_recorded_in_approvals(tmp_path):
    refs, orders, approvals = _setup(tmp_path)
    approvals.write_text(json.dumps({"PLT-793": {"order_sha256": "a" * 64}}))
    creator = _seq_creator(["PLT-793", "PLT-794"])
    res = _generate(refs, orders, approvals, creator)
    assert res["card_key"] == "PLT-794", res


def test_collect_used_card_keys_reads_feed_ledger_for_live_intake(tmp_path, monkeypatch):
    orders = tmp_path / "orders"
    orders.mkdir()
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"card_keys": ["PLT-793"], "attempt_keys": ["DEN-42:abc"], "outage_requeue": {"OPF-7": {}}}))
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders))
    monkeypatch.setenv("CHIEF_FEED_LEDGER_PATH", str(ledger))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals))
    used = CF.collect_used_card_keys(orders)
    assert {"PLT-793", "DEN-42", "OPF-7"} <= used


def test_allocator_skips_key_held_by_another_kaneo_task(tmp_path):
    orders = tmp_path / "orders"
    orders.mkdir()
    creator = _seq_creator(["PLT-793", "PLT-794"])
    res = CF.allocate_unique_card_key(
        creator, family="PLT", project="PLT", title="t", description="d", intake_dir=orders,
        kaneo_lister=lambda project, exclude_task_id="": {"PLT-793", "PLT-700"},
    )
    assert res["card_key"] == "PLT-794"
    assert res["rejected_colliding_keys"] == ["PLT-793"]


def test_allocator_fails_closed_when_every_key_collides(tmp_path):
    orders = tmp_path / "orders"
    orders.mkdir()
    (orders / "x.md").write_text("Card: PLT-5\n")
    creator = lambda **kw: {"card_key": "PLT-5", "task_id": "t"}
    try:
        CF.allocate_unique_card_key(creator, family="PLT", project="PLT", title="t", description="d", intake_dir=orders)
    except RuntimeError as exc:
        assert "colliding" in str(exc)
    else:
        raise AssertionError("expected fail-closed allocation")


def test_kaneo_listing_excludes_just_created_task_and_pages():
    pages = {
        1: {"data": {"columns": [{"tasks": [{"id": "a", "number": 793}, {"id": "new", "number": 794}]}]}, "pagination": {"totalPages": 2}},
        2: {"data": {"columns": [{"tasks": [{"id": "b", "number": 12}]}]}, "pagination": {"totalPages": 2}},
    }

    def transport(method, url, body, headers):
        page = int(url.split("page=")[1].split("&")[0])
        return 200, pages[page]

    cfg = {"kaneo_project_map": {"PLT": "pid"}, "kaneo_api_key": "k", "kaneo_base_url": "http://kaneo.invalid"}
    keys = CF.list_kaneo_project_card_keys("PLT", exclude_task_id="new", env_cfg=cfg, transport=transport)
    assert keys == {"PLT-793", "PLT-12"}
