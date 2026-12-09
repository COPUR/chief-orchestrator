"""Functional: bin/release CLI (plan / rollback / events / backfill / build / regress / verify) against a file store."""
import json, os, pathlib, subprocess, sys
ROOT = pathlib.Path(__file__).resolve().parents[2]


def run(fx, *args):
    env = {**os.environ, "CHIEF_CONFIG": str(fx.cfg_path), "PYTHONPATH": str(ROOT / "src")}
    r = subprocess.run([str(ROOT / "bin/release"), *args], capture_output=True, text=True, env=env, timeout=120)
    return r.returncode, r.stdout, r.stderr


def test_cli_end_to_end(fxrepo):
    assert run(fxrepo, "backfill", "fx", str(fxrepo.backfill))[0] == 0
    code, out, err = run(fxrepo, "build", "fx", "MVP-1", "--sha", fxrepo.c1); assert code == 0, err
    assert json.loads(out)["package_id"] == "fx-1.0.0"
    assert run(fxrepo, "regress", "fx", "fx-1.0.0")[0] == 0 and run(fxrepo, "verify", "fx", "fx-1.0.0")[0] == 0
    run(fxrepo, "build", "fx", "MVP-2", "--sha", fxrepo.c2); run(fxrepo, "regress", "fx", "fx-2.0.0")
    assert json.loads(run(fxrepo, "verify", "fx", "fx-2.0.0")[1])["verdict"] == "verified"
    code, out, _ = run(fxrepo, "plan", "fx", "--mvp", "MVP-2", "--pause", "F2", "--replay", "F1")
    assert code == 0 and json.loads(out)["paused"] == ["F2"]
    code, out, _ = run(fxrepo, "rollback", "fx", "F1")
    assert code == 0 and json.loads(out)["rolled_back"][0]["to_version"] == 1
    code, out, _ = run(fxrepo, "rollback", "fx", "F1", "--to", "7")
    assert code == 2 and "version 7" in out
    code, out, _ = run(fxrepo, "events", "fx", "--verify")
    assert code == 0 and json.loads(out)["chain"]["ok"] is True
    assert run(fxrepo, "nonsense")[0] != 0
