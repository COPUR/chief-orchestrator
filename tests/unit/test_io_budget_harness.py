"""RED-first unit and integration contract tests for ORCH-12 (UC-ORCH-BACKLOG / ORCH-F-12): Per-endpoint I/O budget test harness."""
from __future__ import annotations

import builtins
import json
import os
import pathlib
import re
import socket
import sqlite3
import threading

from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "features" / "backlog" / "orch_12.feature"
BUDGETS_PATH = ROOT / "policy" / "io-budgets.json"


def test_orch_12_feature_file_parses_with_traceability():
    assert FEATURE.is_file(), f"missing Gherkin spec: {FEATURE}"
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    feat = doc["feature"]
    tags = {t["name"] for t in feat.get("tags") or []}
    for tag in ("@ORCH-12", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-12"):
        assert tag in tags
    scenarios = [ch["scenario"]["name"] for ch in feat["children"] if ch.get("scenario")]
    assert "ORCH-12 is implemented as described" in scenarios
    assert (
        "Endpoint integration test counts DB, file, network I/O and latency on a seeded mid-size dataset and fails on breach"
        in scenarios
    )
    assert (
        "Budget values load from the single config loader or versioned budget file rather than hardcoded test literals"
        in scenarios
    )
    assert "Pull request raising an I/O budget without written justification is rejected" in scenarios


def test_orch_12_single_loader_config_and_versioned_budget_file(tmp_path):
    from orchestrator import config as C
    from orchestrator import io_budget_harness as IBH

    assert hasattr(C, "io_budget_harness_env")
    cfg = C.io_budget_harness_env(env={})
    assert cfg["enabled"] is True
    assert cfg["budgets_file"].endswith("policy/io-budgets.json")
    assert cfg["default_dataset_min_rows"] == 500
    assert cfg["justification_token"] == "IO-Budget-Justification:"
    assert cfg["min_justification_chars"] == 20

    for bad_env in (
        {"IO_BUDGET_HARNESS_ENABLED": "sometimes"},
        {"IO_BUDGET_FILE": "bad\x00.json"},
        {"IO_BUDGET_MIN_DATASET_ROWS": "5"},
        {"IO_BUDGET_MIN_DATASET_ROWS": "nan"},
        {"IO_BUDGET_MIN_JUSTIFICATION_CHARS": "3"},
        {"IO_BUDGET_MIN_JUSTIFICATION_CHARS": "oops"},
    ):
        with pytest.raises(C.ConfigError):
            C.io_budget_harness_env(env=bad_env)

    # Versioned policy/io-budgets.json exists and loads cleanly without hardcoded test values
    assert BUDGETS_PATH.is_file()
    budgets = IBH.load_endpoint_budgets()
    assert "arena.snapshot" in budgets
    assert "chiefs.ai_inventory.list" in budgets
    inv_budget = IBH.get_endpoint_budget("chiefs.ai_inventory.list")
    assert inv_budget.max_db_queries >= 1
    assert inv_budget.dataset_min_rows >= 500

    # Missing endpoint or malformed budget file fails closed
    with pytest.raises(IBH.IoBudgetConfigError):
        IBH.get_endpoint_budget("nonexistent.endpoint")

    bad_file = tmp_path / "bad-budgets.json"
    bad_file.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "endpoints": {
                    "bad.ep": {
                        "max_db_queries": -1,
                        "max_file_calls": 0,
                        "max_network_calls": 0,
                        "max_latency_ms": 100,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(IBH.IoBudgetConfigError):
        IBH.load_endpoint_budgets(bad_file)

    # AST anti-hardcoding scanner flags hardcoded EndpointIoBudget literals inside test files
    hardcoded_test = tmp_path / "test_bad_hardcoded.py"
    hardcoded_test.write_text(
        "from orchestrator.io_budget_harness import EndpointIoBudget\n"
        "def test_endpoint():\n"
        "    b = EndpointIoBudget('GET /orders', max_db_queries=5, max_file_calls=1, max_network_calls=0, max_latency_ms=200)\n",
        encoding="utf-8",
    )
    clean_test = tmp_path / "test_clean_loader.py"
    clean_test.write_text(
        "from orchestrator.io_budget_harness import get_endpoint_budget\n"
        "def test_endpoint():\n"
        "    b = get_endpoint_budget('chiefs.ai_inventory.list')\n",
        encoding="utf-8",
    )
    findings = IBH.scan_tests_for_hardcoded_budgets([hardcoded_test, clean_test])
    assert len(findings) == 1
    assert findings[0]["file"].endswith("test_bad_hardcoded.py")
    assert findings[0]["line"] == 3


def test_orch_12_seeded_midsize_dataset_datasource_proxy_orm_stats_and_ci_report():
    from orchestrator import io_budget_harness as IBH

    raw_conn = sqlite3.connect(":memory:")
    seeded_rows = IBH.seed_midsize_sqlite_dataset(raw_conn, rows=1000, seed=42)
    assert seeded_rows == 1000

    budget = IBH.get_endpoint_budget("chiefs.ai_inventory.list")

    def paginated_endpoint(db_proxy):
        cur = db_proxy.cursor()
        rows = cur.execute(
            "SELECT order_id, family, amount_cents FROM orders WHERE family = ? ORDER BY order_id LIMIT 25",
            ("PLT",),
        ).fetchall()
        return {"status": 200, "count": len(rows)}

    with IBH.measure_endpoint_io(
        budget,
        db_connection=raw_conn,
        seeded_rows=seeded_rows,
    ) as session:
        resp = paginated_endpoint(session.db)
        assert resp["status"] == 200 and resp["count"] > 0

    res = session.result
    assert res.passed is True
    assert res.db_queries == 1
    assert res.file_calls == 0
    assert res.network_calls == 0
    assert res.seeded_rows == 1000

    # ORM statistics adapter also feeds query counts accurately
    with IBH.measure_endpoint_io(budget, seeded_rows=seeded_rows, enforce=False) as orm_session:
        orm_session.record_orm_stats(query_count=1)
    assert orm_session.result.db_queries == 1
    assert orm_session.result.passed is True

    report = IBH.format_ci_report([res, orm_session.result])
    assert "chiefs.ai_inventory.list" in report
    assert "PASS" in report
    assert "1000" in report
    raw_conn.close()


def test_orch_12_fails_when_db_file_network_latency_or_dataset_budget_exceeded_even_if_functional_green(tmp_path):
    from orchestrator import io_budget_harness as IBH

    budgets_file = tmp_path / "strict-budgets.json"
    budgets_file.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "endpoints": {
                    "orders.summary": {
                        "max_db_queries": 2,
                        "max_file_calls": 0,
                        "max_network_calls": 0,
                        "max_latency_ms": 120.0,
                        "dataset_min_rows": 600,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    budget = IBH.get_endpoint_budget("orders.summary", budgets_path=budgets_file)

    raw_conn = sqlite3.connect(":memory:")
    seeded = IBH.seed_midsize_sqlite_dataset(raw_conn, rows=800, seed=7)
    orig_open = builtins.open
    orig_listdir = os.listdir
    orig_connect = socket.socket.connect

    # 1. N+1 DB queries breach max_db_queries even though functional response is 200 OK
    with pytest.raises(IBH.IoBudgetExceededError, match="db_queries"):
        with IBH.measure_endpoint_io(budget, db_connection=raw_conn, seeded_rows=seeded) as s_db:
            ids = [r[0] for r in s_db.db.execute("SELECT order_id FROM orders LIMIT 5").fetchall()]
            items = [
                s_db.db.execute("SELECT sku FROM order_items WHERE order_id = ?", (oid,)).fetchall()
                for oid in ids
            ]
            assert len(items) == 5  # functional assertion is green!

    # 2. Unexpected file call breaches max_file_calls
    sample_file = tmp_path / "note.txt"
    sample_file.write_text("hello", encoding="utf-8")
    with pytest.raises(IBH.IoBudgetExceededError, match="file_calls"):
        with IBH.measure_endpoint_io(budget, seeded_rows=seeded):
            data = sample_file.read_text(encoding="utf-8")
            _ = os.listdir(tmp_path)
            assert data == "hello"

    # 3. Unexpected network connect breaches max_network_calls (against local ephemeral loopback socket)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    port = srv.getsockname()[1]

    def _accept_once():
        try:
            conn, _ = srv.accept()
            conn.close()
        except OSError:
            pass

    t = threading.Thread(target=_accept_once, daemon=True)
    t.start()
    try:
        with pytest.raises(IBH.IoBudgetExceededError, match="network_calls"):
            with IBH.measure_endpoint_io(budget, seeded_rows=seeded):
                with socket.create_connection(("127.0.0.1", port), timeout=2):
                    pass
    finally:
        srv.close()

    # 4. Latency breach (deterministic clock) fails build even with 0 I/O calls
    ticks = iter([10.0, 10.350])  # 350 ms > 120 ms budget
    with pytest.raises(IBH.IoBudgetExceededError, match="latency_ms"):
        with IBH.measure_endpoint_io(budget, seeded_rows=seeded, clock=lambda: next(ticks)):
            pass

    # 5. Under-seeded dataset fails closed so toy 10-row runs cannot masquerade as scale tests
    with pytest.raises(IBH.IoBudgetExceededError, match="seeded_rows"):
        with IBH.measure_endpoint_io(budget, seeded_rows=10):
            pass

    # Confirm runtime hooks were cleanly restored after exceptions
    assert builtins.open is orig_open
    assert os.listdir is orig_listdir
    assert socket.socket.connect is orig_connect

    # Exercise cursor/connection executemany, executescript, cursor iteration, getattr, and scandir tracking
    extra_budgets_file = tmp_path / "extra-budgets.json"
    extra_budgets_file.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "endpoints": {
                    "demo.extra": {
                        "max_db_queries": 10,
                        "max_file_calls": 5,
                        "max_network_calls": 0,
                        "max_latency_ms": 500.0,
                        "dataset_min_rows": 100,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    generous = IBH.get_endpoint_budget("demo.extra", budgets_path=extra_budgets_file)
    with IBH.measure_endpoint_io(generous, db_connection=raw_conn, seeded_rows=seeded) as s_extra:
        s_extra.db.executescript("CREATE TEMP TABLE t_extra(v INT);")
        s_extra.db.executemany("INSERT INTO t_extra(v) VALUES (?)", [(1,), (2,)])
        cur = s_extra.db.cursor()
        cur.executescript("INSERT INTO t_extra(v) VALUES (3);")
        cur.executemany("INSERT INTO t_extra(v) VALUES (?)", [(4,)])
        vals = [row[0] for row in cur.execute("SELECT v FROM t_extra ORDER BY v")]
        assert vals == [1, 2, 3, 4]
        assert cur.rowcount is not None
        assert s_extra.db.in_transaction is False or s_extra.db.in_transaction is True
        with os.scandir(tmp_path) as entries:
            _ = list(entries)
    assert s_extra.result.db_queries == 5
    assert s_extra.result.file_calls == 1
    assert "FAIL" in IBH.format_ci_report([s_db.result])
    raw_conn.close()


def test_orch_12_pr_budget_increase_requires_written_justification_and_is_idempotent():
    from orchestrator import io_budget_harness as IBH

    base_doc = {
        "schema_version": "1.0",
        "endpoints": {
            "orders.list": {
                "max_db_queries": 2,
                "max_file_calls": 0,
                "max_network_calls": 0,
                "max_latency_ms": 150.0,
                "dataset_min_rows": 500,
            }
        },
    }
    raised_doc = {
        "schema_version": "1.0",
        "endpoints": {
            "orders.list": {
                "max_db_queries": 4,
                "max_file_calls": 0,
                "max_network_calls": 1,
                "max_latency_ms": 200.0,
                "dataset_min_rows": 500,
            }
        },
    }

    # Missing justification -> rejected
    verdict_no_just = IBH.verify_budget_file_diff(
        json.dumps(base_doc),
        json.dumps(raised_doc),
        pr_body="Bump orders.list limits to make tests pass.",
    )
    assert verdict_no_just["approved"] is False
    assert verdict_no_just["raised_budgets"]
    assert "justification" in verdict_no_just["reason"].lower()

    # Placeholder / too-short justification -> rejected
    for placeholder in ("IO-Budget-Justification: TBD", "IO-Budget-Justification: n/a", "IO-Budget-Justification: ok"):
        v_bad = IBH.verify_budget_file_diff(json.dumps(base_doc), json.dumps(raised_doc), pr_body=placeholder)
        assert v_bad["approved"] is False

    # Substantive written justification -> approved & idempotent
    just_body = (
        "Summary: add mandatory outbox + consent audit read.\n"
        "IO-Budget-Justification: orders.list adds outbox status query and consent verification call under ADR-14.\n"
    )
    v_ok_1 = IBH.verify_budget_file_diff(json.dumps(base_doc), json.dumps(raised_doc), pr_body=just_body)
    v_ok_2 = IBH.verify_budget_file_diff(json.dumps(base_doc), json.dumps(raised_doc), pr_body=just_body)
    assert v_ok_1 == v_ok_2
    assert v_ok_1["approved"] is True

    # Deleting an endpoint budget or lowering dataset_min_rows without justification is rejected
    deleted_doc = {"schema_version": "1.0", "endpoints": {}}
    v_del = IBH.verify_budget_file_diff(json.dumps(base_doc), json.dumps(deleted_doc), pr_body="")
    assert v_del["approved"] is False

    # Tightening (lowering) a budget or keeping unchanged passes without needing justification
    tighter_doc = {
        "schema_version": "1.0",
        "endpoints": {
            "orders.list": {
                "max_db_queries": 1,
                "max_file_calls": 0,
                "max_network_calls": 0,
                "max_latency_ms": 100.0,
                "dataset_min_rows": 1000,
            }
        },
    }
    v_tight = IBH.verify_budget_file_diff(json.dumps(base_doc), json.dumps(tighter_doc), pr_body="")
    assert v_tight["approved"] is True

    # Lowering dataset_min_rows without justification is rejected; malformed diff JSON fails closed
    lowered_rows_doc = {
        "schema_version": "1.0",
        "endpoints": {
            "orders.list": {
                "max_db_queries": 2,
                "max_file_calls": 0,
                "max_network_calls": 0,
                "max_latency_ms": 150.0,
                "dataset_min_rows": 100,
            }
        },
    }
    assert IBH.verify_budget_file_diff(json.dumps(base_doc), json.dumps(lowered_rows_doc), pr_body="")["approved"] is False
    with pytest.raises(IBH.IoBudgetConfigError):
        IBH.verify_budget_file_diff("{not-json", "{}")
    with pytest.raises(IBH.IoBudgetConfigError):
        IBH.load_endpoint_budgets(ROOT / "policy" / "does-not-exist.json")
    for bad_ep_id, bad_spec in (
        ("", {"max_db_queries": 1, "max_file_calls": 0, "max_network_calls": 0, "max_latency_ms": 100.0, "dataset_min_rows": 500}),
        ("ep", {"max_db_queries": 1, "max_file_calls": 0, "max_network_calls": 0, "max_latency_ms": 0.0, "dataset_min_rows": 500}),
        ("ep", {"max_db_queries": 1, "max_file_calls": 0, "max_network_calls": 0, "max_latency_ms": 100.0, "dataset_min_rows": 0}),
    ):
        with pytest.raises(IBH.IoBudgetConfigError):
            IBH._parse_budget_mapping({"endpoints": {bad_ep_id: bad_spec}}, default_min_rows=500)
    assert IBH.scan_tests_for_hardcoded_budgets([pathlib.Path(__file__)]) == []


def test_orch_12_zero_redis_and_single_loader_hygiene():
    harness_src = (ROOT / "src" / "orchestrator" / "io_budget_harness.py").read_text(encoding="utf-8")
    assert "import redis" not in harness_src.lower()
    env_pat = re.compile(r"os\.environ\.get\(\s*[\"']|os\.environ\[\s*[\"']|os\.getenv\(\s*[\"']")
    assert not env_pat.search(harness_src), "io_budget_harness.py must read env only through config.py"
