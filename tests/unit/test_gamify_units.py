"""Unit: release XP, streaks, badges and the combined repo/chief leaderboard (reuses the canvas XP model)."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from orchestrator import events as E, gamify as G

XP = {"verified_package": 40, "rejected_package": -20, "green_inherited_test": 5, "green_inherited_cap": 50, "clean_rollback": 30}


def v(day, green=3, rollback=False, cve=0, t="PackageVerified"):
    return E.make_event(t, "den", actor="orchestrator", ts=f"2026-12-{day:02d}T05:00:00Z",
                        data={"package_id": f"den-{day}", "regression": {"inherited_green": green, "lost": 0, "failing": 0},
                              "rollback": rollback, "cve_high_critical": cve})


def test_xp_streak_and_badges():
    r = G.release_xp([v(7), v(8, green=20), v(9, rollback=True)], XP)["den"]
    assert r["verified"] == 3 and r["xp"] == 3 * 40 + 15 + 50 + 15 + 30
    assert r["streak_days"] == 3 and set(r["badges"]) == {"zero-regression", "clean-rollback", "cve-clean"}


def test_rejected_breaks_zero_regression_and_costs_xp():
    rej = E.make_event("PackageRejected", "den", actor="o", ts="2026-12-09T06:00:00Z",
                       data={"package_id": "den-x", "regression": {"inherited_green": 0, "lost": 1, "failing": 0}})
    r = G.release_xp([v(7), rej], XP)["den"]
    assert r["xp"] == 40 + 15 - 20 and "zero-regression" not in r["badges"] and r["rejected"] == 1


def test_cve_badge_needs_known_zero():
    assert "cve-clean" not in G.release_xp([v(7, cve=None)], XP)["den"]["badges"]
    assert G.release_xp([], XP) == {}


def test_leaderboard_merges_chief_seed_and_repo_release_xp():
    seed = {"as_of": "2026-12-09T00:25+04:00", "chiefs": {"DEN": 910, "OPF": 1090}}
    rows = G.leaderboard({"den": {"xp": 200}}, seed, {"den": "DEN"})
    assert rows[0] == {"name": "DEN", "xp": 1110, "base_xp": 910, "release_xp": 200}
    assert rows[1]["name"] == "OPF" and rows[1]["release_xp"] == 0
