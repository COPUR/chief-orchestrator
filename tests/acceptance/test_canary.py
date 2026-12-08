"""Phase 0 optional acceptance A6 (LOCKED before implementation): canary via Temporal Worker Versioning.
v1 = current, v2 = ramping 25%; v2 regresses the KPI -> controller auto-rolls back (ramp deleted);
afterwards every new run lands on v1. Dry run: probe workflows only, no repo side effects."""
import asyncio, subprocess, pathlib, uuid
from orchestrator.client import connect
from orchestrator import canary

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_a6_canary_auto_rollback():
    subprocess.run([str(ROOT / "bin/canary.sh"), "up"], check=True)
    try:
        canary.set_current("v1"); canary.set_ramp("v2", 25.0)

        async def go():
            c = await connect()
            before = await canary.run_probes(c, 24, f"pre-{uuid.uuid4().hex[:4]}")
            decision = canary.evaluate(before)
            if decision["action"] == "rollback":
                canary.set_ramp("v2", None)
            after = await canary.run_probes(c, 12, f"post-{uuid.uuid4().hex[:4]}")
            return before, decision, after
        before, decision, after = asyncio.run(go())
        assert before["by_build"].get("v2", 0) >= 1, before
        assert before["kpi_met"]["v2"] < before["kpi_met"]["v1"]
        assert decision["action"] == "rollback"
        assert set(after["by_build"]) == {"v1"}, after
    finally:
        subprocess.run([str(ROOT / "bin/canary.sh"), "down"], check=False)
