"""Prometheus text exposition for the steward (served at /metrics by the Chief Arena web service)."""
from __future__ import annotations
import json, pathlib
from . import audit as AU


def render(c, rows, free_bytes=None):
    recs = AU.records(rows)
    dels = [r for r in recs if r["action"] == "delete" and r["outcome"] == "ok"]
    inv_f = pathlib.Path(c["steward"]["var_dir"]) / "inventory.json"
    inv = json.loads(inv_f.read_text()) if inv_f.exists() else {}
    m = [("steward_bytes_reclaimed_total", "counter", "Bytes reclaimed by steward deletes", sum(r["size"] for r in dels)),
         ("steward_deletes_total", "counter", "Successful steward deletes", len(dels)),
         ("steward_failures_total", "counter", "Failed steward deletes", sum(1 for r in recs if r["action"] == "fail")),
         ("steward_refusals_total", "counter", "Deletes refused by the safety wrapper", sum(1 for r in recs if r["action"] == "refuse")),
         ("steward_unknown_artifacts", "gauge", "Unknown artifacts in the last inventory", len(inv.get("unknown", []))),
         ("steward_weekly_reclaimed_bytes", "gauge", "Bytes reclaimed in the last 7 days (audit store)", AU.weekly_reclaimed(rows)),
         ("steward_audit_chain_ok", "gauge", "1 if the audit hash chain verifies", 1 if AU.verify(rows)["ok"] else 0)]
    if free_bytes is not None:
        m.append(("steward_host_free_bytes", "gauge", "Free bytes on the host data volume", free_bytes))
    out = []
    for name, typ, help_, val in m:
        out += [f"# HELP {name} {help_}", f"# TYPE {name} {typ}", f"{name} {val}"]
    return "\n".join(out) + "\n"
