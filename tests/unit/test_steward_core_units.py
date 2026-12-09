"""Unit: Artifact Steward core. The denylist, symlink containment, rollback pins, clean+pushed worktrees, mac_guard and audit wrap
EVERY delete; modules cannot bypass them; a new stack is a new module with zero core changes."""
import os, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pytest
import jfx
from orchestrator.steward import core as K, audit as AU, platform as PF


@pytest.fixture(params=["darwin", "linux"])
def env(tmp_path, request):
    plat = request.param
    c = jfx.make_cfg(tmp_path, plat)
    v = c["lifecycle"]["vars"]
    for d in ("kaneo-pm-work", "brain", "Documents", "Desktop", "Downloads"):
        jfx.put(pathlib.Path(v["home"]) / d / "keep.txt")
    jfx.put(pathlib.Path(v["keychain_dir"]) / "login.keychain-db")
    docker = jfx.FakeDocker()
    audit = AU.FileAudit(tmp_path / "audit.jsonl")
    ctx = K.Context(c, platform=PF.from_config(c), docker=docker, guard=lambda: {"ok": True})
    return type("E", (), {"c": c, "v": v, "ctx": ctx, "docker": docker, "audit": audit, "root": tmp_path, "plat": plat})


def item(path, module="gradle", kind="path", size=1):
    return K.Item(module=module, kind=kind, ref=str(path), size=size, reason="test")


def guard(env, pins=()):
    return K.Guard(env.c["lifecycle"], env.ctx, pins=set(pins))


def test_every_denylisted_path_is_refused(env):
    g = guard(env)
    for p in env.c["lifecycle"]["safety"]["denylist_paths"]:
        ok, why = g.check(item(p))
        assert not ok and ("denylist" in why or "outside" in why), p


def test_children_and_parents_of_denylisted_paths_are_refused(env):
    g = guard(env)
    ok, why = g.check(item(pathlib.Path(env.v["home"]) / "brain/sub"))
    assert not ok and "denylist" in why
    ok, why = g.check(item(env.v["home"]))       # deleting home would delete brain
    assert not ok


def test_paths_outside_the_module_roots_are_refused(env):
    stray = env.root / "elsewhere/build"; stray.mkdir(parents=True)
    ok, why = guard(env).check(item(stray))
    assert not ok and "outside" in why


def test_symlink_escape_into_a_denylisted_dir_is_refused(env):
    wt = pathlib.Path(env.v["work_root"]) / "worktrees/a"; wt.mkdir(parents=True)
    (wt / "build").symlink_to(pathlib.Path(env.v["home"]) / "brain")
    ok, why = guard(env).check(item(wt / "build"))
    assert not ok and ("symlink" in why or "denylist" in why)
    assert (pathlib.Path(env.v["home"]) / "brain/keep.txt").exists()


def test_symlinked_parent_escape_is_refused(env):
    root = pathlib.Path(env.v["work_root"]) / "worktrees"; root.mkdir(parents=True)
    outside = env.root / "outside/build"; outside.mkdir(parents=True)
    (root / "link").symlink_to(env.root / "outside")
    ok, why = guard(env).check(item(root / "link/build"))
    assert not ok and ("symlink" in why or "outside" in why)


def test_the_root_itself_is_never_deleted(env):
    root = pathlib.Path(env.v["work_root"]) / "worktrees"; root.mkdir(parents=True)
    ok, why = guard(env).check(item(root))
    assert not ok and "root" in why


def test_database_data_dirs_match_the_glob_denylist(env):
    p = pathlib.Path(env.v["work_root"]) / "worktrees/a/pgdata"; p.mkdir(parents=True)
    ok, why = guard(env).check(item(p))
    assert not ok and "denylist" in why


def test_docker_volumes_are_always_refused(env):
    ok, why = guard(env).check(item("ci-runners_dind-den", module="dind_volumes", kind="volume"))
    assert not ok and "volume" in why


def test_rollback_pinned_images_and_packages_are_refused(env):
    g = guard(env, pins={"den-1.0.0"})
    it = K.Item(module="docker_images", kind="image", ref="sha256:1", size=1, reason="t", owner={"package": "den-1.0.0"})
    ok, why = g.check(it)
    assert not ok and "rollback" in why


