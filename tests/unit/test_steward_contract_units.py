"""Contract: every registered stack module passes the same tests, on the darwin AND linux path tables, against a fake tree."""
import inspect, pathlib, re, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pytest
import jfx
from orchestrator.steward import core as K, audit as AU, platform as PF
from orchestrator.steward import modules as M

FORBIDDEN = re.compile(r"rmtree|os\.remove|\.unlink\(|remove_image|remove_container|prune_build_cache|exec_run|subprocess|os\.system|worktree_remove")


@pytest.fixture(params=["darwin", "linux"], scope="module")
def world(tmp_path_factory, request):
    root = tmp_path_factory.mktemp(request.param)
    c = jfx.make_cfg(root, request.param)
    d = jfx.FakeDocker(); fx = jfx.populate(root, c, d)
    fx["agents"] = jfx.populate_agents(root, c)
    ctx = K.Context(c, platform=PF.from_config(c), docker=d, guard=lambda: {"ok": True})
    reg = K.Registry(c["lifecycle"], ctx)
    return type("W", (), {"c": c, "ctx": ctx, "reg": reg, "fx": fx, "root": root, "docker": d})


def names():
    import importlib
    importlib.import_module("orchestrator.steward.modules")
    return sorted(n for n in K.REGISTRY if not n.startswith("dummy"))


def test_every_lifecycle_module_has_an_implementation(world):
    assert world.reg.unimplemented == []
    assert set(names()) == set(world.reg.modules)


@pytest.mark.parametrize("name", names())
def test_discover_returns_well_formed_items(world, name):
    for it in world.reg.modules[name].discover():
        assert it.module == name and it.kind in K.KINDS and it.size >= 0 and it.reason and isinstance(it.owner, dict)


@pytest.mark.parametrize("name", names())
def test_discovered_paths_stay_inside_the_module_roots_and_never_hit_the_denylist(world, name):
    g = K.Guard(world.c["lifecycle"], world.ctx)
    deny = [pathlib.Path(p) for p in world.c["lifecycle"]["safety"]["denylist_paths"]]
    for it in world.reg.modules[name].discover():
        if it.kind != "path":
            continue
        p = pathlib.Path(it.ref)
        assert any(p == r or r in p.parents for r in g.roots(name)), it.ref
        assert not any(p == d or d in p.parents for d in deny), it.ref


@pytest.mark.parametrize("name", names())
def test_obsolete_on_matches_the_config(world, name):
    assert world.reg.modules[name].obsolete_on() == list(world.c["lifecycle"]["modules"][name]["obsolete_on"])


@pytest.mark.parametrize("name", names())
def test_unrelated_events_plan_nothing(world, name):
    m = world.reg.modules[name]
    for ev in K.EVENTS:
        if ev not in m.obsolete_on() and ev != "safety_sweep":
            assert m.plan(K.Event(ev, repo="COPUR/daily-ev-news-agent", branch="feature/x", pr=31, sha="f" * 40)) == []


@pytest.mark.parametrize("name", names())
def test_every_declared_event_plans_without_error_even_with_empty_fields(world, name):
    m = world.reg.modules[name]
    for ev in m.obsolete_on():
        assert isinstance(m.plan(K.Event(ev)), list)


@pytest.mark.parametrize("name", names())
def test_classify_owner_returns_a_dict(world, name):
    m = world.reg.modules[name]
    for it in m.discover()[:5]:
        assert isinstance(m.classify_owner(it), dict)


@pytest.mark.parametrize("name", names())
def test_module_source_has_no_deletion_primitives(name):
    src = inspect.getsource(sys.modules[K.REGISTRY[name].__module__])
    assert not FORBIDDEN.search(src), f"{name} must delete only through core Ops"
    src_helper = inspect.getsource(sys.modules["orchestrator.steward.modules._paths"])
    assert not FORBIDDEN.search(src_helper)


@pytest.mark.parametrize("name", names())
def test_module_delete_goes_through_ops_and_dry_run_deletes_nothing(world, name, tmp_path):
    m = world.reg.modules[name]
    audit = AU.FileAudit(tmp_path / "a.jsonl")
    ops = K.Ops(K.Guard(world.c["lifecycle"], world.ctx), audit, world.ctx, K.Event("inventory_tick"), dry_run=True)
    items = m.discover()
    res = m.delete(items, ops)
    assert all(r["outcome"] in ("dry_run", "refused", "gone") for r in res)
    assert all(pathlib.Path(i.ref).exists() for i in items if i.kind == "path")


def test_worktrees_that_are_dirty_or_unpushed_are_never_approved(world):
    m = world.reg.modules["git_worktree"]
    g = K.Guard(world.c["lifecycle"], world.ctx)
    for branch in ("feature/dirty", "feature/local"):
        planned = m.plan(K.Event("pr_merged", repo="COPUR/daily-ev-news-agent", branch=branch, pr=9, sha="0" * 40))
        assert len(planned) == 1
        ok, why = g.check(planned[0], K.Event("pr_merged", repo="COPUR/daily-ev-news-agent", branch=branch, sha="0" * 40))
        assert not ok and ("uncommitted" in why or "unpushed" in why)
