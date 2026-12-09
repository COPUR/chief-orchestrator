"""Unit: event sources (GitHub poll, release log, spool, scanner DB) turn lifecycle facts into steward events."""
import json, os, pathlib, sys, time, types
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pytest
import jfx
from orchestrator.steward import sources as S, core as K


def pr(n, state="OPEN", head="a", merged=None, branch="b"):
    return {"number": n, "state": state, "headRefName": branch, "headRefOid": head * 40, "mergedAt": merged}


def test_github_poller_emits_transitions_once(tmp_path):
    data = {"COPUR/x": [pr(1), pr(2, "CLOSED"), pr(3, "MERGED", merged="2026-12-09")]}
    p = S.GitHubPoller(tmp_path / "gh.json", ["COPUR/x", "COPUR/x"], fetch=lambda r: data[r])
    ev, err = p.poll()
    assert sorted((e.type, e.pr) for e in ev) == [("pr_closed", 2), ("pr_merged", 3)] and not err
    assert p.poll()[0] == []                                  # nothing new
    data["COPUR/x"] = [pr(1, head="b"), pr(2, "CLOSED"), pr(3, "MERGED", merged="x")]
    ev, _ = p.poll()
    assert [(e.type, e.pr, e.sha, e.data["previous_sha"]) for e in ev] == [("head_pushed", 1, "b" * 40, "a" * 40)]
    data["COPUR/x"] = [pr(1, "MERGED", head="b", merged="y")]
    assert [e.type for e in p.poll()[0]] == ["pr_merged"]


def test_github_poller_survives_a_failing_repo(tmp_path):
    def f(r):
        if r == "COPUR/bad": raise RuntimeError("401")
        return [pr(5, "CLOSED")]
    ev, err = S.GitHubPoller(tmp_path / "gh.json", ["COPUR/bad", "COPUR/ok"], fetch=f).poll()
    assert [e.repo for e in ev] == ["COPUR/ok"] and err == ["COPUR/bad: RuntimeError"]


def test_gh_fetch_is_read_only_and_masks_errors():
    seen = {}
    def run(cmd):
        seen["cmd"] = cmd
        return types.SimpleNamespace(returncode=0, stdout='[{"number":1}]', stderr="")
    assert S.gh_fetch("COPUR/x", run=run) == [{"number": 1}]
    assert seen["cmd"][:3] == ["gh", "pr", "list"] and "--state" in seen["cmd"]
    bad = lambda cmd: types.SimpleNamespace(returncode=1, stdout="", stderr="token=github_pat_ABCDEFGHIJKLMNOPQRSTUVWX bad")
    with pytest.raises(RuntimeError) as e:
        S.gh_fetch("COPUR/x", run=bad)
    assert "github_pat_" not in str(e.value)


def test_release_source_reads_since_cursor(tmp_path):
    rows = [{"seq": 1, "event": {"type": "PackageBuilt", "data": {"package_id": "den-1.0.0"}}},
            {"seq": 2, "event": {"type": "PackageVerified", "commit": "c" * 40, "data": {"package_id": "den-1.0.0"}}},
            {"seq": 3, "event": {"type": "FeatureRolledBack", "feature": "S2", "version": 1, "data": {"package_id": "den-2.1.0"}}}]
    src = S.ReleaseSource(tmp_path / "cur.json", ["den"], read=lambda r: rows)
    ev = src.poll()
    assert [(e.type, e.package) for e in ev] == [("package_verified", "den-1.0.0"), ("package_rolled_back", "den-2.1.0")]
    assert src.poll() == []


def test_spool_consumes_good_and_quarantines_bad(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps({"type": "ci_job_done", "repo": "COPUR/x", "data": {"run_id": "1"}}))
    (tmp_path / "b.json").write_text("{nope")
    (tmp_path / "c.json").write_text(json.dumps({"type": "not_an_event"}))
    ev, bad = S.SpoolSource(tmp_path).poll()
    assert [e.type for e in ev] == ["ci_job_done"] and len(bad) == 2
    assert not (tmp_path / "a.json").exists() and (tmp_path / "b.bad").exists()
    assert S.SpoolSource(tmp_path / "missing").poll() == ([], [])


def test_scanner_source_fires_on_change_only(tmp_path):
    db = tmp_path / "db"; db.mkdir(); (db / "metadata.json").write_text("1")
    src = S.ScannerSource(tmp_path / "s.json", [str(db), str(tmp_path / "missing")])
    assert src.poll() == []
    t = time.time() + 100; os.utime(db / "metadata.json", (t, t))
    assert [e.type for e in src.poll()] == ["scanner_db_updated"]
    assert src.poll() == []


def test_default_sources_and_poll_all(tmp_path):
    c = jfx.make_cfg(tmp_path, "linux")
    srcs = S.default_sources(c, fetch=lambda r: [pr(9, "CLOSED")], release_read=lambda r: [])
    assert "COPUR/book-skills" in srcs["github"].repos and "COPUR/daily-ev-news-agent" in srcs["github"].repos
    sp = pathlib.Path(c["steward"]["var_dir"]) / "spool"; sp.mkdir(parents=True)
    (sp / "e.json").write_text(json.dumps({"type": "ci_job_done"}))
    ev, err = S.poll_all(srcs)
    assert {e.type for e in ev} == {"pr_closed", "ci_job_done"} and err == []
    srcs["release"].read = lambda r: (_ for _ in ()).throw(RuntimeError("pg down"))
    assert S.poll_all(srcs)[1] == ["release: RuntimeError"]


def test_state_file_is_written_atomically(tmp_path):
    S._save(tmp_path / "x.json", {"a": 1})
    assert S._load(tmp_path / "x.json") == {"a": 1} and S._load(tmp_path / "nope.json") == {}
