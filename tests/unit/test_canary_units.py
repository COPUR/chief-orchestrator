import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import canary


def test_whoami_reports_build_and_kpi(monkeypatch):
    monkeypatch.setenv("CHIEF_BUILD_ID", "v9"); monkeypatch.setenv("CHIEF_CANARY_FAIL", "1")
    assert canary.whoami() == {"build": "v9", "kpi_met": False}
    monkeypatch.delenv("CHIEF_CANARY_FAIL")
    assert canary.whoami()["kpi_met"] is True


def test_evaluate_all_branches():
    ok = {"kpi_met": {"v1": 1.0, "v2": 1.0}}
    assert canary.evaluate(ok)["action"] == "promote"
    assert canary.evaluate({"kpi_met": {"v1": 1.0, "v2": 0.5}})["action"] == "rollback"
    assert canary.evaluate({"kpi_met": {"v1": 1.0, "v2": 0.9}}, tolerance=0.2)["action"] == "promote"
    assert canary.evaluate({"kpi_met": {"v1": 1.0}})["action"] == "hold"


def test_cli_wrapper_builds_commands_and_raises(monkeypatch):
    seen = []

    class P:
        returncode, stdout, stderr = 0, "ok", ""
    monkeypatch.setattr(canary.subprocess, "run", lambda cmd, **k: (seen.append(cmd) or P()))
    assert canary.set_current("v1") == "ok"
    canary.set_ramp("v2", 25.0); canary.set_ramp("v2", None)
    assert "set-current-version" in seen[0] and "--percentage" in seen[1] and "--delete" in seen[2]
    assert all("--deployment-name" in c and "chief-den-canary" in c for c in seen)
    P.returncode, P.stderr = 1, "no such version"
    with pytest.raises(RuntimeError):
        canary.set_current("vX")
