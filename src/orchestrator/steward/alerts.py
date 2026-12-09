"""Alerts to Ali, only for: a new unknown artifact type, disk still below the threshold after a run, or a failed delete.
Each alert is a "needs Ali" record (var/steward/alerts.jsonl + audit) listing the top consumers by size. Report only."""
from __future__ import annotations
import json, pathlib
from . import audit as AU

GIB = 1024 ** 3


def top_consumers(inv, n=10):
    rows = list((inv or {}).get("rows", []))
    for name, paths in ((inv or {}).get("report_only") or {}).items():
        rows += [{"path": p, "bytes": b, "rule": f"report_only:{name}"} for p, b in paths.items()]
    return sorted(rows, key=lambda r: r["bytes"], reverse=True)[:n]


def evaluate(c, audit, rep=None, inv=None):
    thr = c["lifecycle"]["triggers"]["threshold_free_gib"]
    out = []
    if rep is not None and rep.get("free_gib_after") is not None and rep["free_gib_after"] < thr:
        out.append({"kind": "below_threshold", "free_gib": rep["free_gib_after"], "threshold_gib": thr,
                    "message": f"Free space {rep['free_gib_after']} GiB is still below {thr} GiB after the steward run; nothing outside policy was deleted.",
                    "top_consumers": top_consumers(inv)})
    if rep is not None and rep.get("failures"):
        out.append({"kind": "failed_delete", "count": rep["failures"],
                    "items": [r for r in rep.get("results", []) if r.get("outcome") == "failed"][:20]})
    if inv is not None and inv.get("new_unknown"):
        out.append({"kind": "new_unknown", "count": len(inv["new_unknown"]), "items": inv["new_unknown"][:20],
                    "message": "New artifact paths/producers without a lifecycle rule: add a rule or a `known` entry. Never auto-deleted."})
    if out:
        var = pathlib.Path(c["steward"]["var_dir"]); var.mkdir(parents=True, exist_ok=True)
        with open(var / "alerts.jsonl", "a") as f:
            for a in out:
                a["ts"] = AU.now(); a["needs"] = "Ali"
                f.write(json.dumps(a, default=str) + "\n")
                audit.append(AU.build("needs_ali", kind=a["kind"], artifact=a["kind"], event=(rep or {}).get("event", {}).get("type"),
                                      outcome="alert", detail={k: v for k, v in a.items() if k not in ("items", "top_consumers")}))
    return out


def recent(c, n=20):
    f = pathlib.Path(c["steward"]["var_dir"]) / "alerts.jsonl"
    return [json.loads(l) for l in f.read_text().splitlines()[-n:]] if f.exists() else []
