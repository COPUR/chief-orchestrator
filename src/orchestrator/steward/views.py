"""Read model for the Chief Arena "Disk" tab and /metrics. Read-only: never deletes, never starts anything."""
from __future__ import annotations
import json, pathlib
from . import alerts as AL, audit as AU, metrics as MX

GIB = 1024 ** 3


def _json(p, default):
    try:
        return json.loads(pathlib.Path(p).read_text())
    except (OSError, ValueError):
        return default


def docker_usage(ctx):
    try:
        df = ctx.docker.system_df()
    except Exception as e:
        return {"error": type(e).__name__}
    def tot(k, key="Size"):
        return sum(int(x.get(key) or 0) for x in (df.get(k) or []))
    vols = sum(int((v.get("UsageData") or {}).get("Size") or 0) for v in (df.get("Volumes") or []))
    return {"images_bytes": tot("Images"), "build_cache_bytes": tot("BuildCache"), "volumes_bytes": vols,
            "containers_bytes": tot("Containers", "SizeRw"), "layers_bytes": int(df.get("LayersSize") or 0)}


def disk(c, ctx, audit):
    var = pathlib.Path(c["steward"]["var_dir"])
    plat = ctx.platform
    host = plat.disk(plat.var("work_root"))
    vm = plat.var("docker_vm_dir")
    inv = _json(var / "inventory.json", {})
    per_stack = {}
    for r in inv.get("rows", []):
        k = r.get("rule") or "unknown"
        per_stack[k] = per_stack.get(k, 0) + int(r["bytes"])
    try:
        rows = audit.rows()
    except Exception as e:
        rows, err = [], type(e).__name__
    else:
        err = None
    recs = AU.records(rows)
    thr = c["lifecycle"]["triggers"]["threshold_free_gib"]
    return {"version": c["steward"]["version"], "platform": plat.name, "lifecycle_schema": c["lifecycle"].get("schema_version"),
            "host": {"free_bytes": host["free"], "total_bytes": host["total"], "free_gib": round(host["free"] / GIB, 2),
                     "threshold_gib": thr, "refuse_heavy_gib": c["lifecycle"]["safety"]["mac_guard"]["refuse_heavy_below_free_gib"],
                     "status": "ok" if host["free"] / GIB >= thr else "low"},
            "docker": docker_usage(ctx), "docker_vm_disk": {"path": vm, "note": "Docker-VM disk; freeing inside Docker returns space to the host only after the VM disk is trimmed"},
            "per_stack": per_stack, "unknown": inv.get("unknown", []), "report_only": inv.get("report_only", {}), "inventory_ts": inv.get("ts"),
            "last_run": _json(var / "last.json", None) and {k: v for k, v in _json(var / "last.json", {}).items() if k != "results"},
            "recent_deletes": [r for r in recs if r["action"] == "delete"][-25:][::-1],
            "awaiting_approval": _json(var / "approvals.json", []), "alerts": AL.recent(c, 10)[::-1],
            "weekly_reclaimed_bytes": AU.weekly_reclaimed(rows), "audit_chain": AU.verify(rows) if rows else {"ok": True, "count": 0},
            "audit_error": err}


def metrics(c, ctx, audit):
    try:
        rows = audit.rows()
    except Exception:
        rows = []
    return MX.render(c, rows, free_bytes=ctx.platform.disk(ctx.platform.var("work_root"))["free"])
