"""Functional: the steward operator CLI on a fake machine (darwin + linux layouts)."""
import json, pathlib, runpy, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "unit"))
import pytest
import jfx
from orchestrator.steward import audit as AU, cli as CLI, core as K

REPO = "COPUR/daily-ev-news-agent"


@pytest.fixture(params=["darwin", "linux"])
def env(request, tmp_path):
    c = jfx.make_cfg(tmp_path, request.param, mutate=lambda d: d["inventory"].update(min_mib=1))
    c["release"].update(pg_container="pg", pg_db="db", pg_user="u")
    d = jfx.FakeDocker(); fx = jfx.populate(tmp_path, c, d)
    guard = {"ok": True}
    st = K.Steward(c, ctx=K.Context(c, docker=d, guard=lambda: guard), audit=AU.FileAudit(tmp_path / "a.jsonl"), pins=set())
    return type("E", (), {"c": c, "d": d, "fx": fx, "st": st, "guard": guard})


def test_dryrun_reports_by_category_and_deletes_nothing(env, capsys):
    out = CLI.main(["dryrun"], c=env.c, steward=env.st)
    assert out["planned_bytes"] > 0 and out["by_category"] and env.d.removed == []
    sizes = [v["bytes"] for v in out["by_category"].values()]
    assert sizes == sorted(sizes, reverse=True) and json.loads(capsys.readouterr().out)["event"] == "safety_sweep"
    ev = CLI.main(["dryrun", "--event", "pr_closed", "--repo", REPO, "--branch", "feature/x", "--pr", "31"], c=env.c, steward=env.st)
    assert ev["event"] == "pr_closed" and "docker_images" in ev["by_category"] and (env.fx["wts"] / "den-x/node_modules").exists()


def test_run_needs_yes_and_the_host_guard(env):
    with pytest.raises(SystemExit):
        CLI.main(["run"], c=env.c, steward=env.st)
    env.guard.update(ok=False, reason="free disk below floor")
    assert CLI.main(["run", "--yes"], c=env.c, steward=env.st) == {"ran": False, "reason": "host guard: free disk below floor"}
    env.guard.update(ok=True)
    out = CLI.main(["run", "--yes"], c=env.c, steward=env.st)
    assert out["ran"] and out["deleted_bytes"] > 0 and out["failures"] == 0 and out["free_gib_after"] is not None
    assert pathlib.Path(env.c["lifecycle"]["vars"]["user_cache"], "mystery-tool/blob").exists()   # unknown never deleted


def test_needs_approval_items_show_as_their_own_category():
    rep = {"results": [], "awaiting_approval": [{"module": "dind_volumes", "size": 5, "ref": "v"}]}
    assert CLI.by_category(rep) == {"dind_volumes (needs approval)": {"items": 1, "bytes": 5, "examples": []}}


def test_inventory_status_verify(env):
    inv = CLI.main(["inventory"], c=env.c, steward=env.st)
    assert any(u["path"].endswith("mystery-tool") for u in inv["unknown"]) and "local_models" in inv["report_only"]
    assert CLI.main(["verify-audit"], c=env.c, steward=env.st)["ok"]
    assert CLI.main(["status"], c=env.c, steward=env.st)["version"] == "0.1.0"


def test_bad_event_is_rejected(env):
    with pytest.raises(SystemExit):
        CLI.main(["dryrun", "--event", "rm_rf"], c=env.c, steward=env.st)


def test_init_audit_file_and_pg(env, monkeypatch):
    assert CLI.main(["init-audit"], c=env.c) == {"audit": "FileAudit", "ok": True}
    seen = []
    monkeypatch.setattr(AU.PgAudit, "ensure_schema", lambda self: seen.append(self.schema))
    env.c["steward"]["audit_store"] = "pg"
    assert CLI.main(["init-audit"], c=env.c) == {"audit": "PgAudit", "ok": True} and seen == ["artifact_steward"]


def test_schedule_registers_through_the_client(env, monkeypatch):
    from orchestrator.steward import workflows as SW
    got = []

    async def fake_ensure(cl, c, queue=None, paused=False):
        got.append((cl, c["steward"]["nightly_schedule_id"], paused))
        return {"schedule": c["steward"]["nightly_schedule_id"], "created": True}

    async def factory():
        return "client"
    monkeypatch.setattr(SW, "ensure_schedule", fake_ensure)
    assert CLI.main(["schedule"], c=env.c, client_factory=factory)["schedule"] == "artifact-steward-nightly" and got == [("client", "artifact-steward-nightly", False)]
    CLI.main(["schedule", "--paused"], c=env.c, client_factory=factory)
    assert got[-1][2] is True


def test_module_entry_point_help(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["artifact-steward", "--help"])
    with pytest.raises(SystemExit) as e:
        runpy.run_module("orchestrator.steward.cli", run_name="__main__")
    assert e.value.code == 0 and "dryrun" in capsys.readouterr().out
