"""Unit: collector rules for the agent tool homes (~/.gemini Antigravity / Gemini CLI, ~/.hermes, ~/.vagrant.d) (Ali, 9 Dec 11:25 Dubai).
Only clearly regenerable things are auto; anything else is approval-only; history, credentials and active state are never touched."""
import json, os, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pytest
import jfx
from orchestrator import config as C
from orchestrator.steward import audit as AU, core as K, inventory as INV, platform as PF

REPO = "COPUR/daily-ev-news-agent"
AUTO = {"agent_scratch_outputs", "tool_caches"}
APPROVAL = {"agent_scratch_clones", "agent_browser_cache", "vagrant_boxes"}


@pytest.fixture(params=["darwin", "linux"])
def w(tmp_path, request):
    c = jfx.make_cfg(tmp_path, request.param, mutate=lambda d: d["inventory"].update(min_mib=1))
    d = jfx.FakeDocker(); fx = jfx.populate_agents(tmp_path, c)
    ctx = K.Context(c, platform=PF.from_config(c), docker=d, guard=lambda: {"ok": True})
    reg = K.Registry(c["lifecycle"], ctx)
    return type("W", (), {"c": c, "ctx": ctx, "m": reg.modules, "fx": fx, "v": c["lifecycle"]["vars"], "d": d, "root": tmp_path})


def names(items):
    return sorted(pathlib.Path(i.ref).name for i in items)


def rel(items, base):
    return sorted(str(pathlib.Path(i.ref).relative_to(base)) for i in items)


# ---- config
def test_modules_are_declared_with_the_right_action(w):
    mods = w.c["lifecycle"]["modules"]
    assert {n for n in AUTO if mods[n]["action"] == "auto"} == AUTO and {n for n in APPROVAL if mods[n]["action"] == "approval"} == APPROVAL
    assert mods["agent_history"]["action"] == "report_only"
    assert set(AUTO | APPROVAL) <= set(w.m) and "agent_history" not in w.m


def test_history_credentials_and_active_state_are_hard_denied_and_cannot_be_removed(w):
    deny = set(w.c["lifecycle"]["safety"]["denylist_paths"]); h = pathlib.Path(w.v["home"])
    for p in (".gemini/oauth_creds.json", ".gemini/google_accounts.json", ".gemini/history", ".gemini/antigravity/conversations",
              ".gemini/antigravity-ide/conversations", ".gemini/antigravity-cli/conversations", ".gemini/antigravity-browser-profile/Default",
              ".hermes/.env", ".hermes/auth.json", ".hermes/state.db", ".hermes/sessions", ".hermes/memories", ".hermes/config.yaml",
              ".hermes/skills", ".vagrant.d/data", ".vagrant.d/insecure_private_key", ".vagrant.d/insecure_private_keys"):
        assert str(h / p) in deny, p
    globs = set(w.c["lifecycle"]["safety"]["denylist_path_globs"])
    assert {"**/.system_generated", "**/.user_uploaded", "**/.git"} <= globs


def test_loader_re_adds_mandatory_agent_protections_even_if_the_file_drops_them(tmp_path):
    c = jfx.make_cfg(tmp_path, "linux", mutate=lambda d: (d["safety"].update(denylist_paths=["${home}/.ssh"], denylist_path_globs=[])))
    sf = c["lifecycle"]["safety"]; h = c["lifecycle"]["vars"]["home"]
    assert f"{h}/.gemini/oauth_creds.json" in sf["denylist_paths"] and f"{h}/.hermes/.env" in sf["denylist_paths"]
    assert "**/.system_generated" in sf["denylist_path_globs"] and "**/.git" in sf["denylist_path_globs"]


@pytest.mark.parametrize("rel_path", [".gemini/antigravity/brain/conv-big/.system_generated/steps/1/out.txt",
                                      ".gemini/antigravity/brain/conv-big/.user_uploaded/file.png",
                                      ".gemini/antigravity/conversations/c1.db", ".gemini/oauth_creds.json",
                                      ".gemini/antigravity-browser-profile/Default/Cookies", ".hermes/.env", ".hermes/auth.json", ".hermes/sessions/s1.json",
                                      ".hermes/state.db", ".vagrant.d/insecure_private_key", ".vagrant.d/data/machine-index/index"])
