"""All-family 15-minute Telegram status report and resilient Telegram sender."""
from __future__ import annotations

import datetime as dt
import json
import socket
import urllib.error
from pathlib import Path

import pytest

from orchestrator import status_report as SR
from orchestrator import telegram_send as TS

ROOT = Path(__file__).resolve().parents[2]
UTC = dt.timezone.utc


def _config():
    import yaml

    return yaml.safe_load((ROOT / "config/orchestrator.yaml").read_text(encoding="utf-8"))


def test_every_registered_family_appears_in_report():
    fams = SR.registered_families()
    for expected in ("PLT", "DEN", "OPF", "LEND", "MSF", "CON", "CBDC", "PLT-BA", "BDAT-BA"):
        assert expected in fams
    now = dt.datetime(2026, 12, 30, 13, 0, tzinfo=UTC)
    snap = SR.build_snapshot(
        families=fams, boards={}, ledger_rows=[], dispatch_records=[], kaneo_counts={},
        open_debt=None, debt_rows=[], gate_a_verdicts={}, gate_b_records=[],
        window_start=now - dt.timedelta(minutes=15), now=now,
    )
    text = "\n".join(SR.render_report(snap))
    for f in fams:
        assert any(line.startswith(f + ":") or line == f"== {f} ==" for line in text.splitlines()), f
    assert f"Aileler: {len(fams)}" in text


def test_family_list_is_config_derived_not_hardcoded():
    cfg = {"kaneo": {"expected_owners": {"id1": {"project": "NEWFAM"}}}, "repos": [{"repo": "o/r", "chief": "ZZZ"}]}
    fams = SR.registered_families(config=cfg, feed_env={"active_families": ["PLT"]}, ba_refs_path=ROOT / "missing.yaml")
    assert "NEWFAM" in fams and "ZZZ" in fams


def _snap(**kw):
    now = dt.datetime(2026, 12, 30, 13, 0, tzinfo=UTC)
    base = dict(
        families=["PLT", "SMD", "PLT-BA", "ELMS", "LEND"],
        boards={"PLT": {"queued": [], "running": 0}},
        ledger_rows=[], dispatch_records=[], kaneo_counts={"PLT": {"active": 2, "queued": 5}},
        open_debt=None, debt_rows=[], gate_a_verdicts={}, gate_b_records=[],
        window_start=now - dt.timedelta(minutes=15), now=now,
    )
    base.update(kw)
    return SR.build_snapshot(**base)


def test_card_prefix_and_ba_family_attribution_with_run_metadata():
    now = dt.datetime(2026, 12, 30, 13, 0, tzinfo=UTC)
    ledger = [
        {"dispatched_at": (now - dt.timedelta(minutes=5)).isoformat(), "family": "PLT", "card_key": "SMD-44",
         "role": "implementer", "attempt_key": "SMD-44:a", "resolved_model": "gemini-4-neon-high", "effort": "high",
         "thinking_mode": "on", "thinking_budget": 8192, "capability_tier": "T3", "rationale": "band=S2",
         "estimated_cost": 0.02},
        {"dispatched_at": (now - dt.timedelta(minutes=4)).isoformat(), "family": "PLT-BA", "card_key": "PLT-774",
         "role": "implementer", "attempt_key": "PLT-774:b", "resolved_model": "gemini-4-neon-medium",
         "effort": "medium", "thinking_mode": "on", "thinking_budget": 4096, "capability_tier": "T2"},
    ]
    disp = [{"attempt_key": "SMD-44:a", "card_key": "SMD-44", "family": "PLT", "status": "failed",
             "timestamp_tsi": (now - dt.timedelta(minutes=4)).isoformat(),
             "result": {"duration_seconds": 7.1, "usage": {"total_tokens": 1234},
                        "error": "invalid model selection (--model x)"},
             "routing_decision": {"temperature": 0.1, "max_output_tokens": 8192}}]
    snap = _snap(ledger_rows=ledger, dispatch_records=disp)
    fam = {p["family"]: p for p in snap["families"]}
    assert [r["card"] for r in fam["SMD"]["runs"]] == ["SMD-44"]
    assert [r["card"] for r in fam["PLT-BA"]["runs"]] == ["PLT-774"]
    run = fam["SMD"]["runs"][0]
    assert run["duration_s"] == pytest.approx(7.1)
    assert run["tokens"] == 1234
    assert run["reason"] == "geçersiz model seçimi"
    assert "temp 0.1" in run["settings"]
    assert fam["SMD"]["errors"] == 1
    text = "\n".join(SR.render_report(snap))
    assert "SMD-44 implementer | T3 | gemini-4-neon-high | efor high | think on:8192 | R" in text
    assert "model/efor: gemini-4-neon-high/high: 1" in text


