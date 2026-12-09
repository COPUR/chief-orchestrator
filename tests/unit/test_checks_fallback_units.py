"""Unit tests: CI checks must stay readable when the chief PAT lacks Checks:read (fail-closed, never assume green)."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from temporalio.testing import ActivityEnvironment
from orchestrator import activities as A

VIEW = {"number": 7, "state": "OPEN", "headRefOid": "h", "baseRefOid": "b", "mergeStateStatus": "CLEAN", "mergedAt": None,
        "reviews": [], "statusCheckRollup": [{"name": "Quality", "conclusion": "SUCCESS"}]}


def setup(monkeypatch, pat_ok_for_rollup, login_ok_for_rollup):
    calls = []

    def fake_gh(chief, args):
        calls.append(("pat", "statusCheckRollup" in " ".join(args)))
        if "statusCheckRollup" in " ".join(args) and not pat_ok_for_rollup:
            raise RuntimeError("gh ['pr','view'] failed: Resource not accessible by personal access token")
        d = dict(VIEW)
        if "statusCheckRollup" not in " ".join(args):
            d.pop("statusCheckRollup")
        return json.dumps(d), "keychain:chief.den.github-pat"

    def fake_login(args):
        calls.append(("login", True))
        if not login_ok_for_rollup:
            raise RuntimeError("login failed")
        return json.dumps({"statusCheckRollup": VIEW["statusCheckRollup"]})
    monkeypatch.setattr(A, "_gh", fake_gh)
    monkeypatch.setattr(A, "_gh_login_json", fake_login)
    monkeypatch.setattr(A, "_gh", fake_gh)
    return calls


def _snap_timeline(monkeypatch):
    orig = A._gh

    def wrap(chief, args):
        if args[0] == "api":
            return "", "id"
        return orig(chief, args)
    monkeypatch.setattr(A, "_gh", wrap)


def test_checks_from_pat_when_allowed(monkeypatch):
    setup(monkeypatch, True, True); _snap_timeline(monkeypatch)
    s = ActivityEnvironment().run(A.pr_snapshot, "DEN", "o/r", 7)
    assert s["checks_source"] == "chief-pat" and len(s["checks"]) == 1


def test_checks_fall_back_to_readonly_login_and_are_labelled(monkeypatch):
    setup(monkeypatch, False, True); _snap_timeline(monkeypatch)
    s = ActivityEnvironment().run(A.pr_snapshot, "DEN", "o/r", 7)
    assert s["checks_source"] == "gh-login(read-only fallback)" and len(s["checks"]) == 1
    assert s["gh_identity"] == "keychain:chief.den.github-pat"


def test_checks_unavailable_is_not_green(monkeypatch):
    setup(monkeypatch, False, False); _snap_timeline(monkeypatch)
    s = ActivityEnvironment().run(A.pr_snapshot, "DEN", "o/r", 7)
    assert s["checks_source"] == "unavailable" and s["checks"] == []
    assert ActivityEnvironment().run(A.evaluate_ci, s, "DEN")["ok"] is False