@pytest.mark.parametrize("module", sorted(AUTO | APPROVAL))
def test_guard_refuses_protected_paths_for_every_new_module(w, module, rel_path):
    ok, why = K.Guard(w.c["lifecycle"], w.ctx).check(K.Item(module, "path", str(pathlib.Path(w.v["home"]) / rel_path), 1, "x"), K.Event("inventory_tick"))
    assert not ok and why.startswith("denylist"), why


# ---- agent_scratch_outputs (auto)
def test_scratch_outputs_on_pr_closed_take_only_that_clones_ignored_outputs(w):
    items = w.m["agent_scratch_outputs"].plan(K.Event("pr_closed", repo=REPO, branch="feature/a", pr=7))
    assert rel(items, w.fx["scratch"]) == ["clone-pushed/.venv", "clone-pushed/node_modules"]
    assert all(i.owner["repo"] == REPO and i.owner["branch"] == "feature/a" for i in items)
    assert w.m["agent_scratch_outputs"].plan(K.Event("pr_closed", repo="COPUR/other", branch="feature/a")) == []


def test_scratch_outputs_on_tick_need_idle_ignored_outputs(w):
    got = rel(w.m["agent_scratch_outputs"].plan(K.Event("inventory_tick")), w.fx["scratch"])
    assert "clone-pushed/node_modules" in got and "clone-dirty/node_modules" in got and "clone-unpushed/.venv" in got   # regenerable even if the clone is not pushed
    assert not any(g.startswith("clone-fresh/") for g in got)              # touched within min_idle_days
    assert not any(g.startswith("clone-noignore/") for g in got)           # not git-ignored: could be tracked, never guessed
    assert not any(g.startswith("not-a-repo/") for g in got)               # no clone, no owner
    assert not any(".system_generated" in g or g.endswith("report.md") for g in got)


def test_scratch_outputs_never_plan_the_clone_itself_or_history(w):
    for ev in (K.Event("inventory_tick"), K.Event("pr_closed", repo=REPO, branch="feature/a")):
        for i in w.m["agent_scratch_outputs"].plan(ev):
            assert pathlib.Path(i.ref).name in ("node_modules", ".venv", "__pycache__", ".next", "coverage")


# ---- agent_scratch_clones (approval)
def test_scratch_clones_on_tick_only_idle_clean_pushed(w):
    got = names(w.m["agent_scratch_clones"].plan(K.Event("inventory_tick")))
    assert got == ["clone-pushed"]
    assert not {"clone-dirty", "clone-unpushed", "clone-fresh", "clone-active", "not-a-repo"} & set(got)


def test_scratch_clones_on_pr_closed_match_repo_branch_and_still_need_clean_pushed(w):
    assert names(w.m["agent_scratch_clones"].plan(K.Event("pr_closed", repo=REPO, branch="feature/a"))) == ["clone-pushed"]
    assert w.m["agent_scratch_clones"].plan(K.Event("pr_closed", repo=REPO, branch="feature/dirty")) == []
    assert w.m["agent_scratch_clones"].plan(K.Event("pr_merged", repo=REPO, branch="feature/unpushed")) == []


def test_clone_kind_exists_and_guard_rechecks_clean_and_pushed_at_delete_time(w):
    assert "clone" in K.KINDS
    g = K.Guard(w.c["lifecycle"], w.ctx)
    mk = lambda p: K.Item("agent_scratch_clones", "clone", str(p), 1, "x")
    assert g.check(mk(w.fx["pushed"]))[0] is True
    for key, why in (("dirty", "uncommitted"), ("unpushed", "unpushed"), ("active", "uncommitted")):
        ok, msg = g.check(mk(w.fx[key]))
        assert not ok and why in msg
    jfx.put(w.fx["pushed"] / "late-edit.txt", "x")                          # became dirty after planning
    assert not g.check(mk(w.fx["pushed"]))[0]
    for bad in (w.fx["scratch"], w.fx["scratch"].parent, pathlib.Path(w.v["home"], ".gemini"), w.fx["scratch"] / "not-a-repo"):
        assert not g.check(mk(bad))[0], bad
    jfx.git(w.fx["pushed"], "stash", "list")
    os.symlink(w.fx["fresh"], w.fx["scratch"] / "link-clone")
    assert not g.check(mk(w.fx["scratch"] / "link-clone"))[0]


def test_clone_with_a_stash_is_not_deletable(w):
    jfx.put(w.fx["pushed"] / "README.md", "changed"); jfx.git(w.fx["pushed"], "stash", "-q")
    ok, msg = K.Guard(w.c["lifecycle"], w.ctx).check(K.Item("agent_scratch_clones", "clone", str(w.fx["pushed"]), 1, "x"))
    assert not ok and "stash" in msg