def test_cbdc_runs_on_shared_elms_board_are_reported_under_cbdc():
    now = dt.datetime(2026, 12, 30, 13, 0, tzinfo=UTC)
    at = (now - dt.timedelta(minutes=5)).isoformat()
    ledger = [
        {"dispatched_at": at, "family": "CBDC", "card_key": "ELMS-101", "role": "implementer",
         "attempt_key": "ELMS-101:a", "tier": "T1"},
        {"dispatched_at": at, "family": "LEND", "card_key": "ELMS-102", "role": "implementer",
         "attempt_key": "ELMS-102:a", "tier": "T1"},
    ]
    disp = [{"attempt_key": "ELMS-101:a", "card_key": "ELMS-101", "family": "CBDC",
             "status": "timeout", "timestamp_tsi": at}]
    snap = _snap(
        families=["CBDC", "ELMS", "LEND"], ledger_rows=ledger, dispatch_records=disp,
        boards={"CBDC": {"queued": [], "running": [{"card_key": "ELMS-8"}]}},
        gate_a_verdicts={"a": {"card_key": "ELMS-143", "family": "CBDC", "status": "NEEDS_REFINEMENT",
                               "recorded_at": at}},
    )
    fam = {p["family"]: p for p in snap["families"]}
    assert [r["card"] for r in fam["CBDC"]["runs"]] == ["ELMS-101"]
    assert [r["card"] for r in fam["ELMS"]["runs"]] == ["ELMS-102"]
    assert fam["CBDC"]["timeouts"] == 1 and fam["ELMS"]["timeouts"] == 0
    assert fam["CBDC"]["running_now"] == ["ELMS-8"]
    assert fam["CBDC"]["gate_a"]["negative"] == 1 and fam["ELMS"]["gate_a"]["negative"] == 0


def test_cbdc_orders_on_shared_elms_board_are_counted_under_cbdc(tmp_path, monkeypatch):
    orders = tmp_path / "orders"
    orders.mkdir()
    (orders / "cbdc.md").write_text("Card: ELMS-183\nFamily: CBDC\n", encoding="utf-8")
    (orders / "elms.md").write_text("Card: ELMS-184\nFamily: ELMS\n", encoding="utf-8")
    monkeypatch.setattr(SR._cfg, "chief_feed_env", lambda: {
        "orders_dir": str(orders), "approvals_path": str(tmp_path / "approvals.json"),
    })
    facts = SR.collect_feed_facts(["CBDC", "ELMS", "LEND"], set())
    assert facts["CBDC"]["gate_a_pending"] == 1
    assert facts["ELMS"]["gate_a_pending"] == 1


def test_missing_values_are_shown_as_missing_and_report_is_anonymized():
    snap = _snap(ledger_rows=None, kaneo_counts=None, debt_rows=None)
    text = "\n".join(SR.render_report(snap))
    assert "eksik" in text
    assert "ledger okunamadı" in text
    dirty = SR.anonymize("x /opt/agent-host/secret token=abc A" "li in I" "stanbul lima")
    assert "/opt/" not in dirty and "A" "li" not in dirty and "I" "stanbul" not in dirty and "lima" not in dirty


def test_messages_split_under_telegram_limit():
    lines = ["x" * 100] * 200
    parts = SR.split_messages(lines)
    assert len(parts) > 1
    assert all(len(p) < 4096 for p in parts)


def test_debt_rows_follow_card_family_repo():
    rows = [
        {"debt_id": "1", "family": "PLT", "repo": "COPUR/SmartDock", "card_key": ""},
        {"debt_id": "2", "family": "LEND", "repo": "COPUR/enhanced-loan-management", "card_key": "ELMS-1"},
        {"debt_id": "3", "family": "LEND", "repo": "COPUR/LoanPayment_POC", "card_key": ""},
        {"debt_id": "3", "family": "LEND", "repo": "COPUR/LoanPayment_POC", "card_key": ""},
    ]
    snap = SR.build_snapshot(
        families=["PLT", "SMD", "ELMS", "LEND", "LP"], boards={}, ledger_rows=[], dispatch_records=[],
        kaneo_counts={}, open_debt=None, debt_rows=rows, gate_a_verdicts={}, gate_b_records=[],
        repo_family={"copur/smartdock": "SMD"},
        window_start=dt.datetime(2026, 12, 30, 12, 0, tzinfo=UTC), now=dt.datetime(2026, 12, 30, 13, 0, tzinfo=UTC),
    )
    debt = {p["family"]: p["open_debt"] for p in snap["families"]}
    assert debt["SMD"] == 1 and debt["ELMS"] == 1 and debt["LP"] == 1 and debt["PLT"] == 0


def test_kaneo_card_family_splits_shared_elms_project():
    fams = ["ELMS", "LEND", "LP", "CBDC"]
    assert SR.kaneo_card_family("ELMS", "[MVP3-CBDC] something", [], fams) == "CBDC"
    assert SR.kaneo_card_family("ELMS", "LP-CI [LEND][LP] CI gates", [], fams) == "LP"
    assert SR.kaneo_card_family("ELMS", "Loan disbursement", [], fams) == "ELMS"


# ------------------------------------------------------------------ sender

