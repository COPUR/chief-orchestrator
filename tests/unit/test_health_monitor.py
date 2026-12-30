from __future__ import annotations

import asyncio
import copy
import datetime as dt
import io
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from orchestrator import health_monitor as h
from orchestrator import health_monitor_wf as hw

ROOT = Path(__file__).resolve().parents[2]
TABLE = """# Report
- Last Scan: {scan}

## Open Dependabot Alerts

| Repository | Total | Critical | High | Medium | Low |
| --- | ---: | ---: | ---: | ---: | ---: |
{rows}
"""


@pytest.fixture
def cfg(tmp_path):
    c = h.defaults()
    env = tmp_path / "notify"
    env.write_text("TELEGRAM_BOT_TOKEN=fake-token\nTELEGRAM_ALLOWED_CHAT_ID=123456\n")
    c.update(state_dir=str(tmp_path / "state"), report=str(tmp_path / "report.md"),
             legacy_state=str(tmp_path / "legacy.json"), telegram_env=str(env),
             home=str(tmp_path), runtime=str(tmp_path),
             disk_cleanup_enabled=False, temp_root=str(tmp_path / "tmp"))
    return c


def write_report(cfg, counts, scan="1"):
    rows = "\n".join(f"| {repo} | {c+hi} | {c} | {hi} | 0 | 0 |" for repo, (c, hi) in counts.items())
    Path(cfg["report"]).write_text(TABLE.format(scan=scan, rows=rows))


def live_data(counts):
    out = {}
    n = 0
    for repo, (c, hi) in counts.items():
        ids = {}
        for sev, total in (("critical", c), ("high", hi)):
            for i in range(total):
                ids[f"{sev}-{i}"] = sev
        out[repo] = {"counts": {"critical": c, "high": hi}, "ids": ids}
    return out


class Inbox:
    def __init__(self):
        self.messages = []
        self.fail = False

    def __call__(self, text):
        if self.fail:
            raise RuntimeError("offline")
        self.messages.append(text)
        return {"message_id": len(self.messages)}


def report_with(*keys):
    r = h.Report()
    r.checked.add("disk")
    for k in keys:
        r.add("disk", k, f"{k} sorunu", recovery=f"{k} düzeldi")
    return r


def test_only_new_problems_and_recoveries_are_sent():
    s, inbox = {}, Inbox()
    assert h.notify(s, report_with(), inbox)["messages"] == []
    h.notify(s, report_with("disk"), inbox)
    h.notify(s, report_with("disk"), inbox)
    h.notify(s, report_with("disk", "other"), inbox)
    assert len(inbox.messages) == 2
    assert "other sorunu" in inbox.messages[1] and "disk sorunu" not in inbox.messages[1]
    h.notify(s, report_with(), inbox)
    h.notify(s, report_with(), inbox)
    assert len(inbox.messages) == 3 and "düzeldi" in inbox.messages[2]
    for m in inbox.messages:
        assert 2 <= len(m.splitlines()) <= 3


def test_failed_delivery_is_retried_and_unknown_checks_do_not_recover():
    s, inbox = {}, Inbox()
    inbox.fail = True
    assert h.notify(s, report_with("disk"), inbox)["delivery_failed"]
    inbox.fail = False
    h.notify(s, report_with("disk"), inbox)
    assert len(inbox.messages) == 1
    h.notify(s, h.Report(), inbox)  # check unavailable: keep the incident
    assert len(inbox.messages) == 1 and "disk" in s["active"]
    inbox.fail = True
    h.notify(s, report_with(), inbox)
    assert "disk" in s["active"]
    inbox.fail = False
    h.notify(s, report_with(), inbox)
    assert "disk" not in s["active"] and len(inbox.messages) == 2

    inbox.fail = True
    h.notify(s, report_with("transient"), inbox)
    inbox.fail = False
    h.notify(s, report_with(), inbox)
    assert "transient" in inbox.messages[-1]