def test_approved_clone_is_deleted_through_ops_and_audited(w, tmp_path):
    audit = AU.FileAudit(tmp_path / "a.jsonl")
    st = K.Steward(w.c, ctx=w.ctx, audit=audit, pins=set())
    var = pathlib.Path(w.c["steward"]["var_dir"]); var.mkdir(parents=True, exist_ok=True)
    it = K.Item("agent_scratch_clones", "clone", str(w.fx["pushed"]), 5, "approved", rule="agent_scratch_clones.approval")
    bad = K.Item("agent_scratch_clones", "clone", str(w.fx["dirty"]), 5, "approved")
    (var / "approvals.json").write_text(json.dumps([it.to_dict(), bad.to_dict()]))
    r = st.execute_approved([it.ref, bad.ref], actor="ali")
    assert [x["outcome"] for x in r["executed"]] == ["deleted", "refused"]
    assert not w.fx["pushed"].exists() and (w.fx["dirty"] / "dirty.txt").exists()
    assert [x["action"] for x in AU.records(audit.rows())].count("delete") == 1


# ---- agent_browser_cache (approval)
def test_browser_cache_lists_idle_cache_directories_only_never_models_recordings_or_the_logged_in_profile(w):
    """Ali, 9 Dec 12:08: cache directories only (Cache, Code Cache, GPUCache and similar), untouched 30+ days. Never the Default
    profile, cookies, login data, local storage, on-device models, component downloads or recordings."""
    bp = pathlib.Path(w.v["home"], ".gemini/antigravity-browser-profile")
    items = w.m["agent_browser_cache"].plan(K.Event("inventory_tick"))
    got = {str(pathlib.Path(i.ref).relative_to(pathlib.Path(w.v["home"], ".gemini"))) for i in items}
    assert got == {"antigravity-browser-profile/GraphiteDawnCache"}
    assert (bp / "Default/Cookies").exists() and (bp / "OptGuideOnDeviceModel").exists()


# ---- tool_caches (auto)
def test_tool_caches_age_out_package_manager_caches_only(w):
    got = rel(w.m["tool_caches"].plan(K.Event("inventory_tick")), pathlib.Path(w.v["home"], ".hermes"))
    assert got == ["cache/pnpm/store-old"]
    assert w.m["tool_caches"].plan(K.Event("pr_closed", repo=REPO, branch="x")) == []


# ---- vagrant_boxes (approval)
def test_vagrant_boxes_unreferenced_or_stale_referenced_are_listed_in_use_kept(w):
    items = w.m["vagrant_boxes"].plan(K.Event("inventory_tick"))
    assert names(items) == ["a-VAGRANTSLASH-free", "hashicorp-VAGRANTSLASH-precise64"]
    assert "b-VAGRANTSLASH-inuse" not in names(items)
    assert all("references" in i.reason or "no machine" in i.reason for i in items)
    assert (pathlib.Path(w.v["home"]) / ".vagrant.d/data/machine-index/index").exists()


def test_vagrant_boxes_without_a_machine_index_are_all_unreferenced(w):
    (pathlib.Path(w.v["home"]) / ".vagrant.d/data/machine-index/index").unlink()
    assert len(w.m["vagrant_boxes"].plan(K.Event("inventory_tick"))) == 3


# ---- the whole machine: sweep plans, approvals queue, nothing protected is touched
def test_sweep_dry_run_queues_approvals_and_real_run_only_does_auto(w, tmp_path):
    audit = AU.FileAudit(tmp_path / "a.jsonl")
    st = K.Steward(w.c, ctx=w.ctx, audit=audit, pins=set())
    rep = st.handle(K.Event("safety_sweep"), dry_run=False)
    pend = {a["module"] for a in rep["awaiting_approval"]}
    assert {"agent_scratch_clones", "agent_browser_cache", "vagrant_boxes"} <= pend
    assert not (w.fx["pushed"] / "node_modules").exists() and w.fx["pushed"].exists()          # auto outputs gone, clone waits for approval
    assert (w.fx["fresh"] / "node_modules").exists()
    h = pathlib.Path(w.v["home"])
    for keep in (".gemini/oauth_creds.json", ".gemini/antigravity/conversations/c1.db", ".gemini/antigravity/brain/conv-big/.system_generated/steps/1/out.txt",
                 ".gemini/antigravity/brain/conv-big/report.md", ".gemini/antigravity-browser-profile/Default/Cookies", ".hermes/.env", ".hermes/auth.json",
                 ".hermes/sessions/s1.json", ".hermes/cache/pnpm/store-new/f", ".hermes/hermes-agent/hermes_cli/main.py", ".hermes/tools/node-26/bin/node",
                 ".vagrant.d/boxes/a-VAGRANTSLASH-free/1.0/vmware/disk.vmdk", ".vagrant.d/insecure_private_key"):
        assert (h / keep).exists(), keep
    assert not (h / ".hermes/cache/pnpm/store-old").exists()


