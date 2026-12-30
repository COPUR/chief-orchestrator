"""One canonical Report, built ONLY from source records (the owner, 9 Dec 2026 13:45): the release event log, Kaneo
(read-only SQL), CI/coverage KPIs (var/kpi.json), CVE findings (sweep record), the Artifact Steward audit, Gherkin journey
results (junit) and the intake store. Every number carries its source. A number whose source is missing is None with the
reason "no data"; nothing is estimated, interpolated or carried over. DORA keys are computed only where the records hold
the events; otherwise they are None with the reason."""
from __future__ import annotations
import datetime as dt, json, pathlib, subprocess, xml.etree.ElementTree as ET
from .. import config as C

SCHEMA = "report/1.0"


class ReportForbidden(PermissionError):
    pass


def _num(value, source, reason=None):
    return {"value": value, "source": source, **({"reason": reason} if value is None else {})}


def _parse_ts(s):
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def release_numbers(c, since, events_store=None):
    try:
        from .. import events as E
        st = events_store if events_store is not None else E.store(c)
        evs = [r["event"] for repo in [r["slug"] for r in c["repos"] if r["enabled"]] for r in st.read(repo)]
    except Exception as e:
        return {k: _num(None, "release event log", f"no data: {type(e).__name__}") for k in ("verified", "rejected", "rollbacks", "features_changed")}
    win = [e for e in evs if (_parse_ts(e.get("ts")) or since) >= since]
    cnt = lambda *t: sum(1 for e in win if e["type"] in t)
    src = "release event log (" + ", ".join(r["slug"] for r in c["repos"] if r["enabled"]) + ")"
    return {"verified": _num(cnt("PackageVerified"), src), "rejected": _num(cnt("PackageRejected"), src),
            "rollbacks": _num(cnt("FeatureRolledBack"), src), "features_changed": _num(cnt("FeatureAdded", "FeatureChanged"), src)}


def kpi_numbers(r):
    f = pathlib.Path(r["kpi_file"])
    if not f.exists():
        return {k: _num(None, str(f), "no data: kpi.json not found") for k in ("coverage", "tests_total", "failed", "skipped", "kpi_status")}
    k = json.loads(f.read_text())
    return {"coverage": _num(k.get("coverage_lines"), str(f)), "tests_total": _num(k.get("tests_total"), str(f)),
            "failed": _num(k.get("failed"), str(f)), "skipped": _num(k.get("skipped"), str(f)), "kpi_status": _num(k.get("status"), str(f))}


def cve_numbers(r):
    f = pathlib.Path(r["sweep_file"])
    if not f.exists():
        return {"critical": _num(None, str(f), "no data: no sweep recorded"), "high": _num(None, str(f), "no data: no sweep recorded")}
    last = None
    for line in f.read_text().splitlines():
        try:
            last = json.loads(line)
        except ValueError:
            continue
    if not last:
        return {"critical": _num(None, str(f), "no data: empty sweep record"), "high": _num(None, str(f), "no data: empty sweep record")}
    crit = high = 0
    for p in last.get("prs") or []:
        fi = (p.get("recorded") or {}).get("findings") or {}
        crit += int(fi.get("critical") or 0); high += int(fi.get("high") or 0)
    return {"critical": _num(crit, f"{f} (latest sweep)"), "high": _num(high, f"{f} (latest sweep)")}


def steward_numbers(r, since):
    f = pathlib.Path(r["steward_audit"])
    if not f.exists():
        return {"actions": _num(None, str(f), "no data: steward audit not present on this host/branch")}
    n = 0
    for line in f.read_text().splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        t = _parse_ts(e.get("ts"))
        if t and t >= since:
            n += 1
    return {"actions": _num(n, str(f))}


def journey_numbers(r):
    f = pathlib.Path(r["junit_file"])
    if not f.exists():
        return {"journeys_passed": _num(None, str(f), "no data: junit not found"), "journeys_failed": _num(None, str(f), "no data: junit not found")}
    ok = bad = 0
    for tc in ET.fromstring(f.read_text()).iter("testcase"):
        if not str(tc.get("classname", "")).startswith(r["journey_prefix"]):
            continue
        if tc.find("failure") is not None or tc.find("error") is not None or tc.find("skipped") is not None:
            bad += 1
        else:
            ok += 1
    if ok + bad == 0:
        return {"journeys_passed": _num(None, str(f), "no data: no journey results"), "journeys_failed": _num(None, str(f), "no data: no journey results")}
    return {"journeys_passed": _num(ok, str(f)), "journeys_failed": _num(bad, str(f))}


def kaneo_numbers(c, run):
    i = C.intake(c)
    projects = sorted({str(v["kaneo_project"]) for v in i["families"].values() if v.get("kaneo_project")})
    src = "Kaneo (read-only SQL)"
    if not projects:
        return {"cards_by_status": _num(None, src, "no data: no Kaneo projects configured")}
    import re
    q = ",".join("'" + re.sub(r"[^A-Za-z0-9_-]", "", p) + "'" for p in projects)
    sql = f"select t.status, count(*) from task t join project p on p.id=t.project_id where p.slug in ({q}) group by t.status order by t.status"
    cmd = ["docker", "exec", "-i", i["sources"]["kaneo"]["pg_container"], "sh", "-c",
           'PGOPTIONS="-c default_transaction_read_only=on" psql -U "$POSTGRES_USER" -d kaneo -At -F "\x1f" -c "$0"', sql]
    try:
        p = run(cmd, capture_output=True, text=True, timeout=60)
    except Exception as e:
        return {"cards_by_status": _num(None, src, f"no data: {type(e).__name__}")}
    if p.returncode != 0:
        return {"cards_by_status": _num(None, src, "no data: Kaneo read failed")}
    d = {}
    for line in p.stdout.splitlines():
        if "\x1f" in line:
            s, n = line.split("\x1f", 1)
            d[s] = int(n)
    return {"cards_by_status": _num(d, src)}


