"""Integration: iam_audit store on the REAL Kaneo Postgres (agent-squads-postgres-1).
A throwaway schema is provisioned (provisioning path, superuser) and dropped afterwards; the app path
writes ONLY as iam_audit_writer. Proves append-only (grants + trigger), hash chain, verify and redaction."""
import json, pathlib, subprocess, sys, uuid
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest
from orchestrator.aaa import settings as S, audit as A, provision as P

FAKE_PAT = "github" + "_pat_11ABCDEFG0123456789_" + "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOP"  # fake
FAKE_JWT = ".".join(["eyJ" + "hbGciOiJQUzI1NiJ9", "eyJ" + "zdWIiOiJhbGkiLCJleHAiOjF9", "c2lnbmF0dXJl" + "LXNpZ25hdHVyZS1zaWc"])  # fake, built at runtime


@pytest.fixture()
def pg():
    schema = f"iam_audit_t{uuid.uuid4().hex[:8]}"
    c = S.load(env={"AAA_AUDIT_SCHEMA": schema})
    P.provision(c)
    try:
        yield c, A.PgStore(c)
    finally:
        P.drop_schema(c)


def psql_as(c, user, sql):
    a = c["audit"]
    return subprocess.run(["docker", "exec", "-i", a["container"], "psql", "-X", "-q", "-At", "-U", user, "-d", a["database"]],
                          input=sql, text=True, capture_output=True)


def ev(i, **kw):
    d = dict(actor_type="agent", actor_id="agent-den", action=f"act{i}", resource="repo:daily-ev-news-agent",
             decision="allow", source="temporal")
    d.update(kw); return A.build_event(**d)


def test_append_read_verify_and_redaction(pg):
    c, st = pg
    for i in range(5):
        st.append(ev(i, reason=f"token={FAKE_PAT}", metadata={"jwt": FAKE_JWT}, credential_id="chief.den.github-pat",
                     credential_fingerprint=A.fingerprint("chief.den.github-pat")))
    rows = st.rows()
    assert [r["seq"] for r in rows] == [1, 2, 3, 4, 5]
    v = st.verify()
    assert v["ok"] is True and v["count"] == 5 and v["columns_consistent"] is True
    dump = psql_as(c, c["audit"]["admin_user"], f"select row_to_json(e)::text from {c['audit']['schema']}.events e;").stdout
    assert FAKE_PAT not in dump and FAKE_JWT not in dump and "sha256:" in dump
    typed = psql_as(c, c["audit"]["writer_role"], f"select actor_id, decision, source from {c['audit']['schema']}.events where seq=1;").stdout.strip()
    assert typed == "agent-den|allow|temporal"


def test_writer_cannot_update_delete_truncate(pg):
    c, st = pg
    st.append(ev(1))
    s, w = c["audit"]["schema"], c["audit"]["writer_role"]
    for sql in (f"update {s}.events set reason='x';", f"delete from {s}.events;", f"truncate {s}.events;",
                f"drop table {s}.events;", f"insert into {s}.chain_anchor values (1,'x',0,now());"):
        r = psql_as(c, w, sql)
        assert r.returncode != 0 or "ERROR" in r.stderr, sql
    assert st.verify()["count"] == 1


def test_trigger_blocks_even_the_owner_and_superuser(pg):
    c, st = pg
    st.append(ev(1))
    s, su = c["audit"]["schema"], c["audit"]["admin_user"]
    for sql in (f"update {s}.events set reason='x';", f"delete from {s}.events;", f"truncate {s}.events;"):
        r = psql_as(c, su, sql)
        assert "append-only" in r.stderr, (sql, r.stderr)


def test_forged_chain_insert_is_rejected(pg):
    c, st = pg
    st.append(ev(1))
    s, w = c["audit"]["schema"], c["audit"]["writer_role"]
    body = A.canonical(ev(2))
    sql = (f"insert into {s}.events(event_id, ts, actor_type, actor_id, action, resource, decision, source, metadata, prev_hash, row_hash, body) "
           f"values (gen_random_uuid(), now(), 'agent','x','x','x','allow','temporal','{{}}', 'deadbeef', 'cafe', '{body}');")
    r = psql_as(c, w, sql)
    assert "chain:" in r.stderr
    assert st.verify()["ok"] is True and st.verify()["count"] == 1


def test_superuser_tamper_detected_by_verify(pg):
    c, st = pg
    for i in range(3):
        st.append(ev(i))
    s, su = c["audit"]["schema"], c["audit"]["admin_user"]
    r = psql_as(c, su, f"alter table {s}.events disable trigger user; update {s}.events set body = replace(body, 'act1', 'actX') where seq=2; "
                       f"alter table {s}.events enable trigger user;")
    assert r.returncode == 0, r.stderr
    v = st.verify()
    assert v["ok"] is False and v["broken_at"] == 2


def test_retention_purge_keeps_chain_verifiable(pg):
    c, st = pg
    for i in range(4):
        st.append(ev(i))
    s, su = c["audit"]["schema"], c["audit"]["admin_user"]
    r = psql_as(c, su, f"alter table {s}.events disable trigger user; update {s}.events set ts = ts - interval '500 days' where seq <= 2; "
                       f"alter table {s}.events enable trigger user;")
    assert r.returncode == 0, r.stderr
    assert P.purge(c, retention_days=400) == 2
    v = st.verify()
    assert v["ok"] is True and v["count"] == 2 and v["anchor_seq"] == 2
    st.append(ev(9))
    assert st.verify()["ok"] is True and [r["seq"] for r in st.rows()] == [3, 4, 5]


def test_writer_role_is_not_privileged(pg):
    c, _ = pg
    r = psql_as(c, c["audit"]["admin_user"],
                f"select rolsuper, rolcreatedb, rolcreaterole, rolbypassrls from pg_roles where rolname='{c['audit']['writer_role']}';")
    assert r.stdout.strip() == "f|f|f|f"