def test_render_groups_many_issues_into_three_lines():
    msg = h.render([f"bileşen-{i} " + "x" * 80 for i in range(30)])
    assert len(msg.splitlines()) == 3
    assert "sorun daha" in msg


def test_private_data_is_removed(cfg):
    cfg["private_words"] = ["Sam"]
    text = h.sanitize("Sam /var/data/file ~/private/x ./local https://example.invalid/a "
                      "person@example.invalid fake-token 123456 çalışmıyor", cfg)
    for secret in ("Sam", "/var/data", "private/x", "local ", "example.invalid", "fake-token", "123456"):
        assert secret not in text
    assert "çalışmıyor" in text


def test_telegram_uses_existing_owner_chat_and_hides_errors(cfg, monkeypatch):
    seen = []

    class Response:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"ok":true,"result":{"message_id":7}}'

    def open_(req, timeout):
        seen.append(req)
        return Response()

    from orchestrator import telegram_send as ts
    monkeypatch.setattr(ts, "BACKOFF_SECONDS", ())
    monkeypatch.setattr(h.urllib.request, "urlopen", open_)
    assert h.send_telegram(cfg, "merhaba")["message_id"] == 7
    body = urllib.parse.parse_qs(seen[0].data.decode())
    body = {k: v[0] for k, v in body.items()}
    assert body["chat_id"] == "123456"
    assert seen[0].full_url.endswith("/botfake-token/sendMessage")

    def bad(req, timeout):
        raise urllib.error.URLError(req.full_url)
    monkeypatch.setattr(h.urllib.request, "urlopen", bad)
    monkeypatch.setattr(ts, "resolve_public", lambda *a, **k: [])
    with pytest.raises(RuntimeError) as e:
        h.send_telegram(cfg, "merhaba")
    assert "fake-token" not in str(e.value)

    Path(cfg["telegram_env"]).unlink()
    with pytest.raises(RuntimeError, match="missing"):
        h.send_telegram(cfg, "merhaba")


def test_dependabot_baseline_increases_dedup_and_recovery(cfg, monkeypatch):
    current = {"daily-news-agent": (4, 2)}
    write_report(cfg, current)
    monkeypatch.setattr(h, "fetch_live_dependabot", lambda c: (live_data(current), {}))
    state, inbox = {}, Inbox()

    def run():
        r = h.Report()
        h.check_dependabot(cfg, state, r)
        return h.notify(state, r, inbox)

    run()
    assert inbox.messages == []

    current["daily-news-agent"] = (5, 2)
    run()
    assert len(inbox.messages) == 1
    assert "daily-news-agent kritik +1 (şimdi 5)" in inbox.messages[0]
    run()
    assert len(inbox.messages) == 1

    # The delayed six-hour report catches up without duplicating the alert.
    write_report(cfg, current, scan="2")
    run()
    assert len(inbox.messages) == 1

    current["daily-news-agent"] = (6, 2)
    run()
    assert len(inbox.messages) == 2 and "+1 (şimdi 6)" in inbox.messages[1]

    current["daily-news-agent"] = (4, 2)
    write_report(cfg, current, scan="3")
    run()
    assert len(inbox.messages) == 3 and "düzeldi" in inbox.messages[2]


def test_report_cursor_reads_appended_and_rewritten_entries(cfg):
    dep = {}
    write_report(cfg, {"repo-a": (0, 1)})
    assert h.read_new_report(cfg, dep) == ([], True)
    assert h.read_new_report(cfg, dep) == ([], False)

    with open(cfg["report"], "a") as f:
        f.write("| repo-b | 2 | 1 | 1 | 0 | 0 |\n")
        f.write("\n| Repository | Finding | Severity |\n| --- | --- | --- |\n")
        f.write("| repo-c | package advisory | high |\n")
        f.write("| repo-d | package advisory | low |\n")
    new, first = h.read_new_report(cfg, dep)
    assert not first
    assert {f["repo"] for f in new} == {"repo-b", "repo-c"}
    assert dep["file"]["offset"] == Path(cfg["report"]).stat().st_size

    write_report(cfg, {"repo-a": (0, 1), "repo-e": (2, 0)}, scan="rewritten")
    new, _ = h.read_new_report(cfg, dep)
    assert [f["repo"] for f in new] == ["repo-e"]

    with open(cfg["report"], "a") as f:
        f.write("partial")
    before = dep["file"]["offset"]
    h.read_new_report(cfg, dep)
    assert dep["file"]["offset"] == before


