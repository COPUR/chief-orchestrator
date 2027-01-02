"""Functional (9 Dec 2026, the owner's decision 3): the 'command' runner really re-runs the inherited suite in a worktree of the
package source SHA, through the global slot limiter, waiting while mac_guard defers. It is the default for verification;
the manifest runner is only a labelled pre-check."""
import json, pathlib, sys, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest, yaml
from orchestrator import config as C, events as E, ingest as I, limiter as L, release as R, release_wf as RW

SCRIPT = ("if grep -q trim src/f.ts; then echo 'T1 PASS' > {results}; else echo 'T1 FAIL' > {results}; fi; "
          "echo 'T2 PASS' >> {results}")


def variant(fx, **repo):
    doc = yaml.safe_load(fx.cfg_path.read_text())
    r = doc["repos"][0]; r.pop("test_runner", None); r.update(repo)
    p = fx.root / "cmd.yaml"; p.write_text(yaml.safe_dump(doc))
    c = C.load(path=p, env={}); s = E.store(c); I.backfill(s, fx.backfill)
    return c, s


@pytest.fixture
def guard_ok(monkeypatch):
    monkeypatch.setattr(R, "_guard", lambda: {"ok": True, "swap_used_mb": 1})


def cmd(script=SCRIPT, **kw):
    return {"test_command": ["sh", "-c", script], "results_format": "lines", **kw}


def test_command_is_the_default_runner_and_really_re_executes(fxrepo, guard_ok):
    c, s = variant(fxrepo, **cmd())                      # no test_runner given -> command
    R.build(c, s, "fx", "MVP-1", fxrepo.c1); R.build(c, s, "fx", "MVP-2", fxrepo.c2)
    r1 = R.regress(c, s, "fx", "fx-1.0.0")
    assert r1["runner"] == "command" and r1["evidence"] == "re-executed" and "re-run" in r1["label"]
    assert r1["own_tests"] == {"T1": "FAIL"}             # c1 has no trim(): a manifest would have said PASS
    assert r1["ok"] is False and r1["own_failing"] == ["T1"]    # re-executed runs also fail on the package's own red tests
    r2 = R.regress(c, s, "fx", "fx-2.0.0")
    assert r2["ok"] is True and r2["inherited"] == ["T1"] and r2["matrix"] == {"fx-1.0.0": {"F1": "green"}}
    assert r2["own_tests"] == {"T1": "PASS", "T2": "PASS"}


def test_a_failing_inherited_test_rejects_the_package(fxrepo, guard_ok):
    c, s = variant(fxrepo, **cmd("echo 'T1 FAIL' > {results}; echo 'T2 PASS' >> {results}"))
    R.build(c, s, "fx", "MVP-1", fxrepo.c1); R.build(c, s, "fx", "MVP-2", fxrepo.c2)
    rg = R.regress(c, s, "fx", "fx-2.0.0")
    assert rg["ok"] is False and rg["failing"] == ["T1"]
    v = R.verify(c, s, "fx", "fx-2.0.0")
    assert v["verdict"] == "rejected"
    last = s.read("fx")[-1]["event"]
    assert last["type"] == "PackageRejected" and last["data"]["regression"]["evidence"] == "re-executed"


def test_missing_result_is_a_lost_test_and_no_results_file_is_an_error(fxrepo, guard_ok):
    c, s = variant(fxrepo, **cmd("echo 'T2 PASS' > {results}"))
    R.build(c, s, "fx", "MVP-1", fxrepo.c1); R.build(c, s, "fx", "MVP-2", fxrepo.c2)
    assert R.regress(c, s, "fx", "fx-2.0.0")["lost"] == ["T1"]
    c2, s2 = variant(fxrepo, **cmd("true"))
    with pytest.raises(R.ReleaseError, match="no results"):
        R.regress(c2, s2, "fx", "fx-2.0.0")


def test_timeout_and_unknown_runner_and_missing_command(fxrepo, guard_ok):
    c, s = variant(fxrepo, **cmd("sleep 5", test_timeout_s=1))
    R.build(c, s, "fx", "MVP-1", fxrepo.c1)
    with pytest.raises(R.ReleaseError, match="timed out"):
        R.regress(c, s, "fx", "fx-1.0.0")
    with pytest.raises(R.ReleaseError, match="unknown runner"):
        R.regress(c, s, "fx", "fx-1.0.0", runner="magic")
    c3, s3 = variant(fxrepo, test_runner="manifest"); R.build(c3, s3, "fx", "MVP-1", fxrepo.c1)
    c3["repos"][0].pop("test_command", None)
    with pytest.raises(R.ReleaseError, match="test_command"):
        R.regress(c3, s3, "fx", "fx-1.0.0", runner="command")


def test_prepare_step_runs_first_and_env_is_minimal(fxrepo, guard_ok, monkeypatch):
    monkeypatch.setenv("SECRET_TOKEN_FOR_TEST", "should-not-leak"); monkeypatch.setenv("KEEP_ME", "yes")
    c, s = variant(fxrepo, test_prepare=["sh", "-c", "echo prepared > prep.txt"],
                   test_env_passthrough=["KEEP_ME"],
                   **cmd("test -f prep.txt && test -z \"$SECRET_TOKEN_FOR_TEST\" && test \"$KEEP_ME\" = yes && "
                         "echo 'T1 PASS' > {results} && echo 'T2 PASS' >> {results}"))
    R.build(c, s, "fx", "MVP-1", fxrepo.c1)
    assert R.regress(c, s, "fx", "fx-1.0.0")["own_tests"] == {"T1": "PASS"}
    c2, s2 = variant(fxrepo, test_prepare=["sh", "-c", "exit 3"], **cmd())
    R.build(c2, s2, "fx", "MVP-1", fxrepo.c1)
    with pytest.raises(R.ReleaseError, match="prepare"):
        R.regress(c2, s2, "fx", "fx-1.0.0")


