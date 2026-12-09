"""Acceptance (LOCKED before implementation, 9 Dec 2026): DEN release demo end-to-end through Temporal BuildPackage,
real DEN history (fc646d6 = MVP-1 PR #21, edc2206 = MVP-2 PR #25), real Postgres event store (throwaway schema),
cross-package regression on shared features, differential verification on the golden dataset, and a DEN-S2 rollback
that is byte-for-byte equal to the MVP-1 package."""
import asyncio, concurrent.futures, os, pathlib, sys, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from temporalio.worker import Worker
from orchestrator import config as C, events as E, release as R, release_wf as RW
from orchestrator.client import connect


def test_den_release_demo_two_packages_regression_verification_and_rollback(monkeypatch):
    schema = f"chief_release_acc{uuid.uuid4().hex[:6]}"
    monkeypatch.setenv("CHIEF_RELEASE_SCHEMA", schema)
    monkeypatch.setenv("CHIEF_RELEASE_VAR_DIR", str(pathlib.Path(__file__).resolve().parents[2] / f"var/acc-{schema}"))
    C.cfg(reload=True)
    q = f"chief-den-acc-{uuid.uuid4().hex[:6]}"
    store = E.store(C.cfg()); store.ensure_schema()
    try:
        async def go():
            c = await connect()
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                async with Worker(c, task_queue=q, workflows=RW.WORKFLOWS, activities=RW.ACTIVITIES, activity_executor=ex):
                    return await R.demo(c, "den", task_queue=q)
        out = asyncio.run(go())
        p = out["packages"]
        assert [x["package_id"] for x in p] == ["den-1.0.0", "den-2.0.0", "den-2.1.0"]
        assert {f["id"] for f in p[0]["features"]} == {"DEN-J1", "DEN-S1", "DEN-S2"}
        assert {f["id"]: f["version"] for f in p[1]["features"]}["DEN-S2"] == 2 and "DEN-J7-APPROVE" in {f["id"] for f in p[1]["features"]}
        r2 = out["runs"]["den-2.0.0"]
        assert r2["regression"]["ok"] and len(r2["regression"]["inherited"]) == 8 and r2["regression"]["lost"] == []
        assert r2["verdict"] == "verified" and r2["records"][0]["result"]["expected_matched"] == 4
        r3 = out["runs"]["den-2.1.0"]
        assert out["rollback"]["rolled_back"][0] == {"id": "DEN-S2", "from_version": 2, "to_version": 1,
                                                     "commit": "fc646d6da2613a583e492aa7ab21d48e27a728ef"}
        assert r3["regression"]["ok"] and r3["verdict"] == "verified" and r3["against"] == "den-1.0.0"
        assert r3["records"][0]["byte_equal"] is True                    # rollback == old version, byte for byte
        types = [r["event"]["type"] for r in store.read("den")]
        assert types.count("PackageBuilt") == 3 and types.count("PackageVerified") == 3 and "FeatureRolledBack" in types
        assert E.verify_chain(store.read("den"))["ok"]
    finally:
        store.drop_test_schema()
        C.cfg(reload=True)