def test_public_dns_parser_reads_a_record(monkeypatch):
    # api.telegram.org A 149.154.166.110 style answer, built by hand
    import struct

    name = "api.telegram.org"
    qname = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\x00"
    tid_holder = {}

    class FakeSock:
        def __init__(self, *a):
            pass

        def settimeout(self, t):
            pass

        def sendto(self, packet, addr):
            tid_holder["tid"] = packet[:2]
            tid_holder["addr"] = addr

        def recvfrom(self, n):
            ans = b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + socket.inet_ntoa(b"\x95\x9a\xa6\x6e").encode() and \
                b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + bytes([149, 154, 166, 110])
            data = tid_holder["tid"] + struct.pack(">HHHHH", 0x8180, 1, 1, 0, 0) + qname + struct.pack(">HH", 1, 1) + ans
            return data, tid_holder["addr"]

        def close(self):
            pass

    monkeypatch.setattr(TS.socket, "socket", lambda *a, **k: FakeSock())
    assert TS._dns_query_a(name, "1.1.1.1") == ["149.154.166.110"]


def test_dns_failure_falls_back_to_public_resolver_with_sni(monkeypatch):
    calls = []
    monkeypatch.setattr(TS, "_post_system", lambda *a, **k: (_ for _ in ()).throw(AssertionError("system path used")))

    def fake_ip(ip, path, body, headers, timeout):
        calls.append((ip, headers.get("Host")))
        return {"ok": True, "result": {"message_id": 7}}

    monkeypatch.setattr(TS, "_post_via_ip", fake_ip)
    res = TS.send_message("t", "c", "hello", system_ok=lambda: False, resolver=lambda: ["149.154.166.110"],
                          sleep=lambda s: None)
    assert res["ok"] and res["via"] == "dns-fallback" and res["message_id"] == 7
    assert calls == [("149.154.166.110", None)]


def test_sni_connection_uses_hostname_for_tls_and_connects_to_ip(monkeypatch):
    seen = {}

    class Ctx:
        def wrap_socket(self, sock, server_hostname=None):
            seen["sni"] = server_hostname
            return sock

    monkeypatch.setattr(TS.socket, "create_connection", lambda addr, timeout: seen.setdefault("addr", addr) or "sock")
    conn = TS._SNIHTTPSConnection("api.telegram.org", "149.154.166.110", 5, Ctx())
    conn.connect()
    assert seen["addr"] == ("149.154.166.110", 443)
    assert seen["sni"] == "api.telegram.org"
    assert conn.host == "api.telegram.org"


def test_system_dns_error_triggers_fallback(monkeypatch):
    def boom(*a, **k):
        raise urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))

    monkeypatch.setattr(TS, "_post_system", boom)
    monkeypatch.setattr(TS, "_post_via_ip", lambda *a, **k: {"ok": True, "result": {"message_id": 9}})
    res = TS.send_message("t", "c", "x", system_ok=lambda: True, resolver=lambda: ["1.2.3.4"], sleep=lambda s: None)
    assert res["via"] == "dns-fallback"


def test_two_consecutive_failures_alert_once_through_fallback(tmp_path):
    alerts = []

    def fail(*a, **k):
        raise TS.DeliveryError("telegram delivery failed (system-dns)")

    def fb(token, chat, text):
        alerts.append(text)
        return {"ok": True, "message_id": 55}

    r1 = TS.deliver("t", "c", "r", state_dir=tmp_path, source="status-report", sender=fail, fallback_sender=fb)
    assert r1["ok"] is False and r1["consecutive_failures"] == 1 and alerts == []
    r2 = TS.deliver("t", "c", "r", state_dir=tmp_path, source="status-report", sender=fail, fallback_sender=fb)
    assert r2["consecutive_failures"] == 2 and r2["alert"]["ok"] is True and len(alerts) == 1
    r3 = TS.deliver("t", "c", "r", state_dir=tmp_path, source="status-report", sender=fail, fallback_sender=fb)
    assert r3["consecutive_failures"] == 3 and len(alerts) == 1  # no repeated alert storm
    log = (tmp_path / TS.FAILURE_LOG).read_text().splitlines()
    assert len(log) == 3
    ok = TS.deliver("t", "c", "r", state_dir=tmp_path, source="status-report",
                    sender=lambda *a, **k: {"ok": True, "message_id": 1, "via": "system"}, fallback_sender=fb)
    assert ok["ok"]
    st = json.loads((tmp_path / TS.FAILURE_STATE).read_text())
    assert st["status-report"]["consecutive_failures"] == 0


def test_health_monitor_uses_shared_sender():
    src = (ROOT / "src/orchestrator/health_monitor.py").read_text(encoding="utf-8")
    assert "_telegram_send_module" in src
    assert "urlopen(req, timeout=15)" not in src.split("def send_telegram", 1)[1].split("\ndef ", 1)[0]
    install = (ROOT / "deploy/vm/health-monitor/install.sh").read_text(encoding="utf-8")
    assert "telegram_send.py" in install
    wrapper = (ROOT / "deploy/vm/status-report/report.py").read_text(encoding="utf-8")
    assert "orchestrator.status_report" in wrapper