def test_report_findings_when_live_api_is_down_and_no_false_recovery(cfg, monkeypatch):
    counts = {"repo-a": (0, 0)}
    write_report(cfg, counts)
    monkeypatch.setattr(h, "fetch_live_dependabot", lambda c: (live_data(counts), {}))
    state, inbox = {}, Inbox()

    def run():
        r = h.Report()
        r.checked.add("check")
        h.check_dependabot(cfg, state, r)
        h.notify(state, r, inbox)
        return r

    run()

    def down(c):
        raise RuntimeError("down")
    monkeypatch.setattr(h, "fetch_live_dependabot", down)
    write_report(cfg, {"repo-a": (1, 0)}, scan="2")
    r = run()
    assert "dependabot:repo-a:critical" in r.issues
    assert "check:dependabot-live" in r.issues
    run()
    assert "dependabot:repo-a:critical" in state["active"]

    monkeypatch.setattr(h, "fetch_live_dependabot", lambda c: (live_data({"repo-a": (0, 0)}), {}))
    run()
    assert "dependabot:repo-a:critical" not in state["active"]
    assert "check:dependabot-live" not in state["active"]


def test_detailed_report_finding_and_missing_report(cfg, monkeypatch):
    counts = {"repo-a": (0, 1)}
    write_report(cfg, counts)
    monkeypatch.setattr(h, "fetch_live_dependabot", lambda c: (live_data(counts), {}))
    state = {}
    h.check_dependabot(cfg, state, h.Report())
    with open(cfg["report"], "a") as f:
        f.write("\n| Repository | Finding | Severity |\n| --- | --- | --- |\n")
        f.write("| repo-a | advisory-one | high |\n")
    r = h.Report()
    h.check_dependabot(cfg, state, r)
    assert "dependabot:repo-a:high" in r.issues
    r = h.Report()
    h.check_dependabot(cfg, state, r)
    assert "dependabot:repo-a:high" in r.issues
    write_report(cfg, counts)
    r = h.Report()
    h.check_dependabot(cfg, state, r)
    assert "dependabot:repo-a:high" not in r.issues

    Path(cfg["report"]).unlink()
    monkeypatch.setattr(h, "fetch_live_dependabot", lambda c: (live_data(counts), {"repo-b": "http-500"}))
    r = h.Report()
    h.check_dependabot(cfg, state, r)
    assert {"check:dependabot-file", "check:dependabot-partial"} <= set(r.issues)


def test_migration_preserves_previous_baseline(cfg, monkeypatch):
    Path(cfg["legacy_state"]).write_text(json.dumps({
        "dependabot_baseline_established": True,
        "dependabot_counts": {"repo-a": {"critical": 1, "high": 0}}}))
    write_report(cfg, {"repo-a": (2, 0)})
    monkeypatch.setattr(h, "fetch_live_dependabot",
                        lambda c: (live_data({"repo-a": (2, 0)}), {}))
    r = h.Report()
    h.check_dependabot(cfg, {}, r)
    assert 'repo-a kritik +1 (şimdi 2)' in r.issues["dependabot:repo-a:critical"]["text"]


