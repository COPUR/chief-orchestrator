"""Functional: the Postgres event store (existing server, temporal DB, role temporal_orch) on a throwaway schema."""
import pathlib, subprocess, sys, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import config as C, events as E


@pytest.fixture
def pg():
    c = C.load(env={"CHIEF_RELEASE_SCHEMA": f"chief_release_t{uuid.uuid4().hex[:8]}"})
    s = E.PgStore(c); s.ensure_schema()
    yield s
    s.drop_test_schema()


def ev(f, v, t="FeatureAdded"):
    return E.make_event(t, "den", feature=f, version=v, actor="test", commit="c", pr=1, mvp="MVP-1", tests=["T"], paths=["p"],
                        ts="2026-12-09T05:00:00Z")


def test_append_read_verify_and_idempotent_schema(pg):
    pg.ensure_schema()
    assert pg.append(ev("F'1", 1))["seq"] == 1 and pg.append(ev("F2", 1))["seq"] == 2
    rows = pg.read("den")
    assert [r["event"]["feature"] for r in rows] == ["F'1", "F2"] and E.verify_chain(rows)["ok"]
    assert pg.read("nobody") == [] and pg.repos() == ["den"]


def test_update_and_delete_are_rejected_append_only(pg):
    pg.append(ev("F1", 1))
    for sql in (f"update {pg.schema}.events set body = 'x'", f"delete from {pg.schema}.events"):
        with pytest.raises(E.EventError, match="append-only"):
            pg._psql([], sql)
    assert len(pg.read("den")) == 1


def test_drop_refuses_real_schema():
    s = E.PgStore(C.load(env={}))
    with pytest.raises(E.EventError, match="refuse"):
        s.drop_test_schema()