def test_unknown_kind_is_refused(env):
    ok, why = guard(env).check(item("x", kind="nuke"))
    assert not ok and "kind" in why


def test_ops_refuses_and_audits_even_when_a_module_passes_a_denylisted_item(env):
    ops = K.Ops(guard(env), env.audit, env.ctx, K.Event("pr_closed"), dry_run=False)
    r = ops.delete(item(pathlib.Path(env.v["home"]) / "brain"))
    assert r["outcome"] == "refused" and (pathlib.Path(env.v["home"]) / "brain/keep.txt").exists()
    assert AU.records(env.audit.rows())[-1]["action"] == "refuse"


def test_ops_dry_run_never_deletes(env):
    b = pathlib.Path(env.v["work_root"]) / "worktrees/a/build"; jfx.put(b / "x.class")
    r = K.Ops(guard(env), env.audit, env.ctx, K.Event("pr_closed"), dry_run=True).delete(item(b))
    assert r["outcome"] == "dry_run" and (b / "x.class").exists()


def test_ops_real_delete_removes_and_audits(env):
    b = pathlib.Path(env.v["work_root"]) / "worktrees/a/build"; jfx.put(b / "x.class")
    r = K.Ops(guard(env), env.audit, env.ctx, K.Event("pr_closed", repo="COPUR/x"), dry_run=False).delete(item(b, size=1024))
    assert r["outcome"] == "deleted" and not b.exists()
    rec = AU.records(env.audit.rows())[-1]
    assert rec["action"] == "delete" and rec["size"] == 1024 and rec["event"] == "pr_closed"
    assert AU.verify(env.audit.rows())["ok"]


def test_ops_does_not_follow_a_symlink_file(env):
    target = pathlib.Path(env.v["home"]) / "Documents/keep.txt"
    b = pathlib.Path(env.v["work_root"]) / "worktrees/a/build"; b.mkdir(parents=True)
    (b / "ln").symlink_to(target)
    K.Ops(guard(env), env.audit, env.ctx, K.Event("pr_closed"), dry_run=False).delete(item(b))
    assert target.exists() and not b.exists()


def test_ops_refuses_real_deletes_when_mac_guard_defers(env):
    env.ctx.guard = lambda: {"ok": False, "reason": "swap"}
    b = pathlib.Path(env.v["work_root"]) / "worktrees/a/build"; jfx.put(b / "x")
    r = K.Ops(guard(env), env.audit, env.ctx, K.Event("pr_closed"), dry_run=False).delete(item(b))
    assert r["outcome"] == "deferred" and b.exists()


def test_failed_delete_is_audited_as_fail(env, monkeypatch):
    b = pathlib.Path(env.v["work_root"]) / "worktrees/a/build"; jfx.put(b / "x")
    def boom(*a, **k): raise PermissionError("denied")
    monkeypatch.setattr(K, "_rm_path", boom)
    r = K.Ops(guard(env), env.audit, env.ctx, K.Event("pr_closed"), dry_run=False).delete(item(b))
    assert r["outcome"] == "failed" and AU.records(env.audit.rows())[-1]["action"] == "fail"


def test_docker_kinds_go_through_the_api(env):
    env.docker.add_image("sha256:i1", 10, labels={"org.copur.repo": "COPUR/x"})
    env.docker.add_container("c1", "sha256:i1")
    env.docker.build_cache = 5000
    ops = K.Ops(guard(env), env.audit, env.ctx, K.Event("pr_closed"), dry_run=False)
    assert ops.delete(K.Item(module="docker_images", kind="container", ref="c1", size=1, reason="t"))["outcome"] == "deleted"
    assert ops.delete(K.Item(module="docker_images", kind="image", ref="sha256:i1", size=10, reason="t"))["outcome"] == "deleted"
    assert ops.delete(K.Item(module="buildx_cache", kind="build_cache", ref="cap", size=3000, reason="t", meta={"keep_storage": 2000}))["outcome"] == "deleted"
    assert ops.delete(K.Item(module="dind_volumes", kind="dind_prune", ref="copur-runner-den", size=0, reason="t"))["outcome"] == "deleted"
    assert env.docker.pruned == [2000] and env.docker.execs[0][0] == "copur-runner-den"
    assert ("image", "sha256:i1") in env.docker.removed


