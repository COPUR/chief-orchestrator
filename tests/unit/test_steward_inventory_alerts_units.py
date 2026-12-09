"""Unit: unknown-artifact inventory (flag, never delete), alerts only for new unknowns / below threshold / failed deletes, metrics."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pytest
import jfx
from orchestrator.steward import core as K, audit as AU, inventory as I, alerts as AL, metrics as MX, platform as PF


@pytest.fixture(params=["darwin", "linux"])
def w(tmp_path, request):
    c = jfx.make_cfg(tmp_path, request.param, mutate=lambda d: d["inventory"].update(min_mib=1))
    d = jfx.FakeDocker(); jfx.populate(tmp_path, c, d)
    ctx = K.Context(c, platform=PF.from_config(c), docker=d, guard=lambda: {"ok": True})
    return type("W", (), {"c": c, "ctx": ctx, "d": d, "audit": AU.FileAudit(tmp_path / "a.jsonl"), "v": c["lifecycle"]["vars"]})


def test_unknown_paths_and_unlabelled_images_are_flagged(w):
    inv = I.scan(w.c, w.ctx)
    paths = {u["path"] for u in inv["unknown"]}
    assert str(pathlib.Path(w.v["user_cache"]) / "mystery-tool") in paths
    assert "<none>:<none>" in paths
    assert not any("huggingface" in p or "/uv" in p for p in paths)      # report-only and ruled paths are covered
    assert inv["report_only"]["local_models"]


def test_known_parent_does_not_hide_an_unknown_child(w):
    lc = w.c["lifecycle"]; lc["inventory"]["known"] = {w.v["user_cache"]: "xdg root"}
    assert str(pathlib.Path(w.v["user_cache"]) / "mystery-tool") in {u["path"] for u in I.scan(w.c, w.ctx)["unknown"]}


def test_inventory_run_records_new_unknowns_once_and_never_deletes(w):
    a = I.run(w.c, w.ctx, w.audit)
    assert a["new_unknown"] and (pathlib.Path(w.v["user_cache"]) / "mystery-tool/blob").exists()
    b = I.run(w.c, w.ctx, w.audit)
    assert b["new_unknown"] == []
    flags = [r for r in AU.records(w.audit.rows()) if r["action"] == "flag_unknown"]
    assert len(flags) == len(a["new_unknown"]) and all(r["detail"]["never_deleted"] for r in flags)


def test_docker_down_does_not_stop_the_filesystem_inventory(w):
    class Down:
        def images(self): raise ConnectionRefusedError()
    w.ctx._docker = Down()
    inv = I.scan(w.c, w.ctx)
    assert any(u["type"] == "docker" and u["error"] == "ConnectionRefusedError" for u in inv["unknown"])


def test_alerts_only_for_the_three_reasons(w):
    inv = {"rows": [{"path": "/a", "bytes": 5, "rule": None}], "report_only": {"local_models": {"/m": 9}}, "new_unknown": [{"type": "path", "path": "/x", "bytes": 1}]}
    rep = {"free_gib_after": 12.0, "failures": 1, "results": [{"outcome": "failed", "item": {}}], "event": {"type": "safety_sweep"}}
    kinds = [a["kind"] for a in AL.evaluate(w.c, w.audit, rep=rep, inv=inv)]
    assert kinds == ["below_threshold", "failed_delete", "new_unknown"]
    first = AL.recent(w.c)[0]
    assert first["needs"] == "Ali" and first["top_consumers"][0]["path"] == "/m"
    assert AL.evaluate(w.c, w.audit, rep={"free_gib_after": 80.0, "failures": 0}, inv={"new_unknown": []}) == []
    assert [r["action"] for r in AU.records(w.audit.rows())].count("needs_ali") == 3


def test_recent_alerts_empty_without_file(tmp_path):
    assert AL.recent({"steward": {"var_dir": str(tmp_path)}}) == []


def test_metrics_exposition(w):
    w.audit.append(AU.build("delete", size=1000, module="gradle")); w.audit.append(AU.build("fail", module="gradle"))
    w.audit.append(AU.build("refuse", module="gradle"))
    I.run(w.c, w.ctx, w.audit)
    txt = MX.render(w.c, w.audit.rows(), free_bytes=42)
    assert "steward_bytes_reclaimed_total 1000" in txt and "steward_failures_total 1" in txt and "steward_audit_chain_ok 1" in txt
    assert "steward_host_free_bytes 42" in txt and "# TYPE steward_deletes_total counter" in txt
    assert "steward_unknown_artifacts 0" not in txt