def test_github_pagination_and_disabled_repositories(cfg, monkeypatch):
    monkeypatch.setattr(h, "cmd", lambda *a, **k: "fake\n")
    base = cfg["github_api"]

    class Response(io.BytesIO):
        def __init__(self, data, link=""):
            super().__init__(json.dumps(data).encode())
            self.headers = {"Link": link}

    def open_(req, timeout):
        url = req.full_url
        if "/installation/repositories" in url:
            return Response({"repositories": [
                {"name": "a", "owner": {"login": "COPUR"}},
                {"name": "disabled", "owner": {"login": "COPUR"}},
                {"name": "limited", "owner": {"login": "COPUR"}},
                {"name": "archived", "owner": {"login": "COPUR"}, "archived": True},
                {"name": "foreign", "owner": {"login": "other"}},
            ]})
        if "/repos/COPUR/disabled/" in url:
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b"Dependabot alerts are disabled"))
        if "/repos/COPUR/limited/" in url:
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b"rate limit exceeded"))
        if "page=2" in url:
            return Response([{"number": 2, "security_advisory": {"severity": "high"}}])
        return Response([{"number": 1, "security_vulnerability": {"severity": "critical"}}],
                        f'<{base}/repos/COPUR/a/dependabot/alerts?page=2>; rel="next"')

    monkeypatch.setattr(h.urllib.request, "urlopen", open_)
    live, errors = h.fetch_live_dependabot(cfg)
    assert live["a"]["counts"] == {"critical": 1, "high": 1}
    assert errors == {"disabled": "disabled", "limited": "http-403"}
    assert set(live) == {"a"}


def test_units_discovery_user_gateway_and_oneoff_timers(cfg, monkeypatch):
    states = {}

    def fake(args, **kwargs):
        if args[0] == "env":
            args = ["user-systemctl"] + args[5:]
        if "list-units" in args:
            return "\n".join(f"{u} loaded active running desc" for u in
                             ("chief-orch-extra.service", "nightly-ml-oneoff.timer")
                             ) if args[0] == "systemctl" else ""
        if "list-unit-files" in args:
            return "chief-orch-worker@.service indirect enabled\n"
        raise AssertionError(args)

    def props(base, unit, *names):
        p = {"LoadState": "loaded", "ActiveState": states.get(unit, "active"),
             "SubState": "", "Type": "simple", "Result": "success"}
        if unit == "nightly-ml-oneoff.timer":
            p.update(Transient="yes", TimersCalendar="{ OnCalendar=2026-12-30 22:53:00 UTC ; next_elapse= }")
        return p

    monkeypatch.setattr(h, "cmd", fake)
    monkeypatch.setattr(h, "properties", props)
    now = h.timestamp("2026-12-30T20:00:00+03:00")
    state = {}
    r = h.Report()
    h.check_units(cfg, state, r, now)
    assert not r.issues

    for u in ("chief-orch-extra.service", "docker-mcp-gateway.service",
              "chief-orch-worker@plt.service", "nightly-ml-oneoff.timer",
              "dependabot-watch.timer", "nightly-ml-training.timer"):
        states[u] = "inactive"
    r = h.Report()
    h.check_units(cfg, state, r, now)
    assert len(r.issues) == 6

    r = h.Report()
    h.check_units(cfg, state, r, h.timestamp("2026-12-31T02:00:00+03:00"))
    assert "unit:nightly-ml-oneoff.timer" not in r.issues