def test_dummy_module_registers_without_core_changes(env):
    @K.register
    class Dummy(K.ArtifactCollector):
        name = "dummy_stack"
        def discover(self): return [K.Item(self.name, "path", str(pathlib.Path(self.ctx.platform.var("work_root")) / "worktrees/d/out"), 3, "dummy")]
        def classify_owner(self, it): return {"repo": "COPUR/x"}
        def plan(self, event): return self.discover() if event.type in self.obsolete_on() else []
    try:
        lc = env.c["lifecycle"]
        lc["modules"]["dummy_stack"] = {"action": "auto", "obsolete_on": {"pr_closed": "out"}, "roots": [env.v["work_root"] + "/worktrees"]}
        jfx.put(pathlib.Path(env.v["work_root"]) / "worktrees/d/out/f")
        st = K.Steward(env.c, ctx=env.ctx, audit=env.audit)
        assert "dummy_stack" in st.registry.modules
        rep = st.handle(K.Event("pr_closed", repo="COPUR/x"), dry_run=False)
        assert rep["deleted_bytes"] >= 3 and not (pathlib.Path(env.v["work_root"]) / "worktrees/d/out").exists()
    finally:
        K.REGISTRY.pop("dummy_stack", None)


def test_report_only_and_unimplemented_modules_are_not_instantiated(env):
    reg = K.Registry(env.c["lifecycle"], env.ctx)
    assert "local_models" not in reg.modules and "vm_disks" not in reg.modules
    env.c["lifecycle"]["modules"]["future_stack"] = {"action": "auto", "obsolete_on": {"pr_closed": "x"}}
    assert "future_stack" in K.Registry(env.c["lifecycle"], env.ctx).unimplemented


def test_disabled_module_is_skipped(env):
    env.c["lifecycle"]["modules"]["gradle"]["enabled"] = False
    assert "gradle" not in K.Registry(env.c["lifecycle"], env.ctx).modules


def test_event_round_trip_and_validation():
    e = K.Event("pr_merged", repo="COPUR/x", pr=3, sha="a" * 40)
    assert K.Event.from_dict(e.to_dict()) == e
    with pytest.raises(ValueError):
        K.Event("nope")


def test_du_counts_bytes_without_following_symlinks(tmp_path):
    jfx.put(tmp_path / "a/f", b"x" * 100); (tmp_path / "a/l").symlink_to("/")
    assert 100 <= K.du(tmp_path / "a") < 10000 and K.du(tmp_path / "missing") == 0


def test_platform_disk_reports_free_bytes(env):
    d = env.ctx.platform.disk(env.root)
    assert d["free"] > 0 and d["total"] >= d["free"] and env.ctx.platform.name == env.plat


def test_platform_host_guard_parses_json_falls_back_and_skips_when_absent(tmp_path):
    from orchestrator.steward import platform as PF
    import types
    lc = {"vars": {"work_root": str(tmp_path)}, "platform": "darwin"}
    script = tmp_path / "guard.sh"; script.write_text("#!/bin/sh\n"); script.chmod(0o755)
    ok = PF.ConfigPathTable(lc, guard_cmd=str(script), run=lambda cmd: types.SimpleNamespace(stdout='noise\n{"ok": false, "reason": "swap"}\n', returncode=1))
    assert ok.guard() == {"ok": False, "reason": "swap"}
    bad = PF.ConfigPathTable(lc, guard_cmd=str(script), run=lambda cmd: types.SimpleNamespace(stdout="", returncode=0))
    assert bad.guard() == {"ok": True, "reason": "unparsed guard output"}
    assert PF.ConfigPathTable(lc, guard_cmd=None).guard()["ok"] is True
    assert PF.ConfigPathTable(lc, guard_cmd=str(tmp_path / "missing")).guard()["reason"] == "no host guard on this platform"
    assert PF.from_config({"lifecycle": {**lc, "platform": "linux"}, "paths": {"mac_guard": str(script)}}).guard_cmd is None
    assert PF.from_config({"lifecycle": lc, "paths": {"mac_guard": str(script)}}).guard_cmd == str(script)
    assert PF.ConfigPathTable(lc).disk(tmp_path / "not/yet/there")["free"] > 0
