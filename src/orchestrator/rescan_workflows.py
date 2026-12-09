"""CveRescanWorkflow: started nightly by the `cve-rescan` Schedule (task queue security-cve)."""
from __future__ import annotations
from datetime import timedelta
from temporalio import workflow
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from . import activities as A, cverescan as C
    from .workflows import act, CHIEF, PROGRAM, CVE


@workflow.defn
class CveRescanWorkflow:
    @workflow.run
    async def run(self, a: dict) -> dict:
        var = a.get("var")
        workflow.upsert_search_attributes([PROGRAM.value_set("cve-rescan"), CHIEF.value_set("SECURITY")])
        g = await act(A.mac_guard, minutes=2)
        if not g.get("ok", False):
            rep = {"state": "deferred", "guard": g}
            await act(C.record_rescan, rep, var, minutes=1)
            return rep
        t = a.get("targets") or await act(C.rescan_targets, minutes=1)
        block = t.get("block", ["CRITICAL", "HIGH"])
        day = workflow.now().strftime("%Y%m%d")
        out, total_new = [], 0

        async def route(chief, name, findings, baseline, extra):
            nonlocal total_new
            d = await act(C.rescan_diff, name, findings, baseline, var, block, minutes=2)
            row = {**extra, "chief": chief, "new_blocking": len(d["new"]), "new_keys": [f["key"] for f in d["new"]],
                   "counts": d["counts"], "baselined": d["baselined"], "first_run": d["first_run"]}
            if d["new"]:
                total_new += len(d["new"])
                fx = await act(C.write_fix_spec, chief, name, d["new"], var, day, minutes=1)
                row["spec_dir"] = fx["spec"]["dir"]
                row["dispatch"] = await act(A.dispatch, chief, fx["card"], fx["spec"], True, minutes=5, heartbeat=60)
                row["escalation"] = await act(A.escalate, chief, fx["card"]["key"],
                                              f"cve-rescan: {len(d['new'])} new HIGH/CRITICAL in {name}", minutes=1)
            return row

        for r in t.get("repos", []):
            try:
                s = await act(C.rescan_repo, r, var, minutes=45)
            except ActivityError as e:
                out.append({"repo": r["repo"], "chief": r["chief"], "error": str(e.cause or e)[:300], "new_blocking": 0})
                continue
            out.append(await route(r["chief"], s["name"], s["findings"], s["baseline"], {"repo": r["repo"], "sbom": s["sbom"]}))
        images = []
        im = t.get("images") or {}
        if im.get("running") or im.get("list"):
            for x in await act(C.rescan_images, im, var, minutes=90, heartbeat=600):
                chief = C.image_owner(x["image"], im.get("owners") or {}, im.get("default_chief", "PLT"))
                if x.get("error"):
                    images.append({"image": x["image"], "chief": chief, "error": x["error"], "new_blocking": 0})
                    continue
                images.append(await route(chief, "image-" + x["name"], x["findings"], [], {"image": x["image"], "sbom": x["sbom"]}))
        workflow.upsert_search_attributes([CVE.value_set(total_new)])
        rep = {"state": "done", "guard": g, "targets": out, "images": images, "new_blocking_total": total_new}
        await act(C.record_rescan, rep, var, minutes=1)
        return rep