def test_containers_postgres_and_disk(cfg, monkeypatch):
    r = h.Report()
    data = {c: {"status": "running", "restarts": 0, "id": c} for c in h.CONTAINERS}
    data["ah-kaneo"]["status"] = "unhealthy-ignored"
    h.check_containers(r, data)
    assert set(r.issues) == {"container:ah-kaneo"}

    def fail(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(h, "cmd", fail)
    r = h.Report()
    h.check_postgres(r)
    assert "postgres" in r.issues

    monkeypatch.setattr(h.os, "statvfs", lambda p: NS(f_bavail=9, f_frsize=1024 ** 3))
    r = h.Report()
    h.check_disk(cfg, r)
    assert "disk" in r.issues
    monkeypatch.setattr(h.os, "statvfs", lambda p: NS(f_bavail=10, f_frsize=1024 ** 3))
    r = h.Report()
    h.check_disk(cfg, r)
    assert not r.issues


def entry(msg, unit="chief-orch-worker@plt.service", ts=1000):
    return {"MESSAGE": msg, "_SYSTEMD_UNIT": unit, "__REALTIME_TIMESTAMP": str(ts * 1000000),
            "__CURSOR": f"c-{ts}-{msg}"}


def test_journal_classification_ignores_timestamp_milliseconds():
    entries = [
        entry("2026-12-30 03:15:00,403 INFO all good"),
        entry("2026-12-30 03:15:00,401 WARNING unable to route order"),
        entry("ERROR HTTP 401 Unauthorized"),
        entry("ERROR HTTP 403 Forbidden"),
        entry("ERROR agy quota exceeded"),
        entry("ERROR agy status 429"),
        entry("Please sign in to continue"),
        entry("Activity function example is not registered on this worker"),
        entry("Started chief-orch-worker@plt.service"),
        entry("Started chief-orch-worker@den.service", "chief-orch-worker@den.service"),
        entry("Started chief-orch-worker@den.service", "chief-orch-worker@den.service"),
        entry("ERROR HTTP 403", "other.service"),
    ]
    c = h.analyze_journal(entries)
    assert c == {"auth401": 1, "auth403": 1, "quota": 2, "signin": 1, "unregistered": 1,
                 "restart:chief-orch-worker@den.service": 2}


def test_journal_interval_and_container_restarts(cfg, monkeypatch):
    calls = []
    logs = [entry("ERROR HTTP 401", ts=1000)]

    def fake(args, **kwargs):
        calls.append(args)
        if args[0] == "journalctl":
            return "\n".join(json.dumps(x) for x in logs)
        return "ah-kaneo\nah-kaneo\n"

    monkeypatch.setattr(h, "cmd", fake)
    state = {"_containers_current": {"ah-postgres": {"id": "p", "restarts": 1}}}
    r = h.Report()
    h.check_journal(cfg, state, r, 1001)
    assert "journal:auth401" in r.issues
    assert "journal:restart:ah-kaneo" in r.issues
    logs.clear()
    state["_containers_current"]["ah-postgres"]["restarts"] = 3
    r = h.Report()
    h.check_journal(cfg, state, r, 2000)
    assert "--since=@1001.000000" in calls[2]
    assert "journal:auth401" not in r.issues
    assert "journal:restart:ah-postgres" in r.issues


class AsyncIter:
    def __init__(self, values):
        self.values = list(values)
    def __aiter__(self):
        self.it = iter(self.values)
        return self
    async def __anext__(self):
        try:
            return next(self.it)
        except StopIteration:
            raise StopAsyncIteration


class FakeClient:
    def __init__(self, now):
        self.now = now
        self.paused = set()
        self.missing = set()
        self.running = set()

    async def list_schedules(self):
        return AsyncIter([
            NS(id=f"chief-feed-{f.lower()}",
               schedule=NS(state=NS(paused=f in self.paused),
                           spec=NS(intervals=[NS(every=dt.timedelta(minutes=5))])),
               info=NS(recent_actions=[], next_action_times=[1]))
            for f in h.FAMILIES if f not in self.missing])

    def get_workflow_handle(self, wid, run_id=None):
        fam = wid.removeprefix("chief-")
        async def describe():
            return NS(status=NS(name="RUNNING"))
        async def query(name):
            return {"running": 1 if fam in self.running else 0, "queued": [], "vm_dispatches": []}
        async def result():
            return {"status": "submitted_to_gate_a"}
        return NS(describe=describe, query=query, result=result)

    def list_workflows(self, query):
        return AsyncIter([])


def test_temporal_schedules_and_idle_families(cfg, monkeypatch):
    now = 100000.0
    client = FakeClient(now)

    async def collect(c):
        return await original_collect_without_connect(c)

    async def original_collect_without_connect(c):
        # Build the same structure through the real collector by patching connection.
        return await REAL_COLLECT(c)

    REAL_COLLECT = h.collect_temporal

    async def connect(c):
        return client
    client.service_client = NS(check_health=lambda: asyncio.sleep(0, result=True))
    monkeypatch.setattr(h, "temporal_client", connect)
    activity = {f: now - 60 for f in h.FAMILIES}
    activity["PLT-BA"] = now - 3 * 3600
    activity["MSF"] = now - 3 * 3600
    activity["CON"] = now - 3 * 3600
    client.running.add("CON")
    monkeypatch.setattr(h, "chief_activity", lambda c: dict(activity))
    monkeypatch.setattr(h, "kaneo_backlog", lambda: {"PLT-BA": 3, "CON": 2})
    monkeypatch.setattr(h, "approved_backlog", lambda f, b: {})
    client.paused.add("DEN")
    client.missing.add("OPF")
    r = h.Report()
    asyncio.run(h.temporal_checks(cfg, {}, r, now))
    assert "schedule-paused:chief-feed-den" in r.issues
    assert "schedule-missing:chief-feed-opf" in r.issues
    assert "idle:chief:PLT-BA" in r.issues and "idle:feed:PLT-BA" in r.issues
    # No backlog, or work currently running: no idle alert.
    assert not any(k.endswith(":MSF") or k.endswith(":CON") for k in r.issues)

    async def down(c):
        raise RuntimeError("down")
    monkeypatch.setattr(h, "temporal_client", down)
    r = h.Report()
    asyncio.run(h.temporal_checks(cfg, {}, r, now))
    assert set(r.issues) == {"temporal"}
    assert "idle" not in r.checked


def test_feed_production_uses_search_attributes_and_ba_results():
    now = time.time()
    when = dt.datetime.fromtimestamp(now - 60, dt.timezone.utc)

    class C(FakeClient):
        def list_workflows(self, query):
            if "WorkflowType='ChiefFeedWorkflow' and StartTime" in query:
                return AsyncIter([NS(id="/plt/orchestrator/chief-feed/v01/DEN-2026-12-30T10:00:00Z",
                                     start_time=when, close_time=when, run_id="r",
                                     status=NS(name="COMPLETED"),
                                     search_attributes={"FeedBranch": ["dispatch"], "FeedNextCard": ["DEN-1"]})])
            if "BaMvpIterationWorkflow" in query:
                return AsyncIter([NS(id="ba-mvp-plt-ba-1234abcd", close_time=when,
                                     run_id="r", status=NS(name="COMPLETED"))])
            return AsyncIter([NS(id="/plt/orchestrator/chief-feed/v01/BDAT-BA-2026-12-29T05:15:00Z",
                                 start_time=when - dt.timedelta(hours=3))])
    out = asyncio.run(h.collect_feeds(C(now), list(h.FAMILIES), {}, now))
    assert set(out["produced"]) == {"DEN", "PLT-BA"}
    assert out["stalled"]["BDAT-BA"] > 7200


def test_activity_sources(cfg, monkeypatch):
    p = Path(cfg["runtime"]) / "var" / "vm_dispatch"
    p.mkdir(parents=True)
    (p / "idempotency.json").write_text(json.dumps({
        "a": {"family": "PLT-BA", "status": "ok", "timestamp_tsi": "2026-12-30T10:00:00+03:00"},
        "b": {"family": "DEN", "status": "failed", "timestamp_tsi": "2026-12-30T11:00:00+03:00"},
    }))

    def fake_sql(q, db):
        if db == "agent_economics":
            return [["PLT", "1000"]]
        if "group by" in q:
            return [["PLT", "4"], ["ELMS", "2"]]
        if "upper(p.slug)='PLT'" in q:
            return [["4"]]
        return [["1"]]
    monkeypatch.setattr(h, "sql", fake_sql)
    a = h.chief_activity(cfg)
    assert a["PLT"] == 1000 and a["PLT-BA"] > 0 and "DEN" not in a
    b = h.kaneo_backlog()
    assert b["PLT"] == 4 and b["LEND"] == 2 and b["PLT-BA"] == 4


def test_approved_backlog_is_read_only(cfg, monkeypatch):
    from orchestrator import chief_feed as cf, config
    monkeypatch.setattr(config, "chief_feed_env", lambda: {
        "ledger_path": str(Path(cfg["runtime"]) / "ledger.json"),
        "orders_dir": "orders", "approvals_path": "approvals", "hold_dir": "holds"})
    monkeypatch.setattr(config, "cfg", lambda: {"vm_dispatch": {}})
    seen = []
    monkeypatch.setattr(cf, "find_next_approved_order_for_family",
                        lambda f, **kw: seen.append((f, kw)) or ({"card_key": "PLT-1"} if f == "PLT" else None))
    boards = {"PLT": {"vm_dispatches": [{"card_key": "plt-2", "attempt_key": "plt-2:1"}]}}
    assert h.approved_backlog(["PLT", "DEN"], boards) == {"PLT": True, "DEN": False}
    assert "PLT-2" in seen[0][1]["seen_card_keys"]


def test_execute_persists_dedup_and_dry_run_has_no_side_effects(cfg, monkeypatch):
    current = {"bad": True}

    def collect(c, state, now):
        state["journal_since"] = now
        return report_with("disk") if current["bad"] else report_with()

    monkeypatch.setattr(h, "collect_full", collect)
    monkeypatch.setattr(h, "collect_watchdog", lambda c, s, n: h.Report())
    inbox = Inbox()
    path = Path(cfg["state_dir"]) / "state.json"
    assert h.execute(cfg, dry_run=True, sender=inbox, now=10)["would_send"]
    assert not path.exists() and not inbox.messages

    h.execute(cfg, sender=inbox, now=10)
    h.execute(cfg, sender=inbox, now=20)
    h.execute(cfg, mode="watchdog", sender=inbox, now=30)
    assert len(inbox.messages) == 1
    current["bad"] = False
    h.execute(cfg, sender=inbox, now=40)
    assert len(inbox.messages) == 2
    assert h.load_state(path)["last_main_run"] == 40

    h.run_test(cfg, "alert", inbox)
    h.run_test(cfg, "recovery", inbox)
    assert inbox.messages[-2].startswith("[TEST]") and inbox.messages[-1].startswith("[TEST]")
    assert not h.load_state(path)["active"]


def test_watchdog_is_independent_and_detects_core_failures(cfg, monkeypatch):
    healthy = {"v": False}
    monkeypatch.setattr(h, "watchdog_temporal_health", lambda c: healthy["v"])
    monkeypatch.setattr(h, "properties", lambda base, u, *p:
                        {"ActiveState": "active" if healthy["v"] else "failed"})

    def containers():
        return {c: {"status": "running", "restarts": 0, "id": c} for c in h.CONTAINERS}
    monkeypatch.setattr(h, "docker_containers", containers)

    def command(*a, **k):
        if not healthy["v"]:
            raise RuntimeError("down")
        return ""
    monkeypatch.setattr(h, "cmd", command)
    state, inbox = {}, Inbox()
    r = h.collect_watchdog(cfg, {"last_main_run": 1}, 20000)
    assert {"temporal", "postgres", "monitor-stale"} <= set(r.issues)
    assert len([k for k in r.issues if k.startswith("unit:")]) == len(h.WORKERS)
    h.notify(state, r, inbox)
    healthy["v"] = True
    r = h.collect_watchdog(cfg, {"last_main_run": 20000}, 20001)
    assert not r.issues
    h.notify(state, r, inbox)
    assert not state["active"] and len(inbox.messages) == 2


def test_full_collection_isolates_check_failures(cfg, monkeypatch):
    def fail(*a, **k):
        raise RuntimeError("unavailable")
    monkeypatch.setattr(h, "check_units", fail)
    monkeypatch.setattr(h, "docker_containers", fail)
    monkeypatch.setattr(h, "check_postgres", lambda r: r.checked.add("postgres"))
    monkeypatch.setattr(h, "check_disk", lambda c, r: r.checked.add("disk"))
    monkeypatch.setattr(h, "check_journal", lambda c, s, r, n: r.checked.add("journal"))
    monkeypatch.setattr(h, "check_dependabot", lambda c, s, r: r.checked.add("dependabot"))

    async def temporal(c, s, r, n):
        r.checked.add("temporal")
    monkeypatch.setattr(h, "temporal_checks", temporal)
    state = {}
    r = h.collect_full(cfg, state, 1)
    assert set(r.issues) == {"check:units", "check:containers"}
    assert "_containers_current" not in state


def test_cli_dry_run(cfg, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(h, "collect_watchdog", lambda c, s, n: h.Report())
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"state_dir": cfg["state_dir"]}))
    assert h.main(["--watchdog", "--dry-run", "--config", str(p)]) == 0
    assert json.loads(capsys.readouterr().out)["would_send"] == []


