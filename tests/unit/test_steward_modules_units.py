"""Unit: each stack module plans exactly the artifact set its lifecycle event makes obsolete (fake tree, fake Docker API)."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pytest
import jfx
from orchestrator.steward import core as K, platform as PF, pins as PN

REPO = "COPUR/daily-ev-news-agent"


@pytest.fixture(scope="module", params=["darwin", "linux"])
def w(tmp_path_factory, request):
    root = tmp_path_factory.mktemp("m" + request.param)
    c = jfx.make_cfg(root, request.param)
    d = jfx.FakeDocker(); fx = jfx.populate(root, c, d)
    ctx = K.Context(c, platform=PF.from_config(c), docker=d, guard=lambda: {"ok": True})
    reg = K.Registry(c["lifecycle"], ctx)
    return type("W", (), {"c": c, "m": reg.modules, "fx": fx, "d": d, "v": c["lifecycle"]["vars"]})


def names(items):
    return sorted(pathlib.Path(i.ref).name for i in items)


def rel(items, base):
    return sorted(str(pathlib.Path(i.ref).relative_to(base)) for i in items)


def test_gradle_pr_closed_takes_outputs_but_never_a_source_dir_named_build(w):
    items = w.m["gradle"].plan(K.Event("pr_closed", repo=REPO, branch="feature/x", pr=31))
    assert rel(items, w.fx["wts"] / "den-x") == [".gradle", "build"]
    assert all(i.owner["branch"] == "feature/x" and i.owner["source"] == "git" for i in items)


def test_gradle_pr_closed_for_another_repo_plans_nothing(w):
    assert w.m["gradle"].plan(K.Event("pr_closed", repo="COPUR/other", branch="feature/x", pr=31)) == []


def test_gradle_tick_ages_global_caches_and_keeps_newest_wrappers(w):
    got = names(w.m["gradle"].plan(K.Event("inventory_tick")))
    assert got == ["8.10", "gradle-8.1", "old"]


def test_gradle_wrapper_dists_referenced_by_a_checkout_are_kept(w):
    """A dist dir's mtime is when it was downloaded, not when it was last used: any wrapper a checkout still pins stays."""
    props = pathlib.Path(w.v["work_root"], "worktrees/den-x/gradle/wrapper/gradle-wrapper.properties")
    props2 = pathlib.Path(w.v["work_root"], "some-repo/gradle/wrapper/gradle-wrapper.properties")
    jfx.put(props, "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.1-bin.zip\n")
    jfx.put(props2, "distributionBase=GRADLE_USER_HOME\n")
    try:
        assert names(w.m["gradle"].plan(K.Event("inventory_tick"))) == ["8.10", "old"]
    finally:
        props.unlink(); props2.unlink()


def test_node_pr_closed_lockfile_and_head_pushed(w):
    assert names(w.m["node"].plan(K.Event("pr_closed", repo=REPO, branch="feature/x"))) == [".next", "coverage", "dist", "node_modules"]
    assert names(w.m["node"].plan(K.Event("lockfile_changed", repo=REPO, branch="feature/x"))) == ["node_modules"]
    # only the manifest-stamped dist knows its SHA (b*40): a new head makes it obsolete, git-derived outputs are never guessed
    assert names(w.m["node"].plan(K.Event("head_pushed", repo=REPO, branch="feature/x", sha="f" * 40))) == ["dist"]
    assert w.m["node"].plan(K.Event("head_pushed", repo=REPO, branch="feature/x", sha="b" * 40)) == []
    assert names(w.m["node"].plan(K.Event("inventory_tick"))) == ["old"]


def test_node_dist_owner_comes_from_the_manifest(w):
    dist = [i for i in w.m["node"].discover() if i.ref.endswith("/dist")][0]
    assert dist.owner["source"] == "manifest" and dist.owner["pr"] == 31 and dist.owner["sha"] == "b" * 40


def test_python_venv_and_uv_cache(w):
    assert names(w.m["python"].plan(K.Event("pr_closed", repo=REPO, branch="feature/x"))) == [".venv"]
    assert names(w.m["python"].plan(K.Event("inventory_tick"))) == ["old-v1"]


def test_codeql_databases_and_old_bundles(w):
    assert names(w.m["codeql_db"].plan(K.Event("pr_merged", repo=REPO, branch="feature/x"))) == ["codeql-db"]
    assert names(w.m["codeql_db"].plan(K.Event("scanner_db_updated"))) == ["codeql-bundle-v2.24.0"]