def intake_numbers(store, since):
    if store is None:
        return {"items_by_status": _num(None, "intake store", "no data: store not available")}
    d = {}
    for r in store.all():
        t = _parse_ts(r.get("updated"))
        if t and t >= since:
            d[r["status"]] = d.get(r["status"], 0) + 1
    return {"items_by_status": _num(d, f"intake store {store.root}"),
            "design_items": _num(sum(1 for r in store.all() if r["item"].get("design_refs") and (_parse_ts(r.get("updated")) or since) >= since), "intake store")}


def dora(rel, days):
    v, rj = rel["verified"]["value"], rel["rejected"]["value"]
    src = rel["verified"]["source"]
    df = _num(None if v is None else round(v / days, 3), src, None if v is not None else "no data")
    cfr = _num(round(rj / (v + rj), 3) if (v is not None and rj is not None and (v + rj) > 0) else None, src,
               None if (v is not None and rj is not None and (v + rj) > 0) else "no data: no verified or rejected packages in the window")
    df["note"] = "verified release packages per day (Phase 0 records packages; it does not deploy)"
    cfr["note"] = "rejected / (verified + rejected) packages"
    return {"deployment_frequency": df, "change_failure_rate": cfr,
            "lead_time_for_changes": _num(None, "release event log", "no data: commit-to-release timestamps are not recorded yet"),
            "time_to_restore": _num(None, "release event log", "no data: incident open/close events are not recorded")}


def _v(n):
    return n["value"]


def narrative(nums):
    wins, risks, asks = [], [], []
    k, cve, j, it, rel = nums["ci"], nums["cve"], nums["journeys"], nums["intake"], nums["release"]
    if _v(k["kpi_status"]) == "met":
        wins.append(f"TDD KPIs met: branch coverage {_v(k['coverage'])} %, {_v(k['tests_total'])} tests, 0 failed, 0 skipped")
    elif _v(k["kpi_status"]) is not None:
        risks.append(f"TDD KPIs unmet (status {_v(k['kpi_status'])}, failed {_v(k['failed'])}, skipped {_v(k['skipped'])})")
    if _v(rel["verified"]):
        wins.append(f"{_v(rel['verified'])} release package(s) verified")
    if _v(rel["rejected"]):
        risks.append(f"{_v(rel['rejected'])} release package(s) rejected")
    if _v(j["journeys_failed"]) == 0 and _v(j["journeys_passed"]):
        wins.append(f"all {_v(j['journeys_passed'])} intake journeys green")
    elif _v(j["journeys_failed"]):
        risks.append(f"{_v(j['journeys_failed'])} intake journey(s) failing")
    if _v(cve["critical"]):
        risks.append(f"{_v(cve['critical'])} CRITICAL finding(s) open in the latest sweep (merge-blocking)")
    nr = (_v(it["items_by_status"]) or {}).get("needs_refinement", 0)
    if nr:
        asks.append(f"{nr} work item(s) need refinement (Gherkin acceptance or KPIs missing) before dispatch")
    missing = sorted({f"{g}.{n}" for g, grp in nums.items() for n, x in grp.items() if isinstance(x, dict) and x.get("value") is None})
    if missing:
        asks.append("data sources without records this window: " + ", ".join(missing))
    return wins, risks, asks


AUDIENCE_SECTIONS = {"engineering_daily": ("numbers", "wins", "risks", "asks"),
                     "po_weekly": ("numbers", "wins", "risks", "asks"),
                     "stakeholder_weekly": ("numbers", "wins", "risks", "asks", "dora")}
AUDIENCE_GROUPS = {"engineering_daily": ("ci", "cve", "journeys", "release", "kaneo", "intake", "steward"),
                   "po_weekly": ("intake", "kaneo", "journeys", "ci", "release"),
                   "stakeholder_weekly": ("release", "ci", "journeys", "cve", "intake")}


def build(c, audience, identity, store=None, run=subprocess.run, events_store=None, now=None) -> dict:
    if audience not in C.AUDIENCES:
        raise ReportForbidden(f"unknown audience {audience!r}")
    role = c["reports"]["audience_roles"][audience]
    roles = set((identity or {}).get("roles") or [])
    if role not in roles and "report.admin" not in roles:
        raise ReportForbidden(f"{(identity or {}).get('user')!r} lacks role {role} for the {audience} report")
    r = C.reports(c)
    now = now or dt.datetime.now(dt.timezone.utc)
    days = int(r["windows_days"][audience])
    since = now - dt.timedelta(days=days)
    nums = {"release": release_numbers(c, since, events_store), "ci": kpi_numbers(r), "cve": cve_numbers(r),
            "journeys": journey_numbers(r), "kaneo": kaneo_numbers(c, run), "intake": intake_numbers(store, since),
            "steward": steward_numbers(r, since)}
    wins, risks, asks = narrative(nums)
    rep = {"schema": SCHEMA, "audience": audience, "generated_at": now.isoformat(timespec="seconds"),
           "window": {"from": since.isoformat(timespec="seconds"), "to": now.isoformat(timespec="seconds"), "days": days},
           "numbers": {g: nums[g] for g in AUDIENCE_GROUPS[audience]}, "wins": wins, "risks": risks, "asks": asks,
           "design_status": nums["intake"].get("design_items"), "built_by": (identity or {}).get("user")}
    if "dora" in AUDIENCE_SECTIONS[audience]:
        rep["dora"] = dora(nums["release"], days)
    return rep
