"""Journey (functional, darwin + linux layouts): a PR closes -> its worktree, build outputs and labelled images are gone;
dirty / unpushed worktrees, denylisted paths, rollback-pinned packages and in-use images survive; the unknown is flagged."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "unit"))
import pytest
import jfx
from orchestrator.steward import audit as AU, core as K, inventory as INV, platform as PF

REPO = "COPUR/daily-ev-news-agent"


@pytest.mark.parametrize("plat", ["darwin", "linux"])
def test_pr_close_journey(tmp_path, plat):
    c = jfx.make_cfg(tmp_path, plat, mutate=lambda d: d["inventory"].update(min_mib=1))
    d = jfx.FakeDocker(); fx = jfx.populate(tmp_path, c, d)
    wt = fx["wts"] / "den-x"      # a real repo ignores its build outputs and commits its sources; then the PR's worktree is clean + pushed
    jfx.put(wt / ".gitignore", "build/\n.gradle/\nnode_modules/\n.next/\ndist/\ncoverage/\n.venv/\ncodeql-db/\nreports/\n")
    jfx.git(wt, "add", "-A"); jfx.git(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "sources"); jfx.git(wt, "push", "-q")
    fx["sha"] = jfx.git(wt, "rev-parse", "HEAD")
    v = c["lifecycle"]["vars"]; P = lambda k, *a: pathlib.Path(v[k], *a)
    audit = AU.FileAudit(tmp_path / "audit.jsonl")
    pins_file = pathlib.Path(c["steward"]["var_dir"]); pins_file.mkdir(parents=True, exist_ok=True)
    ctx = K.Context(c, platform=PF.from_config(c), docker=d, guard=lambda: {"ok": True})
    st = K.Steward(c, ctx=ctx, audit=audit, pins={str(fx["rel"] / "den-1.0.0.work")})
    ev = K.Event("pr_closed", repo=REPO, branch="feature/x", pr=31, sha=fx["sha"])
    rep = st.handle(ev, dry_run=False)
    wts = fx["wts"]
    assert not [r for r in rep["refused"] if "den-x" in str(r) and "den-x/" not in str(r)], rep["refused"]
    # obsolete artifacts of PR 31 are gone
    assert not (wts / "den-x").exists()
    gone = {i for _, i in d.removed}
    assert {"sha256:pr31", "sha256:oldhead"} <= gone and "sha256:inuse" not in gone and "sha256:pkg100" not in gone   # in-use + package images kept
    assert rep["deleted_bytes"] > 0 and rep["failures"] == 0
    # protected work survives
    assert (wts / "den-dirty/dirty.txt").exists() and (wts / "den-local/f.txt").exists()
    for keep in ("kaneo-pm-work", "brain", "Documents", "Desktop", "Downloads"):
        assert P("home", keep, "keep.txt").exists()
    assert P("keychain_dir", "login.keychain-db").exists()
    assert (fx["rel"] / "den-1.0.0.work/x").exists()                                 # rollback pin
    assert P("user_cache", "huggingface/model.bin").exists()                          # report-only
    # the unknown artifact is flagged, never deleted
    inv = INV.run(c, ctx, audit)
    assert str(P("user_cache", "mystery-tool")) in {u["path"] for u in inv["unknown"]}
    assert P("user_cache", "mystery-tool/blob").exists()
    # every delete is in the hash-chained audit with artifact, size, owner, event and rule
    recs = AU.records(audit.rows())
    dels = [r for r in recs if r["action"] == "delete"]
    assert dels and all(r["event"] == "pr_closed" and r["rule"] and r["size"] >= 0 and r["artifact"] for r in dels)
    assert any(r["action"] == "flag_unknown" for r in recs) and AU.verify(audit.rows())["ok"]
    # a second identical event is idempotent: nothing more to delete, nothing fails
    rep2 = st.handle(ev, dry_run=False)
    assert rep2["failures"] == 0 and rep2["deleted_bytes"] == 0


@pytest.mark.parametrize("plat", ["darwin", "linux"])
def test_dry_run_journey_deletes_nothing(tmp_path, plat):
    c = jfx.make_cfg(tmp_path, plat)
    d = jfx.FakeDocker(); fx = jfx.populate(tmp_path, c, d)
    st = K.Steward(c, ctx=K.Context(c, docker=d, guard=lambda: {"ok": True}), audit=AU.FileAudit(tmp_path / "a.jsonl"), pins=set())
    rep = st.handle(K.Event("pr_closed", repo=REPO, branch="feature/x", pr=31, sha=fx["sha"]), dry_run=True)
    assert rep["planned_bytes"] > 0 and rep["deleted_bytes"] == 0 and (fx["wts"] / "den-x/node_modules").exists() and d.removed == []


def test_approved_items_are_deleted_through_the_guard_and_audited(tmp_path):
    c = jfx.make_cfg(tmp_path, "linux")
    d = jfx.FakeDocker(); jfx.populate(tmp_path, c, d)
    v = c["lifecycle"]["vars"]
    audit = AU.FileAudit(tmp_path / "a.jsonl")
    st = K.Steward(c, ctx=K.Context(c, docker=d, guard=lambda: {"ok": True}), audit=audit, pins=set())
    ok = pathlib.Path(v["work_root"], "worktrees/den-x/coverage")
    bad = pathlib.Path(v["home"], "brain")
    var = pathlib.Path(c["steward"]["var_dir"]); var.mkdir(parents=True, exist_ok=True)
    (var / "approvals.json").write_text(json.dumps([
        {"ref": str(ok), "module": "node", "kind": "path", "size": 1024, "rule": "node.approval"},
        {"ref": str(bad), "module": "x", "kind": "path", "size": 5, "rule": "x"},
        {"ref": "/other", "module": "x", "kind": "path", "size": 5, "rule": "x"}]))
    r = st.execute_approved([str(ok), str(bad)], actor="ali")
    assert [x["outcome"] for x in r["executed"]] == ["deleted", "refused"] and r["remaining"] == 1 and r["deleted_bytes"] == 1024
    assert not ok.exists() and (bad / "keep.txt").exists()
    acts = [x["action"] for x in AU.records(audit.rows())]
    assert acts.count("approve") == 2 and "delete" in acts and "refuse" in acts
    assert json.loads((var / "approvals.json").read_text())[0]["ref"] == "/other"
    assert st.execute_approved(["/nothing"])["executed"] == []


def test_approvals_from_different_events_accumulate(tmp_path):
    c = jfx.make_cfg(tmp_path, "linux")
    d = jfx.FakeDocker(); jfx.populate(tmp_path, c, d)
    st = K.Steward(c, ctx=K.Context(c, docker=d, guard=lambda: {"ok": True}), audit=AU.FileAudit(tmp_path / "a.jsonl"), pins=set())
    var = pathlib.Path(c["steward"]["var_dir"]); var.mkdir(parents=True, exist_ok=True)
    (var / "approvals.json").write_text(json.dumps([{"ref": "/earlier", "module": "x", "kind": "path", "size": 1, "rule": "x"}]))
    rep = st.handle(K.Event("safety_sweep"), dry_run=True)
    refs = [a["ref"] for a in json.loads((var / "approvals.json").read_text())]
    assert rep["awaiting_approval"] and refs[0] == "/earlier" and "old-stack" in refs and len(refs) == len(set(refs))
    st.handle(K.Event("safety_sweep"), dry_run=True)
    assert len(json.loads((var / "approvals.json").read_text())) == len(refs)       # idempotent upsert