def test_scanner_db_generations_fanal_and_sboms(w):
    gen = w.m["scanner_db"].plan(K.Event("scanner_db_updated"))
    assert [pathlib.Path(i.ref) for i in gen] == [pathlib.Path(w.v["work_root"]) / "var/osv-db"]
    assert names(w.m["scanner_db"].plan(K.Event("inventory_tick"))) == ["old"]
    assert names(w.m["scanner_db"].plan(K.Event("pr_closed", repo=REPO, branch="feature/x"))) == ["x.sbom.json"]


def test_logs_only_old_files(w):
    assert names(w.m["logs"].plan(K.Event("inventory_tick"))) == ["old.log"]


def test_release_package_never_touches_records_and_excludes_the_verified_one(w):
    items = w.m["release_package"].plan(K.Event("package_verified", repo="den", package="den-2.1.0"))
    assert names(items) == ["den-1.0.0.work", "den-1.1.0.work", "den-1.2.0.work", "den-2.0.0.work"]
    assert names(w.m["release_package"].plan(K.Event("package_rolled_back", repo="den", package="den-2.0.0"))) == ["den-2.0.0.work"]
    assert w.m["release_package"].plan(K.Event("package_rolled_back", repo="den")) == []


def test_docker_images_by_pr_head_and_package(w):
    m = w.m["docker_images"]
    assert [i.ref for i in m.plan(K.Event("pr_closed", repo=REPO, pr=31))] == ["sha256:pr31"]     # in-use image skipped
    assert sorted(i.ref for i in m.plan(K.Event("head_pushed", repo=REPO, branch="feature/x", sha="a" * 40))) == ["sha256:oldhead"]
    assert sorted(i.ref for i in m.plan(K.Event("package_verified", repo=REPO, package="den-1.1.0"))) == ["sha256:pkg100"]
    assert [i.ref for i in m.plan(K.Event("package_rolled_back", repo=REPO, package="den-1.1.0"))] == ["sha256:pkg110"]
    assert not any(i.ref == "sha256:unlabelled" for e in ("pr_closed", "head_pushed") for i in m.plan(K.Event(e, repo=REPO, pr=31)))
    assert m.classify_owner(K.Item("docker_images", "image", "sha256:pr31", 0, "x"))["pr"] == 31


def test_docker_containers_only_old_stopped_non_essential(w):
    assert [i.ref for i in w.m["docker_containers"].plan(K.Event("inventory_tick"))] == ["old-stack"]


def test_docker_containers_desktop_extensions_match_essential_globs(w):
    w.d.add_container("ext-svc", "sha256:e", labels={"com.docker.compose.project": "virag_redis-enterprise-docker-extension-desktop-extension"},
                      created=jfx.OLD, finished="2020-01-01T00:00:00Z")
    assert "ext-svc" not in [i.ref for i in w.m["docker_containers"].plan(K.Event("inventory_tick"))]


def test_docker_containers_need_approval_in_0_1_0(w):
    assert w.c["lifecycle"]["modules"]["docker_containers"]["action"] == "approval"


def test_gradle_wrapper_marker_files_are_never_planned(w):
    tag = pathlib.Path(w.v["home"], ".gradle/wrapper/dists/CACHEDIR.TAG"); jfx.put(tag, "Signature: 8a477f597d28d172789f06886806bc55", age=jfx.OLD)
    try:
        assert "CACHEDIR.TAG" not in names(w.m["gradle"].plan(K.Event("inventory_tick")))
    finally:
        tag.unlink()


def test_docker_containers_never_orphan_a_volume(w):
    """A stopped postgres/mongo of an idle stack keeps its data in a volume: removing the container would orphan an anonymous
    volume (compose up then starts empty). Containers with volume mounts are never planned."""
    w.d.add_container("old-db", "sha256:pg", labels={"com.docker.compose.project": "con-mvp"}, created=jfx.OLD,
                      mounts=[{"Type": "volume", "Name": "a" * 64, "Destination": "/var/lib/postgresql/data"}])
    w.d.add_container("old-app-bind", "sha256:a", labels={"com.docker.compose.project": "con-mvp"}, created=jfx.OLD,
                      mounts=[{"Type": "bind", "Source": "/tmp/x", "Destination": "/x"}])
    refs = [i.ref for i in w.m["docker_containers"].plan(K.Event("inventory_tick"))]
    assert "old-db" not in refs and "old-app-bind" in refs