def test_runner_waits_for_mac_guard_then_runs(fxrepo, monkeypatch):
    c, s = variant(fxrepo, **cmd()); R.build(c, s, "fx", "MVP-1", fxrepo.c1)
    seq = iter([{"ok": False}, {"ok": False}, {"ok": True, "swap_used_mb": 1}]); slept = []
    monkeypatch.setattr(R, "_guard", lambda: next(seq)); monkeypatch.setattr(L.time, "sleep", slept.append)
    assert R.regress(c, s, "fx", "fx-1.0.0")["evidence"] == "re-executed" and slept == [1, 1]


def test_runner_gives_up_with_slot_timeout_when_guard_never_clears(fxrepo, monkeypatch):
    c, s = variant(fxrepo, **cmd()); R.build(c, s, "fx", "MVP-1", fxrepo.c1)
    c["limiter"]["wait_s"] = 2
    real = time.sleep
    monkeypatch.setattr(R, "_guard", lambda: {"ok": False}); monkeypatch.setattr(L.time, "sleep", lambda s: real(0.01))
    with pytest.raises(L.SlotTimeout, match="mac_guard defers"):
        R.regress(c, s, "fx", "fx-1.0.0")


def test_slot_is_held_while_running_and_released_after(fxrepo, guard_ok):
    c, s = variant(fxrepo, **cmd("ls " + str(fxrepo.root / "locks") + " > {results}.slots; echo 'T1 PASS' > {results}; echo 'T2 PASS' >> {results}; cp {results}.slots " + str(fxrepo.root / "seen.txt")))
    R.build(c, s, "fx", "MVP-1", fxrepo.c1); R.regress(c, s, "fx", "fx-1.0.0")
    assert "slot-0" in (fxrepo.root / "seen.txt").read_text()
    assert not list((fxrepo.root / "locks").glob("slot-*"))


def test_activity_does_not_take_a_second_slot_for_the_command_runner(fxrepo, guard_ok, monkeypatch):
    c, s = variant(fxrepo, **cmd())
    monkeypatch.setenv("CHIEF_CONFIG", str(fxrepo.root / "cmd.yaml")); C.cfg(reload=True)
    monkeypatch.setattr(RW, "_guard", lambda: {"ok": True, "swap_used_mb": 99999})      # capacity 1: a nested acquire would deadlock
    try:
        RW.rel_build({"repo": "fx", "mvp": "MVP-1", "source_sha": fxrepo.c1})
        out = RW.rel_regress({"repo": "fx", "package_id": "fx-1.0.0"})
        assert out["evidence"] == "re-executed" and out["runner"] == "command"
        pre = RW.rel_regress({"repo": "fx", "package_id": "fx-1.0.0", "runner": "manifest"})
        assert pre["evidence"] == "precheck" and pre["slot"] == 0
    finally:
        monkeypatch.delenv("CHIEF_CONFIG"); C.cfg(reload=True)


def test_manifest_runner_is_labelled_precheck_in_result_and_event(fxrepo):
    c = C.load(path=fxrepo.cfg_path, env={}); s = E.store(c); I.backfill(s, fxrepo.backfill)
    R.build(c, s, "fx", "MVP-1", fxrepo.c1)
    rg = R.regress(c, s, "fx", "fx-1.0.0")
    assert rg["runner"] == "manifest" and rg["evidence"] == "precheck" and "not re-run" in rg["label"]
    R.verify(c, s, "fx", "fx-1.0.0")
    reg = s.read("fx")[-1]["event"]["data"]["regression"]
    assert reg["evidence"] == "precheck" and reg["runner"] == "manifest" and "pre-check" in reg["label"].lower()


def test_parse_results_formats():
    ids = ["A", "B", "C"]
    assert R.parse_results("lines", "A PASS\nB fail\n# c\n\n", ids, {}) == {"A": "PASS", "B": "FAIL", "C": "MISSING"}
    junit = '<testsuite><testcase classname="x.y" name="A"/><testcase classname="x.y" name="B"><failure/></testcase><testcase name="C"><skipped/></testcase></testsuite>'
    assert R.parse_results("junit", junit, ids, {}) == {"A": "PASS", "B": "FAIL", "C": "SKIP"}
    cuc = json.dumps([{"uri": "f/a.feature", "elements": [
        {"type": "scenario", "line": 3, "steps": [{"result": {"status": "passed"}}, {"result": {"status": "passed"}}]},
        {"type": "scenario", "line": 9, "steps": [{"result": {"status": "passed"}}, {"result": {"status": "failed"}}]},
        {"type": "background", "line": 1, "steps": []}]}])
    locs = {"A": "f/a.feature:3", "B": "f/a.feature:9", "C": "f/a.feature:20"}
    assert R.parse_results("cucumber-json", cuc, ids, locs) == {"A": "PASS", "B": "FAIL", "C": "MISSING"}
    with pytest.raises(R.ReleaseError, match="results_format"):
        R.parse_results("yaml", "", ids, {})
    with pytest.raises(R.ReleaseError, match="cannot parse"):
        R.parse_results("junit", "<<", ids, {})
    with pytest.raises(R.ReleaseError, match="cannot parse"):
        R.parse_results("cucumber-json", "nope", ids, {})
