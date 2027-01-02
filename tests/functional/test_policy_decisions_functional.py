"""Functional (9 Dec 2026, the owner's decisions 1,3,5): export CLI, findings + evidence label in the GUI API, runner passthrough."""
import json, pathlib, subprocess, sys, threading, urllib.request, urllib.error
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import auth as A, config as C, events as E, export as X, ingest as I, release as R, release_cli as CLI, web as W

ROOT = pathlib.Path(__file__).resolve().parents[2]


def run(fx, *args):
    import os
    env = {**os.environ, "CHIEF_CONFIG": str(fx.cfg_path), "PYTHONPATH": str(ROOT / "src")}
    r = subprocess.run([str(ROOT / "bin/release"), *args], capture_output=True, text=True, env=env, timeout=120)
    return r.returncode, r.stdout, r.stderr


def test_cli_export_writes_dot_release_and_check_tracks_the_log(fxrepo, tmp_path):
    assert run(fxrepo, "backfill", "fx", str(fxrepo.backfill))[0] == 0
    wt = tmp_path / "worktree"
    code, out, err = run(fxrepo, "export", "fx", "--to", str(wt)); assert code == 0, err
    j = json.loads(out); p = wt / ".release/events.jsonl"
    assert j["count"] == 3 and pathlib.Path(j["path"]) == p and p.exists()
    assert json.loads(run(fxrepo, "export", "fx", "--to", str(wt), "--check")[1])["status"] == "current"
    run(fxrepo, "plan", "fx", "--mvp", "MVP-2", "--pause", "F2")
    code, out, _ = run(fxrepo, "export", "fx", "--to", str(wt), "--check")
    assert code == 1 and json.loads(out)["status"] == "behind"                       # PRs must carry a current export
    assert run(fxrepo, "export", "fx", "--to", str(wt))[0] == 0
    assert json.loads(run(fxrepo, "export", "fx", "--to", str(wt), "--check")[1])["status"] == "current"
    assert run(fxrepo, "export", "ghost", "--to", str(wt))[0] == 2


def test_export_default_dir_comes_from_config(fxrepo, monkeypatch, capsys):
    monkeypatch.setenv("CHIEF_CONFIG", str(fxrepo.cfg_path)); C.cfg(reload=True)
    try:
        CLI.main(["backfill", "fx", str(fxrepo.backfill)]); capsys.readouterr()
        assert CLI.main(["export", "fx"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["path"] == str(pathlib.Path(C.cfg()["release"]["export_dir"]) / "fx/.release/events.jsonl")
    finally:
        monkeypatch.delenv("CHIEF_CONFIG"); C.cfg(reload=True)


@pytest.fixture
def web(fxrepo):
    c = C.load(path=fxrepo.cfg_path, env={}); s = E.store(c); I.backfill(s, fxrepo.backfill)
    R.build(c, s, "fx", "MVP-1", fxrepo.c1); R.regress(c, s, "fx", "fx-1.0.0"); R.verify(c, s, "fx", "fx-1.0.0")
    users = A.Users({"vic": {"hash": A.hash_password("pw", iterations=1000), "role": "viewer"}})
    sv = W.make_server(c, users=users, store=s, lanes=lambda cfg: {}, port=0)
    threading.Thread(target=sv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{sv.server_address[1]}"
    r = urllib.request.urlopen(urllib.request.Request(base + "/api/login", data=json.dumps({"user": "vic", "password": "pw"}).encode(), method="POST"))
    ck = r.headers["Set-Cookie"].split(";")[0]
    get = lambda p: urllib.request.urlopen(urllib.request.Request(base + p, headers={"Cookie": ck}))
    yield c, get, base
    sv.shutdown()


def test_packages_api_labels_the_evidence(web):
    c, get, _ = web
    pk = json.loads(get("/api/packages?repo=fx").read())["packages"][0]
    assert pk["evidence"] == "precheck" and "not re-run" in pk["evidence_label"] and pk["regression"]["runner"] == "manifest"


def test_findings_api_shows_high_as_recorded_and_critical_as_blocking(web, tmp_path):
    c, get, base = web
    f = pathlib.Path(c["paths"]["var_dir"]) / "sweep.dryrun.jsonl"; f.parent.mkdir(parents=True, exist_ok=True)
    rec = lambda pr, cr, hi, ts: {"state": "done_dry_run", "ts": ts, "prs": [
        {"pr": pr, "card": f"DEN-{pr}", "title": "t", "decision": "report_only", "blocking": ["security"] if cr else [],
         "recorded": {"findings": {"critical": cr, "high": hi, "blocking_severity": "critical",
                                   "details": [{"source": "foxguard", "id": "js/xss", "where": "a.js:7"}]}}}]}
    f.write_text("\n".join(json.dumps(x) for x in [rec(31, 6, 1, "2026-12-09T08:00:00Z"), rec(31, 0, 4, "2026-12-09T09:00:00Z"), rec(8, 0, 0, "2026-12-09T09:00:00Z")]) + "\n")
    j = json.loads(get("/api/findings").read())
    assert j["blocking_severity"] == "critical" and [p["pr"] for p in j["prs"]] == [31, 8]
    p31 = j["prs"][0]; assert p31["critical"] == 0 and p31["high"] == 4 and p31["status"] == "recorded" and p31["details"][0]["id"] == "js/xss"
    assert j["totals"] == {"critical": 0, "high": 4}
    f.write_text(json.dumps(rec(5, 2, 0, "2026-12-09T10:00:00Z")) + "\n")
    assert json.loads(get("/api/findings").read())["prs"][0]["status"] == "blocking"
    f.write_text("not json\n{}\n")
    assert json.loads(get("/api/findings").read())["prs"] == []
    f.unlink()
    assert json.loads(get("/api/findings").read())["prs"] == []
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(base + "/api/findings")
    assert e.value.code == 401


def test_cli_regress_runner_flag_labels_precheck(fxrepo):
    run(fxrepo, "backfill", "fx", str(fxrepo.backfill)); run(fxrepo, "build", "fx", "MVP-1", "--sha", fxrepo.c1)
    out = json.loads(run(fxrepo, "regress", "fx", "fx-1.0.0", "--runner", "manifest")[1])
    assert out["evidence"] == "precheck"
    code, text, _ = run(fxrepo, "regress", "fx", "fx-1.0.0", "--runner", "nope"); assert code != 0


def test_gui_assets_carry_findings_panel_and_evidence_chip():
    ui = ROOT / "src/orchestrator/webui"
    assert 'id="findings"' in (ui / "index.html").read_text()
    js = (ui / "app.js").read_text()
    assert "/api/findings" in js and "pre-check" in js and "re-executed" in js and "critical blocks" in js
