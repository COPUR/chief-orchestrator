"""Canonical Report: built only from source records, None + reason when a source is missing (never estimated), audience
sections, DORA only from recorded events, RBAC by audience, renderers."""
import datetime as dt, json, pathlib, sys, types
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator.intake import model as M
from orchestrator.reports import model as R, render as RD

NOW = dt.datetime(2026, 12, 9, 10, 0, tzinfo=dt.timezone.utc)
ALL = {"user": "lead", "roles": ["report.engineering", "report.po", "report.stakeholder"]}


class Events:
    def __init__(self, evs):
        self.evs = evs

    def read(self, repo):
        return [{"event": e} for e in self.evs] if repo == "den" else []


def ev(t, days_ago):
    return {"type": t, "ts": (NOW - dt.timedelta(days=days_ago)).isoformat()}


def run_ok(cmd, **kw):
    return types.SimpleNamespace(returncode=0, stdout="done\x1f4\nto-do\x1f2\n", stderr="")


def seed(tmp_path):
    (tmp_path / "kpi.json").write_text(json.dumps({"status": "met", "coverage_lines": 97.4, "tests_total": 500, "failed": 0, "skipped": 0}))
    (tmp_path / "sweep.jsonl").write_text("garbage\n" + json.dumps({"prs": [{"recorded": {"findings": {"critical": 1, "high": 2}}}, {"recorded": {}}]}) + "\n")
    (tmp_path / "junit.xml").write_text('<testsuite><testcase classname="tests.acceptance.test_intake_journeys" name="a"/>'
                                        '<testcase classname="tests.acceptance.test_intake_journeys" name="b"><failure/></testcase>'
                                        '<testcase classname="tests.unit.x" name="c"/></testsuite>')
    (tmp_path / "steward.jsonl").write_text(json.dumps({"ts": NOW.isoformat()}) + "\nbad\n" + json.dumps({"ts": "2020-01-01T00:00:00Z"}) + "\n")


def test_full_report_from_records(tmp_path):
    c = F.make_cfg(tmp_path); seed(tmp_path)
    st = F.make_ctx(tmp_path, c).store
    w = M.WorkItem("figma", "f:1", title="t", design_refs=["https://www.figma.com/design/FIGMAFAKEFILE0000000/x"]).to_dict()
    st.upsert(w, "u"); st.update(w["id"], status="needs_refinement")
    evs = Events([ev("PackageVerified", 1), ev("PackageVerified", 2), ev("PackageRejected", 3), ev("PackageVerified", 30), ev("FeatureRolledBack", 1)])
    rep = R.build(c, "stakeholder_weekly", ALL, store=st, run=run_ok, events_store=evs, now=NOW)
    n = rep["numbers"]
    assert n["release"]["verified"]["value"] == 2 and n["release"]["rejected"]["value"] == 1 and n["release"]["rollbacks"]["value"] == 1
    assert n["ci"]["coverage"]["value"] == 97.4 and n["cve"]["critical"]["value"] == 1 and n["journeys"]["journeys_failed"]["value"] == 1
    assert n["intake"]["items_by_status"]["value"] == {"needs_refinement": 1} and rep["design_status"]["value"] == 1
    assert rep["dora"]["deployment_frequency"]["value"] == round(2 / 7, 3) and rep["dora"]["change_failure_rate"]["value"] == round(1 / 3, 3)
    assert rep["dora"]["lead_time_for_changes"]["value"] is None and "no data" in rep["dora"]["time_to_restore"]["reason"]
    assert any("TDD KPIs met" in x for x in rep["wins"]) and any("CRITICAL" in x for x in rep["risks"])
    assert any("need refinement" in x for x in rep["asks"]) and "kaneo" not in rep["numbers"]
    eng = R.build(c, "engineering_daily", ALL, store=st, run=run_ok, events_store=evs, now=NOW)
    assert eng["numbers"]["kaneo"]["cards_by_status"]["value"] == {"done": 4, "to-do": 2} and eng["numbers"]["steward"]["actions"]["value"] == 1
    assert "dora" not in eng and eng["window"]["days"] == 1


def test_missing_sources_are_none_with_reason_never_estimated(tmp_path):
    c = F.make_cfg(tmp_path)

    class Broken:
        def read(self, repo):
            raise OSError("db down")
    rep = R.build(c, "engineering_daily", ALL, store=None, run=lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr=""),
                  events_store=Broken(), now=NOW)
    flat = [x for g in rep["numbers"].values() for x in g.values()]
    assert flat and all(x["value"] is None and x["reason"].startswith("no data") for x in flat)
    assert rep["wins"] == [] and any("without records" in a for a in rep["asks"])
    r2 = R.build(c, "engineering_daily", ALL, run=lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()), events_store=Events([]), now=NOW)
    assert r2["numbers"]["kaneo"]["cards_by_status"]["reason"] == "no data: FileNotFoundError"
    (tmp_path / "sweep.jsonl").write_text("\n")
    (tmp_path / "junit.xml").write_text('<testsuite><testcase classname="tests.unit.x" name="c"/></testsuite>')
    r3 = R.build(c, "stakeholder_weekly", ALL, events_store=Events([]), run=run_ok, now=NOW)
    assert r3["numbers"]["cve"]["critical"]["value"] is None and r3["numbers"]["journeys"]["journeys_passed"]["value"] is None
    assert r3["dora"]["change_failure_rate"]["value"] is None and r3["dora"]["deployment_frequency"]["value"] == 0


def test_kpi_unmet_and_rejections_become_risks(tmp_path):
    c = F.make_cfg(tmp_path)
    (tmp_path / "kpi.json").write_text(json.dumps({"status": "unmet", "failed": 2, "skipped": 0}))
    rep = R.build(c, "po_weekly", ALL, events_store=Events([ev("PackageRejected", 1)]), run=run_ok, now=NOW)
    assert any("unmet" in r for r in rep["risks"]) and any("rejected" in r for r in rep["risks"])


def test_rbac_by_audience(tmp_path):
    c = F.make_cfg(tmp_path)
    with pytest.raises(R.ReportForbidden):
        R.build(c, "po_weekly", {"user": "eng", "roles": ["report.engineering"]}, events_store=Events([]), run=run_ok, now=NOW)
    with pytest.raises(R.ReportForbidden):
        R.build(c, "board_monthly", ALL, now=NOW)
    with pytest.raises(R.ReportForbidden):
        R.build(c, "po_weekly", None, now=NOW)
    assert R.build(c, "po_weekly", {"user": "a", "roles": ["report.admin"]}, events_store=Events([]), run=run_ok, now=NOW)["built_by"] == "a"


def test_kaneo_numbers_without_projects(tmp_path):
    c = F.make_cfg(tmp_path, {"repos": []})
    assert R.kaneo_numbers(c, run_ok)["cards_by_status"]["value"] is None


def test_renderers(tmp_path):
    c = F.make_cfg(tmp_path); seed(tmp_path)
    rep = R.build(c, "stakeholder_weekly", ALL, events_store=Events([]), run=run_ok, now=NOW)
    md, txt, html = RD.to_markdown(rep), RD.to_text(rep), RD.to_html(rep)
    assert md.startswith("# Stakeholder weekly report") and "## DORA" in md and "(source:" in md
    assert not txt.startswith("#") and "<h1>" in html and "<script" not in html
    rep["wins"] = ["<script>alert(1)</script>"]
    assert "&lt;script&gt;" in RD.to_html(rep)
    assert RD.fmt(None) == "no data" and RD.fmt({"value": {}}) == "0" and "2026-12-02" in RD.subject(rep)
    assert "design work items" in RD.design_status_text(rep)
