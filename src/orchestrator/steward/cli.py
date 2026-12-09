"""Artifact Steward operator CLI (all config through config.py). Deletion only via the guarded core.
  dryrun [--event TYPE --repo R --branch B --pr N --sha S]   plan by category with sizes, deletes nothing
  run --yes                                                    one real pass on auto rules only, after the host guard
  inventory | status | verify-audit | init-audit | schedule"""
from __future__ import annotations
import argparse, asyncio, json, sys
from .. import config as C
from . import audit as AU, core as K, inventory as INV

GIB = 1024 ** 3


def by_category(rep):
    cats = {}
    for r in rep["results"]:
        it = r["item"]
        c = cats.setdefault(it["module"], {"items": 0, "bytes": 0, "examples": []})
        c["items"] += 1; c["bytes"] += int(it["size"])
        if len(c["examples"]) < 3:
            c["examples"].append(it["ref"])
    for it in rep["awaiting_approval"]:
        c = cats.setdefault(f"{it['module']} (needs approval)", {"items": 0, "bytes": 0, "examples": []})
        c["items"] += 1; c["bytes"] += int(it["size"])
    return dict(sorted(cats.items(), key=lambda kv: -kv[1]["bytes"]))


def event_from(a):
    if not a.event:
        return K.Event("safety_sweep", data={"trigger": "cli"})
    return K.Event(a.event, repo=a.repo, branch=a.branch, pr=a.pr, sha=a.sha)


def dryrun(st, ev):
    rep = st.handle(ev, dry_run=True)
    cats = by_category(rep)
    return {"event": ev.type, "free_gib": rep["free_gib_before"], "planned_bytes": rep["planned_bytes"],
            "planned_gib": round(rep["planned_bytes"] / GIB, 2), "refused": len(rep["refused"]),
            "awaiting_approval": len(rep["awaiting_approval"]), "by_category": cats}


def real(st, ev):
    g = st.ctx.guard()
    if not g.get("ok"):
        return {"ran": False, "reason": f"host guard: {g.get('reason')}"}
    rep = st.handle(ev, dry_run=False)
    return {"ran": True, "event": ev.type, "free_gib_before": rep["free_gib_before"], "free_gib_after": rep.get("free_gib_after"),
            "deleted_bytes": rep["deleted_bytes"], "deleted_gib": round(rep["deleted_bytes"] / GIB, 2), "failures": rep["failures"],
            "refused": len(rep["refused"]), "awaiting_approval": len(rep["awaiting_approval"]), "by_category": by_category(rep)}


def main(argv=None, c=None, steward=None, client_factory=None):
    p = argparse.ArgumentParser(prog="artifact-steward")
    p.add_argument("cmd", choices=["dryrun", "run", "inventory", "status", "verify-audit", "init-audit", "schedule"])
    for f in ("--event", "--repo", "--branch", "--sha"):
        p.add_argument(f)
    p.add_argument("--pr", type=int)
    p.add_argument("--yes", action="store_true")
    p.add_argument("--paused", action="store_true", help="schedule: register without firing (until the runtime workers have the steward)")
    a = p.parse_args(argv)
    c = c or C.cfg()
    if a.event and a.event not in K.EVENTS:
        p.error(f"unknown event {a.event}")
    if a.cmd == "schedule":
        from .. import client as CL
        from . import workflows as SW

        async def go():
            cl = await (client_factory or CL.connect)()
            return await SW.ensure_schedule(cl, c, paused=a.paused)
        out = asyncio.run(go())
    elif a.cmd == "init-audit":
        s = AU.store(c)
        if hasattr(s, "ensure_schema"):
            s.ensure_schema()
        out = {"audit": type(s).__name__, "ok": True}
    else:
        st = steward or K.Steward(c)
        if a.cmd == "dryrun":
            out = dryrun(st, event_from(a))
        elif a.cmd == "run":
            if not a.yes:
                p.error("run deletes within policy: pass --yes")
            out = real(st, event_from(a))
        elif a.cmd == "inventory":
            inv = INV.run(c, st.ctx, st.audit)
            out = {"unknown": inv["unknown"], "new_unknown": inv["new_unknown"], "report_only": inv["report_only"]}
        elif a.cmd == "verify-audit":
            out = AU.verify(st.audit.rows())
        else:
            from . import views as SV
            out = SV.disk(c, st.ctx, st.audit)
    print(json.dumps(out, indent=2, default=str))
    return out


if __name__ == "__main__":
    main()
