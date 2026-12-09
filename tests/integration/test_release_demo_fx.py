"""Integration (added 9 Dec 2026): release.demo on the tiny fx repo through real Temporal BuildPackage workflows
with an in-process worker and a file event store: 2 packages + rollback package, all verified."""
import asyncio, concurrent.futures, pathlib, sys, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import yaml
from temporalio.worker import Worker
from orchestrator import config as C, events as E, release as R, release_wf as RW
from orchestrator.client import connect
import importlib.util
_spec = importlib.util.spec_from_file_location("fx_conftest", pathlib.Path(__file__).resolve().parents[1] / "functional/conftest.py")
_m = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(_m)
fxrepo = _m.fxrepo  # reuse the functional fixture


def test_demo_on_fx_repo(fxrepo, monkeypatch):
    doc = yaml.safe_load(fxrepo.cfg_path.read_text()); doc["release"]["backfill"] = {"fx": str(fxrepo.backfill)}
    p = fxrepo.root / "demo.yaml"; p.write_text(yaml.safe_dump(doc))
    monkeypatch.setenv("CHIEF_CONFIG", str(p)); C.cfg(reload=True)
    monkeypatch.setattr(RW, "_guard", lambda: {"ok": True, "swap_used_mb": 1})
    q = f"chief-fx-it-{uuid.uuid4().hex[:6]}"
    try:
        async def go():
            c = await connect()
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                async with Worker(c, task_queue=q, workflows=RW.WORKFLOWS, activities=RW.ACTIVITIES, activity_executor=ex):
                    return await R.demo(c, "fx", task_queue=q)
        out = asyncio.run(go())
        assert [x["package_id"] for x in out["packages"]] == ["fx-1.0.0", "fx-2.0.0", "fx-2.1.0"]
        assert all(r["verdict"] == "verified" for r in out["runs"].values())
        assert out["runs"]["fx-2.1.0"]["records"][0]["byte_equal"] is True and out["chain"]["ok"]
        assert out["rollback"]["rolled_back"][0]["id"] == "F1" and "events_view" not in out["rollback"]
    finally:
        monkeypatch.delenv("CHIEF_CONFIG"); C.cfg(reload=True)
