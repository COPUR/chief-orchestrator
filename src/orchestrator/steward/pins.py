"""Rollback-pin protection: packages that must survive any cleanup (Ali, 9 Dec 2026)."""
from __future__ import annotations
import json, pathlib


def rollback_pins(c):
    """Package ids that are rollback targets: packages carrying a pinned feature, packages referenced by a plan's rolled_back list,
    the first (baseline) package per repo, explicit pins in var/steward/pins.json, and the last N verified per repo."""
    rel = c.get("release", {})
    pins = set()
    pk = pathlib.Path(rel.get("packages_dir", "/nonexistent"))
    by_repo = {}
    for f in sorted(pk.glob("*.json")) if pk.exists() else []:
        try:
            p = json.loads(f.read_text())
        except ValueError:
            continue
        by_repo.setdefault(p.get("repo"), []).append(p)
        if any(ft.get("pinned") for ft in p.get("features", [])) or p.get("rolled_back"):
            pins.add(p["package_id"])
    keep = c["lifecycle"]["safety"]["protect"].get("keep_last_verified_packages", 3)
    for repo, ps in by_repo.items():
        ps.sort(key=lambda p: p.get("created") or "")
        pins.add(ps[0]["package_id"])
        pins.update(p["package_id"] for p in ps[-keep:])
    plans = pathlib.Path(rel.get("plans_dir", "/nonexistent"))
    for f in plans.glob("*.json") if plans.exists() else []:
        try:
            for rb in (json.loads(f.read_text()).get("rolled_back") or []):
                if isinstance(rb, dict) and rb.get("package_id"):
                    pins.add(rb["package_id"])
        except ValueError:
            continue
    extra = pathlib.Path(c["paths"]["var_dir"]) / "steward/pins.json"
    if extra.exists():
        try:
            pins.update(json.loads(extra.read_text()))
        except ValueError:
            pass
    return pins