def test_schedule_is_two_hours_and_only_enabled_on_live_worker(monkeypatch):
    created = []

    class Client:
        async def create_schedule(self, sid, sched):
            if created:
                raise RuntimeError("already exists")
            created.append((sid, sched))

    c = Client()
    assert not asyncio.run(hw.ensure_health_monitor_schedule(c))["already_exists"]
    sid, sched = created[0]
    assert sid == "vm-health-monitor"
    assert sched.spec.intervals[0].every == dt.timedelta(hours=2)
    assert sched.action.task_queue == "chief-plt"
    assert asyncio.run(hw.ensure_health_monitor_schedule(c))["already_exists"]

    calls = []
    async def ensure(client):
        calls.append(client)
    monkeypatch.setattr(hw, "ensure_health_monitor_schedule", ensure)
    monkeypatch.setattr(hw.sys if hasattr(hw, "sys") else __import__("sys"), "platform", "linux")
    asyncio.run(hw.startup(c, {"profile": "test", "worker": {"queue": "chief-plt"}}))
    asyncio.run(hw.startup(c, {"profile": "live", "worker": {"queue": "chief-den"}}))
    assert not calls
    asyncio.run(hw.startup(c, {"profile": "live", "worker": {"queue": "chief-plt"}}))
    assert calls == [c]

    from orchestrator import worker
    assert hw.VmHealthMonitorWorkflow in worker.WORKFLOWS
    assert hw.vm_health_monitor_activity in worker.ACTS


