"""Release gamification on top of the canvas XP model: XP per verified/rejected package, inherited-green bonus,
clean-rollback bonus, day streaks and badges, merged into the chief leaderboard."""
from __future__ import annotations
import datetime as dt


def release_xp(evs, xp):
    out = {}
    for e in sorted(evs, key=lambda e: e["ts"]):
        if e["type"] not in ("PackageVerified", "PackageRejected"):
            continue
        r = out.setdefault(e["repo"], {"xp": 0, "verified": 0, "rejected": 0, "green_inherited": 0, "streak_days": 0,
                                       "badges": [], "_days": set(), "_rollback": False, "_cve": True})
        d = e["data"]; reg = d.get("regression") or {}
        if e["type"] == "PackageVerified":
            g = int(reg.get("inherited_green") or 0)
            r["verified"] += 1; r["green_inherited"] += g
            r["xp"] += xp["verified_package"] + min(g * xp["green_inherited_test"], xp["green_inherited_cap"])
            if d.get("rollback"):
                r["xp"] += xp["clean_rollback"]; r["_rollback"] = True
            if d.get("cve_high_critical") != 0:
                r["_cve"] = False
            r["_days"].add(e["ts"][:10])
        else:
            r["rejected"] += 1; r["xp"] += xp["rejected_package"]
    for r in out.values():
        days = sorted(dt.date.fromisoformat(x) for x in r.pop("_days"))
        streak = 0
        if days:
            streak, cur = 1, days[-1]
            while cur - dt.timedelta(days=1) in days:
                streak += 1; cur -= dt.timedelta(days=1)
        r["streak_days"] = streak
        b = []
        if r["verified"] and not r["rejected"]:
            b.append("zero-regression")
        if r.pop("_rollback"):
            b.append("clean-rollback")
        if r.pop("_cve") and r["verified"]:
            b.append("cve-clean")
        r["badges"] = b
    return out


def leaderboard(release, seed, chief_of):
    rows = {n: {"name": n, "xp": x, "base_xp": x, "release_xp": 0} for n, x in seed.get("chiefs", {}).items()}
    for slug, r in release.items():
        n = chief_of.get(slug, slug.upper())
        row = rows.setdefault(n, {"name": n, "xp": 0, "base_xp": 0, "release_xp": 0})
        row["release_xp"] += r["xp"]; row["xp"] = row["base_xp"] + row["release_xp"]
    return sorted(rows.values(), key=lambda r: (-r["xp"], r["name"]))