# ---- unknown detection: reviewed homes are known, report-only history is listed
def test_reviewed_agent_homes_are_not_flagged_unknown_and_history_is_report_only(w):
    inv = INV.scan(w.c, w.ctx)
    flagged = {u["path"] for u in inv["unknown"]}
    h = pathlib.Path(w.v["home"])
    assert not {str(h / ".gemini"), str(h / ".hermes"), str(h / ".vagrant.d")} & flagged
    ro = inv["report_only"]["agent_history"]
    assert any(p.endswith(".gemini/antigravity/conversations") for p in ro) and any(p.endswith(".hermes/sessions") for p in ro)


def test_clone_with_commits_only_on_another_local_branch_is_not_deletable(w):
    jfx.git(w.fx["pushed"], "checkout", "-q", "-b", "side"); jfx.put(w.fx["pushed"] / "side.txt", "s")
    jfx.git(w.fx["pushed"], "add", "-A"); jfx.git(w.fx["pushed"], "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "side")
    jfx.git(w.fx["pushed"], "checkout", "-q", "feature/a")                       # current branch is pushed; 'side' is not
    ok, msg = K.Guard(w.c["lifecycle"], w.ctx).check(K.Item("agent_scratch_clones", "clone", str(w.fx["pushed"]), 1, "x"))
    assert not ok and "unpushed" in msg


def _chk(w, p):
    return K.Guard(w.c["lifecycle"], w.ctx).check(K.Item("agent_scratch_clones", "clone", str(p), 1, "x"))


def test_clone_guard_refuses_outside_roots_history_globs_symlinked_parents_and_linked_worktrees(w, tmp_path):
    elsewhere = jfx.scratch_clone(tmp_path, tmp_path / "elsewhere" / "clone-e")                  # clean + pushed, but not under a root
    ok, msg = _chk(w, elsewhere); assert not ok and "outside" in msg
    hist = jfx.scratch_clone(tmp_path, w.fx["scratch"].parent / ".system_generated" / "clone-h")  # history folder name inside a root
    ok, msg = _chk(w, hist); assert not ok and "denylist" in msg
    real = jfx.scratch_clone(tmp_path, tmp_path / "real-conv" / "scratch" / "clone-r")
    link = w.fx["scratch"].parent.parent / "conv-link"; os.symlink(tmp_path / "real-conv", link)
    ok, msg = _chk(w, link / "scratch" / "clone-r"); assert not ok and "symlink escape" in msg
    jfx.git(w.fx["pushed"], "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "wt-branch")
    ok, msg = _chk(w, w.fx["pushed"]); assert not ok and "worktree" in msg


def test_vagrant_box_referenced_only_by_a_vagrantfile_is_kept(w):
    """Ali, 9 Dec 12:08: only boxes that no Vagrantfile or VM references. ~/mock/Vagrantfile uses a box the machine index lost."""
    home = pathlib.Path(w.v["home"])
    vf = home / "mock" / "Vagrantfile"
    jfx.put(vf, 'Vagrant.configure("2") do |config|\n  config.vm.box = "a/free"\nend\n')
    mod = w.m["vagrant_boxes"]
    mod.rules["vagrantfiles"] = [str(vf)]
    assert names(mod.plan(K.Event("inventory_tick"))) == ["hashicorp-VAGRANTSLASH-precise64"]


def test_recent_conversation_skips_its_scratch_clones_and_outputs(w):
    bg = w.fx["scratch"].parent                                   # brain/conv-big
    jfx.put(bg.parent.parent / "annotations" / (bg.name + ".pbtxt"), 'title:"x" last_user_view_time:{seconds:1}')   # viewed just now
    assert w.m["agent_scratch_outputs"].plan(K.Event("inventory_tick")) == []
    assert w.m["agent_scratch_clones"].plan(K.Event("inventory_tick")) == []
