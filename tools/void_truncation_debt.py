#!/usr/bin/env python3
"""One-off audited purge of gate debt caused by the Gate A reviewer-input truncation bug (fixed in PR #188).

Reads a JSON plan: {"void": [{"debt_id": ..., "evidence": ...}], "reviewed_kept_open": [...]}.
Marks each listed OPEN record as voided through the orchestrator's own debt store (never deletes).
Dry-run by default; pass --apply to write. Writes an audit JSON with before/after status per id.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from orchestrator import debt_escalation as de  # noqa: E402

REASON = "truncation_bug_gate_a_reviewer_input_cut_at_1500_chars"
REF = "PR#188"
FAMILIES = ("PLT", "DEN", "OPF", "LEND", "MSF", "CON", "CBDC")


def snapshot(store):
    out = {}
    for fam in FAMILIES:
        rows = store.open_debt_for(family=fam)
        out[fam] = {"open": len(rows), "gate_a": sum(1 for r in rows if r["gate"] == "gate_a"),
                    "gate_b": sum(1 for r in rows if r["gate"] == "gate_b")}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", required=True)
    ap.add_argument("--audit", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    plan = json.loads(pathlib.Path(args.plan).read_text(encoding="utf-8"))
    store = de.open_debt_store()
    before = snapshot(store)
    open_ids = {r["debt_id"]: r for fam in FAMILIES for r in store.open_debt_for(family=fam)}
    results = []
    for item in plan.get("void", []):
        did = item["debt_id"]
        row = open_ids.get(did)
        entry = {"debt_id": did, "evidence": item.get("evidence", ""), "was_open": row is not None}
        if row is not None and args.apply:
            entry["result"] = store.mark_voided(did, reason=REASON, ref=REF)
        results.append(entry)
    after = snapshot(store)
    audit = {
        "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "mode": "apply" if args.apply else "dry-run",
        "reason": REASON,
        "ref": REF,
        "before": before,
        "after": after,
        "voided": results,
        "reviewed_kept_open": plan.get("reviewed_kept_open", []),
    }
    pathlib.Path(args.audit).write_text(json.dumps(audit, indent=1, default=str), encoding="utf-8")
    print(json.dumps({"mode": audit["mode"], "before": before, "after": after,
                      "void_requested": len(results)}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