def test_watchdog_unit_files_and_settings(cfg, monkeypatch):
    from orchestrator import config
    d = ROOT / "deploy" / "vm" / "health-monitor"
    timer = (d / "vm-health-watchdog.timer").read_text()
    service = (d / "vm-health-watchdog.service").read_text()
    assert "OnCalendar=*:0/10" in timer
    assert "--watchdog" in service and "/usr/bin/python3 -I" in service
    assert "chief-orch-runtime" not in service
    assert subprocess.run(["bash", "-n", str(d / "install.sh")]).returncode == 0

    p = Path(cfg["runtime"]) / "monitor.json"
    p.write_text(json.dumps({"private_words": ["example"]}))
    assert config.health_monitor_settings({"VM_HEALTH_MONITOR_CONFIG": str(p)}) == {"private_words": ["example"]}
    assert config.health_monitor_settings({"VM_HEALTH_MONITOR_CONFIG": str(p) + ".none"}) == {}

    monkeypatch.setattr(config, "load", lambda: {
        "temporal": {"target": "temporal.example.invalid:17233", "namespace": "agentops"},
        "vm_dispatch": {"state_file": "var/dispatch.json"}})
    monkeypatch.setattr(config, "health_monitor_settings", lambda: {})
    assert hw.runtime_settings()["vm_dispatch_state"].endswith("var/dispatch.json")
