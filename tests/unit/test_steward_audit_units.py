"""Unit: steward audit store is append-only and hash-chained; weekly reclaimed bytes come from it."""
import datetime as dt, json, pathlib, sys, types
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator.steward import audit as A


def test_chain_verifies_and_detects_tampering(tmp_path):
    s = A.FileAudit(tmp_path / "a.jsonl")
    for i in range(3):
        s.append(A.build("delete", module="gradle", artifact=f"/x/{i}", size=10, event="pr_closed", rule="pr_closed"))
    rows = s.rows()
    assert A.verify(rows)["ok"] and A.verify(rows)["count"] == 3
    rows[1]["body"] = rows[1]["body"].replace('"size":10', '"size":99')
    assert not A.verify(rows)["ok"]
    rows = s.rows(); rows[2]["prev_hash"] = "x"
    assert A.verify(rows)["reason"] == "prev_hash does not link"


def test_file_store_has_no_update_or_delete_api(tmp_path):
    s = A.FileAudit(tmp_path / "a.jsonl")
    assert not any(hasattr(s, m) for m in ("update", "delete", "remove", "truncate"))


def test_bad_action_rejected_and_secrets_masked():
    with pytest.raises(A.AuditError):
        A.build("explode")
    r = A.build("fail", artifact="token=github_pat_" + "a" * 30, detail={"err": "password=hunter2"})
    assert "github_pat_" not in r["artifact"] and "hunter2" not in json.dumps(r["detail"])


def test_weekly_reclaimed_counts_only_ok_deletes_in_window(tmp_path):
    s = A.FileAudit(tmp_path / "a.jsonl")
    now = dt.datetime(2026, 12, 9, tzinfo=dt.timezone.utc)
    s.append(A.build("delete", size=100, ts="2026-12-08T00:00:00.0Z"))
    s.append(A.build("delete", size=50, ts="2026-11-20T00:00:00.0Z"))
    s.append(A.build("delete", size=7, outcome="failed", ts="2026-12-08T00:00:00.0Z"))
    s.append(A.build("plan", size=1000, ts="2026-12-08T00:00:00.0Z"))
    assert A.weekly_reclaimed(s.rows(), today=now) == 100
    assert A.weekly_reclaimed(s.rows()) >= 0


def test_pg_store_sql_and_append_only_error(tmp_path):
    calls = []
    def run(cmd, sql):
        calls.append((cmd, sql))
        if "insert into" in sql:
            return types.SimpleNamespace(returncode=0, stdout="1\x1f\x1fabc\n", stderr="")
        if "select seq" in sql:
            return types.SimpleNamespace(returncode=0, stdout='1\x1f\x1fabc\x1f{"a":1}\n', stderr="")
        if sql.startswith("update"):
            return types.SimpleNamespace(returncode=1, stdout="", stderr="ERROR: append-only: UPDATE is not allowed")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    p = A.PgAudit("pg", "temporal", "u", "artifact_steward", runner=run)
    p.ensure_schema()
    assert "before update or delete" in calls[-1][1]
    assert p.append(A.build("plan"))["row_hash"] == "abc"
    assert p.rows()[0]["seq"] == 1
    with pytest.raises(A.AuditError, match="append-only"):
        p._psql([], "update artifact_steward.audit set body=''")
    with pytest.raises(A.AuditError):
        A.PgAudit("pg", "d", "u", "bad;name")


def test_store_selection(tmp_path):
    c = {"steward": {"audit_store": "file", "var_dir": str(tmp_path), "schema": "artifact_steward"},
         "release": {"pg_container": "c", "pg_db": "d", "pg_user": "u"}}
    assert isinstance(A.store(c), A.FileAudit)
    c["steward"]["audit_store"] = "pg"
    assert isinstance(A.store(c), A.PgAudit)
