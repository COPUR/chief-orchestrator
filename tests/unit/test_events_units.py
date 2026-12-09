"""Unit: append-only, hash-chained feature events and the MVP featureset projection."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import events as E


def ev(t, f=None, v=None, mvp="MVP-1", commit="c1", tests=("T1",), paths=("a.ts",), **kw):
    return E.make_event(t, "den", feature=f, version=v, actor="chief-den", commit=commit, pr=1, mvp=mvp,
                        tests=list(tests), paths=list(paths), ts="2026-12-06T05:05:35Z", **kw)


def test_make_event_validates_type_and_required_fields():
    e = ev("FeatureAdded", "F1", 1)
    assert e["type"] == "FeatureAdded" and e["feature"] == "F1" and e["tests"] == ["T1"]
    with pytest.raises(E.EventError, match="type"):
        ev("Nope", "F1", 1)
    with pytest.raises(E.EventError, match="feature"):
        ev("FeatureChanged", None, 2)
    with pytest.raises(E.EventError, match="version"):
        ev("FeatureAdded", "F1", 0)
    with pytest.raises(E.EventError, match="package"):
        E.make_event("PackageBuilt", "den", actor="x", data={})
    assert E.make_event("PackageBuilt", "den", actor="x", data={"package_id": "den-1.0.0"})["ts"].endswith("Z")
    with pytest.raises(E.EventError, match="actor"):
        E.make_event("AuditAction", "den", actor="", data={})


def test_canonical_is_stable_and_hash_chains():
    a = ev("FeatureAdded", "F1", 1)
    assert E.canonical(a) == E.canonical(json.loads(E.canonical(a)))
    h1 = E.chain_hash("", E.canonical(a)); h2 = E.chain_hash(h1, E.canonical(a))
    assert len(h1) == 64 and h1 != h2


def test_filestore_appends_reads_and_verifies_chain(tmp_path):
    s = E.FileStore(tmp_path)
    r1 = s.append(ev("FeatureAdded", "F1", 1)); r2 = s.append(ev("FeatureChanged", "F1", 2, mvp="MVP-2", commit="c2"))
    assert (r1["seq"], r2["seq"]) == (1, 2)
    rows = s.read("den")
    assert [r["event"]["type"] for r in rows] == ["FeatureAdded", "FeatureChanged"]
    assert E.verify_chain(rows) == {"ok": True, "broken_at": None, "count": 2}
    assert s.repos() == ["den"] and s.read("other") == []


def test_tampering_is_detected(tmp_path):
    s = E.FileStore(tmp_path)
    s.append(ev("FeatureAdded", "F1", 1)); s.append(ev("FeatureAdded", "F2", 1))
    p = tmp_path / "den.jsonl"; lines = p.read_text().splitlines()
    row = json.loads(lines[0]); row["body"] = row["body"].replace("F1", "FX"); lines[0] = json.dumps(row)
    p.write_text("\n".join(lines) + "\n")
    v = E.verify_chain(s.read("den"))
    assert v["ok"] is False and v["broken_at"] == 1


def test_projection_versions_pause_replay_rollback_remove():
    evs = [ev("FeatureAdded", "F1", 1), ev("FeatureAdded", "F2", 1, paths=("b.ts",), tests=("T2",)),
           ev("FeatureChanged", "F1", 2, mvp="MVP-2", commit="c2", tests=("T1", "T1b")),
           ev("FeatureAdded", "F3", 1, mvp="MVP-2", commit="c2", tests=("T3",)),
           ev("FeaturePaused", "F2", 1, mvp="MVP-2"), ev("FeatureReplayed", "F2", 1, mvp="MVP-2"),
           ev("FeaturePaused", "F3", 1, mvp="MVP-2")]
    p = E.project(evs)
    assert p["F1"]["version"] == 2 and p["F1"]["commit"] == "c2" and p["F1"]["tests"] == ["T1", "T1b"]
    assert p["F1"]["first_mvp"] == "MVP-1" and [h["version"] for h in p["F1"]["history"]] == [1, 2]
    assert p["F2"]["paused"] is False and p["F3"]["paused"] is True
    fs1 = E.featureset(evs, "MVP-1"); fs2 = E.featureset(evs, "MVP-2")
    assert sorted(fs1) == ["F1", "F2"] and fs1["F1"]["version"] == 1 and fs1["F1"]["commit"] == "c1"
    assert sorted(fs2) == ["F1", "F2", "F3"]
    rb = ev("FeatureRolledBack", "F1", 1, mvp="MVP-2", commit="c1", data={"from_version": 2})
    p2 = E.project(evs + [rb])
    assert p2["F1"]["version"] == 1 and p2["F1"]["commit"] == "c1" and p2["F1"]["pinned"] is True
    assert p2["F1"]["tests"] == ["T1"]                       # previous version's tests come back
    rm = ev("FeatureRemoved", "F2", 1, mvp="MVP-2")
    assert "F2" not in E.featureset(evs + [rm], "MVP-2") and E.project(evs + [rm])["F2"]["status"] == "removed"


def test_mvp_num_and_store_factory(tmp_path):
    assert E.mvp_num("MVP-12") == 12 and E.mvp_num(None) == 0
    with pytest.raises(E.EventError):
        E.mvp_num("v2")
    s = E.store({"release": {"store": "file", "file_dir": str(tmp_path)}})
    assert isinstance(s, E.FileStore)
    assert isinstance(E.store({"release": {"store": "pg", "pg_container": "x", "pg_db": "d", "pg_user": "u", "schema": "s"}}), E.PgStore)


def test_rolledback_needs_existing_version():
    evs = [ev("FeatureAdded", "F1", 1)]
    with pytest.raises(E.EventError, match="unknown version"):
        E.project(evs + [ev("FeatureRolledBack", "F1", 5, data={"from_version": 1})])


def test_pgstore_sql_is_parameterised(monkeypatch):
    calls = []
    s = E.PgStore({"release": {"pg_container": "pgc", "pg_db": "temporal", "pg_user": "temporal_orch", "schema": "chief_release"}})

    def fake(args, sql, timeout=60):
        calls.append((args, sql)); return "1\x1fh\n"
    monkeypatch.setattr(s, "_psql", fake)
    r = s.append(ev("FeatureAdded", "F'1;drop", 1))
    args, sql = calls[-1]
    assert r == {"seq": 1, "hash": "h"}
    assert "F'1;drop" not in sql and any("F'1;drop" in a for a in args)   # value only as a psql variable
    assert ":'body'" in sql and "pg_advisory_xact_lock" in sql
