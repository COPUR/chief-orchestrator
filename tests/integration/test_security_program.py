"""Integration: SecurityProgram child workflow on the real Temporal server with real tools on a planted local repo."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from orchestrator import activities as A
from orchestrator.workflows import SecurityProgram

def lock(v):
    return {"name": "fx", "version": "1.0.0", "lockfileVersion": 3, "requires": True,
            "packages": {"": {"name": "fx", "version": "1.0.0", "dependencies": {"lodash": v}},
                         "node_modules/lodash": {"version": v, "resolved": f"https://registry.npmjs.org/lodash/-/lodash-{v}.tgz"}}}


LOCK = lock("4.17.20")


def _run(run_in_worker, monkeypatch, local_repo, head):
    monkeypatch.setitem(A.MIRRORS, "test/fixture", local_repo)
    snap = {"pr": 0, "head": head, "base": local_repo.base, "local": True, "checks": [], "events": [], "reviews": []}

    async def scenario(c, q):
        h = await c.start_workflow(SecurityProgram.run, {"chief": "DEN", "repo": "test/fixture", "snap": snap},
                                   id=f"it-sec-{head[:8]}", task_queue=q)
        return await h.result(), await h.describe()
    return run_in_worker(scenario)


def test_clean_change_is_clean_and_sets_search_attributes(run_in_worker, monkeypatch, local_repo):
    head = local_repo.branch("clean", {"b.js": "exports.s=(a,b)=>a-b;\n"})
    res, desc = _run(run_in_worker, monkeypatch, local_repo, head)
    assert res["ok"], res["violations"]
    sa = {p.key.name: p.value for p in desc.typed_search_attributes}
    assert sa["SecurityStatus"] == "clean" and sa["CveHighCritical"] == 0
    assert "zerosec" in res["metrics"] and res["metrics"]["zerosec"]["sbom"]["new_total"] == 0


def test_planted_cve_blocks_and_is_recorded_on_dashboard_attributes(run_in_worker, monkeypatch, local_repo):
    # Owner's decision (9 Dec 2026): only CRITICAL blocks, so the planted dependency must carry a critical advisory
    # (lodash 4.17.4: CVE-2019-10744, critical).
    head = local_repo.branch("vuln", {"package.json": json.dumps({"name": "fx", "dependencies": {"lodash": "4.17.4"}}),
                                      "package-lock.json": json.dumps(lock("4.17.4"))})
    res, desc = _run(run_in_worker, monkeypatch, local_repo, head)
    assert not res["ok"]
    assert any(v["code"] == "new_advisory" for v in res["violations"])
    sa = {p.key.name: p.value for p in desc.typed_search_attributes}
    assert sa["SecurityStatus"] == "blocked" and sa["CveHighCritical"] >= 1


def test_planted_high_cve_is_recorded_but_does_not_block(run_in_worker, monkeypatch, local_repo):
    head = local_repo.branch("high", {"package.json": json.dumps({"name": "fx", "dependencies": {"lodash": "4.17.20"}}),
                                      "package-lock.json": json.dumps(LOCK)})
    res, desc = _run(run_in_worker, monkeypatch, local_repo, head)
    assert res["ok"], res["violations"]
    assert res["metrics"]["cve"]["new_review_count"] >= 1


def test_den_sweep_schedule_stays_paused(run_in_worker):
    """Rule (the owner 9 Dec 05:53, generalised 07:08): den-sweep is paused IF AND ONLY IF the DEN PAT keychain entry is missing.
    Existence check only (no -w): the token is never read or printed."""
    async def scenario(c, q):
        d = await c.get_schedule_handle("den-sweep").describe()
        return d.schedule.state.paused
    from orchestrator import schedule_ctl
    paused = run_in_worker(scenario)
    present = schedule_ctl.pat_present()
    assert schedule_ctl.rule_holds(present, paused), f"paused={paused} but keychain entry present={present}"
