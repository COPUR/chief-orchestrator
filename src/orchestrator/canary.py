"""Canary via Temporal Worker Versioning (dry-run probes).

Deployment 'chief-den-canary' on task queue 'chief-den-canary'. v1 current, v2 ramping.
Probe workflows are PINNED to the version that starts them; a whoami activity reports the build
and the version's KPI (v2 can be told to regress with CHIEF_CANARY_FAIL=1). evaluate() is the
auto-rollback rule: canary KPI-met ratio below baseline -> rollback (delete ramp)."""
from __future__ import annotations
import asyncio, os, subprocess
from datetime import timedelta
from temporalio import activity, workflow
from temporalio.common import VersioningBehavior

DEPLOYMENT, QUEUE = "chief-den-canary", "chief-den-canary"
CLI = ["docker", "run", "--rm", "--network", "agent-squads_default", "temporalio/admin-tools:1.32.2", "temporal",
       "--address", "chief-orch-temporal:7233", "--namespace", "agentops"]


@activity.defn
def whoami() -> dict:
    b = os.environ.get("CHIEF_BUILD_ID", "unversioned")
    return {"build": b, "kpi_met": os.environ.get("CHIEF_CANARY_FAIL") != "1"}


@workflow.defn(versioning_behavior=VersioningBehavior.PINNED)
class CanaryProbeWorkflow:
    @workflow.run
    async def run(self) -> dict:
        return await workflow.execute_activity(whoami, start_to_close_timeout=timedelta(seconds=30))


def _cli(*args):
    r = subprocess.run([*CLI, "worker", "deployment", *args, "--deployment-name", DEPLOYMENT, "--yes"],
                       text=True, capture_output=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-400:])
    return r.stdout


def set_current(build):
    return _cli("set-current-version", "--build-id", build)


def set_ramp(build, pct):
    return _cli("set-ramping-version", "--build-id", build, "--delete") if pct is None else \
        _cli("set-ramping-version", "--build-id", build, "--percentage", str(pct))


async def run_probes(client, n, tag):
    hs = [await client.start_workflow(CanaryProbeWorkflow.run, id=f"canary-{tag}-{i}", task_queue=QUEUE) for i in range(n)]
    res = await asyncio.gather(*[h.result() for h in hs])
    by, met = {}, {}
    for r in res:
        by[r["build"]] = by.get(r["build"], 0) + 1
        met.setdefault(r["build"], []).append(r["kpi_met"])
    return {"by_build": by, "kpi_met": {b: sum(v) / len(v) for b, v in met.items()}}


def evaluate(stats, baseline="v1", canary="v2", tolerance=0.0, security_blocked=False):
    k = stats["kpi_met"]
    if canary not in k:
        return {"action": "hold", "why": "no canary traffic yet"}
    if security_blocked:
        return {"action": "rollback", "why": f"security gate blocked {canary} (new HIGH/CRITICAL advisory or secret)"}
    if k[canary] + tolerance < k.get(baseline, 1.0):
        return {"action": "rollback", "why": f"KPI {canary}={k[canary]:.2f} < {baseline}={k.get(baseline, 1.0):.2f}"}
    return {"action": "promote", "why": "KPI not regressed"}
