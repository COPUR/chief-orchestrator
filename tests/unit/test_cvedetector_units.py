"""Unit tests for orchestrator.cvedetector (read-only client for huseyinbabal/cvedetector's HTTP API). Written first."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import canary, cvedetector as cd

CFG = {"enabled": True, "base_url": "http://127.0.0.1:1", "block_kev": True, "block_severities": ["critical"], "review_severities": ["high"]}
PAGE = json.dumps({"total": 3, "items": [
    {"id": "CVE-2026-0001", "product": "nginx", "severity": "critical", "kev": True, "epss": 0.91, "fixable": True, "images": 2, "workloads": 1, "clusters": 1},
    {"id": "CVE-2026-0002", "product": "redis", "severity": "high", "kev": False, "epss": 0.1, "fixable": False, "images": 1, "workloads": 1, "clusters": 1},
    {"id": "CVE-2026-0003", "product": "grafana", "severity": "medium", "images": 1, "workloads": 1, "clusters": 1}]})


def test_parse_cves_defaults_missing_fields():
    items = cd.parse_cves(PAGE)
    assert [i["id"] for i in items] == ["CVE-2026-0001", "CVE-2026-0002", "CVE-2026-0003"]
    assert items[0]["kev"] is True and items[2]["kev"] is False and items[2]["epss"] == 0.0 and items[2]["fixable"] is False


def test_parse_cves_rejects_non_page():
    with pytest.raises(ValueError):
        cd.parse_cves('{"nope": 1}')


def test_new_items_by_id_and_product():
    stable, canary_items = cd.parse_cves(PAGE)[1:], cd.parse_cves(PAGE)
    assert [i["id"] for i in cd.new_items(stable, canary_items)] == ["CVE-2026-0001"]


def test_evaluate_blocks_new_kev_and_critical_reviews_high():
    r = cd.evaluate(CFG, cd.parse_cves(PAGE))
    assert not r["ok"] and {v["code"] for v in r["violations"]} == {"new_kev", "new_critical"}
    assert [i["id"] for i in r["review"]] == ["CVE-2026-0002"]


def test_evaluate_clean_and_disabled():
    assert cd.evaluate(CFG, cd.parse_cves(PAGE)[1:])["ok"]
    r = cd.evaluate({**CFG, "enabled": False}, [])
    assert r["ok"] and r["status"] == "not_configured"      # canary stage of app stacks only: absence is recorded, never faked


def test_fetch_unreachable_is_error_not_pass():
    r = cd.fetch_cves(CFG["base_url"], timeout=1)
    assert r["status"] == "unreachable" and r["items"] == []


def test_canary_gate_unreachable_blocks_when_required():
    r = cd.canary_gate({**CFG, "require": True}, "stable", "canary")
    assert r["ok"] is False and r["violations"][0]["code"] == "cvedetector_unreachable"
    soft = cd.canary_gate(CFG, "stable", "canary")
    assert soft["ok"] is True and soft["status"] == "unreachable"


def test_gate_result_feeds_canary_rollback():
    stats = {"kpi_met": {"v1": 1.0, "v2": 1.0}}
    assert canary.evaluate(stats, security_blocked=not cd.evaluate(CFG, cd.parse_cves(PAGE))["ok"])["action"] == "rollback"


def test_policy_ships_cvedetector_disabled_by_default():
    from orchestrator import activities as A
    c = A.load_policy("DEN")["cvedetector"]
    assert c["enabled"] is False and c["block_kev"] is True and cd.canary_gate(c, "s", "c")["status"] == "not_configured"