def test_docker_containers_age_counts_from_when_it_stopped(w):
    """Created long ago but stopped an hour ago (an idle stack paused this morning) is not old."""
    import datetime as dt
    recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
    w.d.add_container("paused-today", "sha256:a", labels={"com.docker.compose.project": "lend-dev"}, created=jfx.OLD, finished=recent)
    w.d.add_container("stopped-long-ago", "sha256:a", labels={"com.docker.compose.project": "lend-dev"}, created=jfx.OLD,
                      finished="2020-01-01T00:00:00Z")
    refs = [i.ref for i in w.m["docker_containers"].plan(K.Event("inventory_tick"))]
    assert "paused-today" not in refs and "stopped-long-ago" in refs


def test_buildx_cache_over_cap(w):
    it = w.m["buildx_cache"].plan(K.Event("ci_job_done"))
    assert len(it) == 1 and it[0].meta["keep_storage"] == 2 * 1000 ** 3 and it[0].size == 1000 ** 3
    w.d.build_cache = 10
    assert w.m["buildx_cache"].plan(K.Event("ci_job_done")) == []
    w.d.build_cache = 3 * 1000 ** 3


def test_dind_prune_after_the_runners_job(w):
    assert [i.ref for i in w.m["dind_volumes"].plan(K.Event("ci_job_done", repo=REPO))] == ["copur-runner-den"]
    assert [i.ref for i in w.m["dind_volumes"].plan(K.Event("ci_job_done", data={"runner": "copur-runner-den"}))] == ["copur-runner-den"]
    assert w.m["dind_volumes"].plan(K.Event("ci_job_done", repo="COPUR/n8n-mcp")) == []


def test_runner_work_fallback_only_when_the_hook_did_not_clean(w):
    m = w.m["runner_work"]
    assert m.plan(K.Event("ci_job_done", data={"runner": "copur-runner-den", "hook_cleaned": True})) == []
    assert [i.kind for i in m.plan(K.Event("ci_job_done", data={"runner": "copur-runner-den"}))] == ["runner_clean"]
    assert m.plan(K.Event("ci_job_done")) == []


def test_kind_cluster_of_the_finished_job(w):
    assert [i.ref for i in w.m["kind"].plan(K.Event("ci_job_done", data={"run_id": 123}))] == ["gate-123"]
    assert w.m["kind"].plan(K.Event("ci_job_done", data={"run_id": 999})) == []


def test_git_worktree_plan_and_owner(w):
    items = w.m["git_worktree"].plan(K.Event("pr_merged", repo=REPO, branch="feature/x", pr=31, sha=w.fx["sha"]))
    assert names(items) == ["den-x"] and items[0].size > 0 and items[0].owner["upstream"]
    assert w.m["git_worktree"].plan(K.Event("pr_merged", repo=REPO)) == []


def test_rollback_pins(tmp_path):
    c = jfx.make_cfg(tmp_path, "linux")
    pk = pathlib.Path(c["release"]["packages_dir"]); pk.mkdir(parents=True)
    for i, pid in enumerate(["den-1.0.0", "den-1.1.0", "den-1.2.0", "den-1.3.0", "den-2.0.0", "den-2.1.0", "den-2.2.0"]):
        feats = [{"id": "S2", "pinned": pid == "den-1.1.0"}]
        (pk / f"{pid}.json").write_text(json.dumps({"package_id": pid, "repo": "den", "created": f"2026-12-0{i + 1}", "features": feats}))
    (pk / "bad.json").write_text("{")
    pl = pathlib.Path(c["release"]["plans_dir"]); pl.mkdir(parents=True)
    (pl / "p.json").write_text(json.dumps({"rolled_back": [{"package_id": "den-1.2.0"}]})); (pl / "bad.json").write_text("{")
    sv = pathlib.Path(c["paths"]["var_dir"]) / "steward"; sv.mkdir(parents=True); (sv / "pins.json").write_text('["den-x"]')
    pins = PN.rollback_pins(c)
    # baseline, pinned feature, rolled-back target, last 3, explicit pin; den-1.3.0 is the only unprotected package
    assert pins == {"den-1.0.0", "den-1.1.0", "den-1.2.0", "den-2.0.0", "den-2.1.0", "den-2.2.0", "den-x"}
