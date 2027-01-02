"""Unit (9 Dec 2026, the owner's decision 1): deterministic export of the canonical event log to .release/events.jsonl."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import events as E, export as X


def ev(t="FeatureAdded", f="F1", v=1, **kw):
    return E.make_event(t, "den", feature=f, version=v, actor="chief-den", commit="c1", pr=1, mvp="MVP-1", tests=["T1"],
                        paths=["a.ts"], ts="2026-12-06T05:05:35Z", **kw)


def filled(tmp_path, n=3):
    s = E.FileStore(tmp_path / "ev")
    for i in range(n):
        s.append(ev(f="F%d" % i))
    return s


def test_export_is_deterministic_and_machine_independent(tmp_path):
    s = filled(tmp_path)
    a = X.render(s.read("den")); b = X.render(s.read("den"))
    assert a == b and a.endswith("\n") and len(a.splitlines()) == 3
    row = json.loads(a.splitlines()[0])
    assert set(row) == {"seq", "prev_hash", "hash", "body"} and a == "".join(json.dumps(json.loads(l), sort_keys=True) + "\n" for l in a.splitlines())
    s2 = E.FileStore(tmp_path / "other")
    for i in range(3):
        s2.append(ev(f="F%d" % i))
    assert X.render(s2.read("den")) == a                      # same events -> byte-identical file, whichever store


def test_write_export_creates_dot_release_file_and_is_idempotent(tmp_path):
    s = filled(tmp_path)
    r = X.write(s, "den", tmp_path / "wt", ".release/events.jsonl")
    p = pathlib.Path(r["path"])
    assert p == tmp_path / "wt/.release/events.jsonl" and r["count"] == 3 and len(r["sha256"]) == 64
    before = p.read_bytes(); assert X.write(s, "den", tmp_path / "wt", ".release/events.jsonl")["sha256"] == r["sha256"]
    assert p.read_bytes() == before
    s.append(ev(f="F9"))
    assert X.write(s, "den", tmp_path / "wt", ".release/events.jsonl")["count"] == 4


def test_check_statuses_current_behind_diverged_broken(tmp_path):
    s = filled(tmp_path)
    p = pathlib.Path(X.write(s, "den", tmp_path / "wt", ".release/events.jsonl")["path"])
    assert X.check(s, "den", p)["status"] == "current"
    s.append(ev(f="F9"))
    c = X.check(s, "den", p); assert c["status"] == "behind" and c["export_count"] == 3 and c["store_count"] == 4
    lines = p.read_text().splitlines(); row = json.loads(lines[1]); row["body"] = row["body"].replace("F1", "FX"); lines[1] = json.dumps(row, sort_keys=True)
    p.write_text("\n".join(lines) + "\n")
    assert X.check(s, "den", p)["status"] == "broken" and X.check(s, "den", p)["broken_at"] == 2
    other = E.FileStore(tmp_path / "o2"); other.append(ev(f="OTHER"))
    q = tmp_path / "e2.jsonl"; q.write_text(X.render(other.read("den")))
    assert X.check(s, "den", q)["status"] == "diverged"
    assert X.check(s, "den", tmp_path / "missing.jsonl")["status"] == "missing"


def test_verify_text_detects_chain_and_secret_like_values(tmp_path):
    s = filled(tmp_path)
    ok = X.verify_text(X.render(s.read("den"))); assert ok == {"ok": True, "count": 3, "broken_at": None, "secrets": []}
    bad = E.FileStore(tmp_path / "b"); bad.append(ev(f="F1", data={"note": "token github_pat_" + "a" * 30}))
    v = X.verify_text(X.render(bad.read("den")))
    assert v["ok"] is False and v["secrets"] == ["github_pat"]
    assert X.verify_text("not json\n")["ok"] is False
    assert X.verify_text("")["ok"] is False


def test_write_refuses_to_export_secret_like_content(tmp_path):
    s = E.FileStore(tmp_path / "ev"); s.append(ev(data={"note": "-----BEGIN PRIVATE KEY-----"}))
    with pytest.raises(X.ExportError, match="secret"):
        X.write(s, "den", tmp_path / "wt", ".release/events.jsonl")
    assert not (tmp_path / "wt").exists()


def test_export_path_must_stay_inside_the_worktree(tmp_path):
    s = filled(tmp_path)
    with pytest.raises(X.ExportError, match="relative"):
        X.write(s, "den", tmp_path / "wt", "../escape.jsonl")
    with pytest.raises(X.ExportError, match="relative"):
        X.write(s, "den", tmp_path / "wt", "/abs/x.jsonl")
    with pytest.raises(X.ExportError, match="no events"):
        X.write(E.FileStore(tmp_path / "empty"), "den", tmp_path / "wt", ".release/events.jsonl")


def test_verify_text_rejects_rows_with_unexpected_shape(tmp_path):
    assert X.verify_text('{"seq": 1}\n')["ok"] is False
    assert X.verify_text('[1]\n')["ok"] is False


def test_write_refuses_to_export_a_broken_chain(tmp_path):
    s = filled(tmp_path)
    rows = s.read("den"); rows[1] = {**rows[1], "prev_hash": "0" * 64}
    class Tampered:
        def read(self, repo): return rows
    with pytest.raises(X.ExportError, match="broken"):
        X.write(Tampered(), "den", tmp_path / "out", ".release/events.jsonl")
    assert not (tmp_path / "out/.release/events.jsonl").exists()
