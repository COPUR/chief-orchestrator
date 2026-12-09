"""Unit: agent AAA (identity catalog, RBAC, delegation, redaction, audit hash chain, AAA loader)."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest, yaml
from orchestrator import config as OC
from orchestrator.aaa import settings as S, identity as I, authz as Z, redact as R, audit as A

FAKE_PAT = "github" + "_pat_11ABCDEFG0123456789_" + "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOP"  # fake
FAKE_GHO = "gho_" + "Z" * 36
FAKE_JWT = ".".join(["eyJ" + "hbGciOiJQUzI1NiJ9", "eyJ" + "zdWIiOiJhbGkiLCJleHAiOjF9", "c2lnbmF0dXJl" + "LXNpZ25hdHVyZS1zaWc"])  # fake, built at runtime
FAKE_SLACK = "xo" + "xb-123456789012-123456789012-" + "abcdefghijklmnop"  # fake
FAKE_GLPAT = "gl" + "pat-abcdefghij1234567890"  # fake
SECRETS = [FAKE_PAT, FAKE_GHO, FAKE_JWT, FAKE_SLACK, FAKE_GLPAT]


@pytest.fixture()
def cat():
    return I.catalog(OC.load(env={}), S.load(env={}))


# ---------- AAA single loader ----------
def test_loader_defaults_are_safe():
    c = S.load(env={})
    assert c["identity"]["access_token_lifespan_seconds"] == 300 and c["identity"]["refresh_tokens"] is False
    assert c["identity"]["token_endpoint_auth"] == "private_key_jwt" and c["identity"]["realm"] == "agents"
    assert c["audit"]["store"] == "pg" and c["audit"]["database"] == "iam_audit" and c["audit"]["schema"] == "iam_audit"
    assert c["audit"]["writer_role"] == "iam_audit_writer" and c["audit"]["retention_days"] >= 365
    assert c["enforce"] is True and c["audit"]["fail_closed"] is True


def test_loader_env_overrides(tmp_path):
    c = S.load(env={"AAA_AUDIT_STORE": "file", "AAA_AUDIT_FILE": str(tmp_path / "a.jsonl"), "AAA_RETENTION_DAYS": "30",
                    "AAA_AUDIT_SCHEMA": "iam_audit_t1", "AAA_ENFORCE": "0", "AAA_ISSUER": "https://kc.example/realms/agents",
                    "AAA_TOKEN_LIFESPAN_SECONDS": "120"})
    assert c["audit"]["store"] == "file" and c["audit"]["file_path"] == str(tmp_path / "a.jsonl")
    assert c["audit"]["retention_days"] == 30 and c["audit"]["schema"] == "iam_audit_t1" and c["enforce"] is False
    assert c["identity"]["issuer"] == "https://kc.example/realms/agents" and c["identity"]["access_token_lifespan_seconds"] == 120


@pytest.mark.parametrize("env,msg", [
    ({"AAA_TOKEN_LIFESPAN_SECONDS": "301"}, "access_token_lifespan_seconds"),
    ({"AAA_TOKEN_LIFESPAN_SECONDS": "0"}, "access_token_lifespan_seconds"),
    ({"AAA_RETENTION_DAYS": "0"}, "retention_days"),
    ({"AAA_AUDIT_STORE": "sqlite"}, "audit.store"),
    ({"AAA_AUDIT_SCHEMA": "x;drop"}, "audit.schema"),
    ({"AAA_AUDIT_WRITER_ROLE": "kaneo"}, "superuser"),
    ({"AAA_ISSUER": "ftp://x"}, "issuer"),
    ({"AAA_RETENTION_DAYS": "abc"}, "AAA_RETENTION_DAYS"),
])
def test_loader_rejects_bad_values(env, msg):
    with pytest.raises(S.AaaConfigError, match=msg):
        S.load(env=env)


def test_loader_rejects_refresh_tokens_and_other_auth(tmp_path):
    p = tmp_path / "a.yaml"
    p.write_text(yaml.safe_dump({"identity": {"refresh_tokens": True}}))
    with pytest.raises(S.AaaConfigError, match="refresh_tokens"):
        S.load(path=p, env={})
    p.write_text(yaml.safe_dump({"identity": {"token_endpoint_auth": "client_secret_basic"}}))
    with pytest.raises(S.AaaConfigError, match="private_key_jwt"):
        S.load(path=p, env={})
    p.write_text(yaml.safe_dump({"nope": 1}))
    with pytest.raises(S.AaaConfigError, match="unknown"):
        S.load(path=p, env={})


def test_loader_cfg_is_cached_and_reloadable():
    a = S.cfg(); assert S.cfg() is a
    assert S.cfg(reload=True) is not a


# ---------- identity catalog ----------
def test_catalog_has_one_identity_per_agent_worker_ci_and_dashboard(cat):
    for slug in ("den", "con", "opf", "msf", "lend", "cbdc", "plt"):
        for cid in (f"agent-{slug}", f"agent-{slug}-dev", f"agent-{slug}-reviewer", f"worker-{slug}", f"ci-{slug}"):
            assert cid in cat, cid
    for a in ("business", "data", "application", "technology"):
        assert f"agent-bdat-{a}" in cat
    assert "release-dashboard-svc" in cat
    assert {i.actor_type for i in cat.values()} == {"agent", "worker", "ci", "service"}


def test_least_privilege_roles(cat):
    assert cat["agent-den"].roles == frozenset({"repo:daily-ev-news-agent:write", "queue:chief-den:submit",
                                                "release:den:plan", "credential:chief.den.github-pat:read"})
    assert cat["worker-den"].roles == frozenset({"queue:chief-den:consume", "repo:daily-ev-news-agent:read",
                                                 "credential:chief.den.github-pat:read"})
    assert cat["ci-con"].roles == frozenset({"repo:ev_pnc_consent_decision:read", "checks:ev_pnc_consent_decision:write"})
    assert cat["agent-cbdc-reviewer"].roles == frozenset({"repo:enterprise-loan-management-system:review"})
    assert cat["agent-bdat-data"].roles == frozenset({"repo:*:read", "repo:*:review"})
    assert cat["release-dashboard-svc"].roles == frozenset({"release:*:read"})
    assert cat["agent-con"].credential_service == "chief.con.github-pat"


def test_no_identity_has_wildcard_write(cat):
    for i in cat.values():
        for r in i.roles:
            k, t, a = Z.parse_role(r)
            assert not (t == "*" and a not in Z.WILDCARD_OK), (i.client_id, r)


def test_parse_role_rejects_garbage():
    for bad in ("repo", "repo:x", "Repo:x:write", "repo::write", "repo:x:WRITE", "repo:x y:write"):
        with pytest.raises(ValueError):
            Z.parse_role(bad)
    with pytest.raises(ValueError, match="wildcard"):
        I.Identity("x", "agent", frozenset({"repo:*:write"}))


def test_identity_context_and_header_roundtrip(cat):
    assert I.current() is None
    d = I.delegated(cat["agent-den"], "ali", "jti-1")
    with I.acting_as(d):
        assert I.current() is d
        h = I.to_header(I.current())
    assert I.current() is None
    back = I.from_header(h, cat)
    assert back.client_id == "agent-den" and back.on_behalf_of == "ali" and back.roles == cat["agent-den"].roles
    assert back.credential_id == "jti-1"
    with pytest.raises(I.UnknownIdentity):
        I.from_header(json.dumps({"client_id": "agent-evil"}), cat)
    with pytest.raises(I.UnknownIdentity):
        I.from_header("not json", cat)
    with pytest.raises(I.UnknownIdentity):
        I.from_header(None, cat)


def test_header_cannot_smuggle_roles(cat):
    h = json.dumps({"client_id": "agent-bdat-data", "roles": ["repo:daily-ev-news-agent:write"]})
    assert I.from_header(h, cat).roles == cat["agent-bdat-data"].roles


# ---------- RBAC ----------
@pytest.mark.parametrize("cid,action,res,ok", [
    ("agent-den", "write", "repo:daily-ev-news-agent", True),
    ("agent-den", "read", "repo:daily-ev-news-agent", True),
    ("agent-den", "write", "repo:masrufi_framework", False),       # other chief's repo
    ("agent-den", "plan", "release:den", True),
    ("agent-den", "plan", "release:con", False),
    ("agent-den", "approve", "release:den", False),                # human-only
    ("agent-den-dev", "plan", "release:den", False),
    ("agent-den-reviewer", "write", "repo:daily-ev-news-agent", False),
    ("agent-den-reviewer", "review", "repo:daily-ev-news-agent", True),
    ("worker-den", "consume", "queue:chief-den", True),
    ("worker-den", "consume", "queue:chief-con", False),
    ("worker-den", "write", "repo:daily-ev-news-agent", False),
    ("ci-den", "write", "checks:daily-ev-news-agent", True),
    ("ci-den", "write", "repo:daily-ev-news-agent", False),
    ("agent-bdat-data", "read", "repo:anything", True),
    ("agent-bdat-data", "write", "repo:daily-ev-news-agent", False),
    ("release-dashboard-svc", "read", "release:den", True),
    ("release-dashboard-svc", "plan", "release:den", False),
    ("agent-con", "read", "credential:chief.den.github-pat", False),
])
def test_rbac_matrix(cat, cid, action, res, ok):
    d = Z.decide(cat[cid], action, res)
    assert d.allowed is ok and (d.role if ok else d.role is None)
    assert d.reason


def test_rbac_denies_none_identity_and_bad_resource(cat):
    assert Z.decide(None, "read", "repo:x").allowed is False
    assert "no identity" in Z.decide(None, "read", "repo:x").reason
    with pytest.raises(ValueError):
        Z.decide(cat["agent-den"], "read", "repo")


def test_require_records_and_raises(tmp_path, cat):
    st = A.FileStore(tmp_path / "a.jsonl")
    Z.require(cat["agent-den"], "write", "repo:daily-ev-news-agent", store=st, source="temporal", trace_id="t1")
    with pytest.raises(Z.Denied):
        Z.require(cat["agent-den"], "write", "repo:masrufi_framework", store=st, source="temporal")
    rows = [json.loads(r["body"]) for r in st.rows()]
    assert [r["decision"] for r in rows] == ["allow", "deny"] and rows[0]["trace_id"] == "t1"
    assert rows[1]["action"] == "authz.write" and rows[1]["resource"] == "repo:masrufi_framework"


def test_require_not_enforced_logs_deny_but_does_not_raise(tmp_path, cat):
    st = A.FileStore(tmp_path / "a.jsonl")
    Z.require(cat["agent-den"], "write", "repo:other", store=st, enforce=False)
    assert json.loads(st.rows()[0]["body"])["reason"].startswith("not enforced:")


def test_require_fails_closed_when_audit_store_breaks(cat):
    class Broken:
        def append(self, e): raise A.AuditError("down")
    with pytest.raises(Z.Denied, match="audit unavailable"):
        Z.require(cat["agent-den"], "write", "repo:daily-ev-news-agent", store=Broken())
    Z.require(cat["agent-den"], "write", "repo:daily-ev-news-agent", store=Broken(), fail_closed=False)


# ---------- delegation (RFC 8693) ----------
def _claims(**kw):
    c = {"iss": "http://127.0.0.1:8080/realms/agents", "sub": "ali", "azp": "agent-den", "act": {"sub": "agent-den"},
         "iat": 1000, "exp": 1300, "jti": "j-1"}
    c.update(kw); return c


def test_delegation_ok(cat):
    d = I.verify_delegation(_claims(), cat, expected_agent="agent-den", human="ali",
                            issuer="http://127.0.0.1:8080/realms/agents", max_lifespan=300)
    assert d.on_behalf_of == "ali" and d.client_id == "agent-den" and d.credential_id == "j-1"


@pytest.mark.parametrize("kw,msg", [
    ({"sub": "mallory"}, "sub"), ({"azp": "agent-con"}, "azp"), ({"act": {"sub": "agent-con"}}, "act"),
    ({"iss": "https://evil/realms/agents"}, "iss"), ({"exp": 2000}, "lifespan"), ({"act": "agent-den"}, "act"),
    ({"azp": "agent-ghost", "act": {"sub": "agent-ghost"}}, "unknown"),
])
def test_delegation_rejects(cat, kw, msg):
    with pytest.raises(I.DelegationError, match=msg):
        I.verify_delegation(_claims(**kw), cat, expected_agent="agent-ghost" if msg == "unknown" else "agent-den", human="ali",
                            issuer="http://127.0.0.1:8080/realms/agents", max_lifespan=300)


def test_delegation_without_act_uses_azp_as_actor(cat):
    c = _claims(); c.pop("act")
    assert I.verify_delegation(c, cat, expected_agent="agent-den", human="ali",
                               issuer=c["iss"], max_lifespan=300).client_id == "agent-den"


# ---------- redaction ----------
@pytest.mark.parametrize("secret", SECRETS)
def test_redact_strings(secret):
    out = R.redact(f"x {secret} y")
    assert secret not in out and "***MASKED***" in out


def test_redact_nested_and_key_based():
    m = R.redact_obj({"a": [FAKE_JWT, {"authorization": "anything"}], "client_secret": "s3", "ok": 1, "f": 1.5,
                      "n": None, "b": True})
    s = json.dumps(m)
    assert FAKE_JWT not in s and "s3" not in s and "anything" not in s
    assert m["ok"] == 1 and m["f"] == "1.5" and m["n"] is None and m["b"] is True


# ---------- audit event + chain ----------
def test_fingerprint_is_sha256_and_never_the_value():
    f = A.fingerprint(FAKE_PAT)
    assert f.startswith("sha256:") and len(f) == 71 and FAKE_PAT not in f
    assert A.fingerprint("a") == A.fingerprint("a") != A.fingerprint("b")


def test_build_event_validates_and_redacts():
    e = A.build_event(actor_type="agent", actor_id="agent-den", action="github.pr.create", resource=f"repo:x {FAKE_PAT}",
                      decision="allow", source="github", reason=f"token={FAKE_GHO}", metadata={"h": FAKE_JWT},
                      credential_id="chief.den.github-pat", auth_method="keychain")
    body = A.canonical(e)
    for s in SECRETS:
        assert s not in body
    assert e["ts"].endswith("Z") and len(e["event_id"]) == 36 and e["credential_fingerprint"] is None
    for bad in ({"actor_type": "robot"}, {"decision": "maybe"}, {"source": "smtp"}, {"actor_id": ""},
                {"credential_fingerprint": FAKE_PAT}):
        kw = dict(actor_type="agent", actor_id="a", action="x", resource="r", decision="allow", source="temporal")
        kw.update(bad)
        with pytest.raises(A.AuditError):
            A.build_event(**kw)


def test_metadata_is_capped():
    e = A.build_event(actor_type="agent", actor_id="a", action="x", resource="r", decision="allow", source="temporal",
                      metadata={"big": "x" * 10000}, metadata_max_bytes=256)
    assert e["metadata"] == {"truncated": True}


def test_chain_verify_detects_tamper_reorder_and_anchor(tmp_path):
    st = A.FileStore(tmp_path / "a.jsonl")
    for i in range(4):
        st.append(A.build_event(actor_type="worker", actor_id="worker-den", action=f"a{i}", resource="r",
                                decision="allow", source="temporal"))
    rows = st.rows()
    assert A.verify(rows) == {"ok": True, "count": 4, "head": rows[-1]["row_hash"]}
    t = [dict(r) for r in rows]; t[1]["body"] = t[1]["body"].replace("a1", "aX")
    assert A.verify(t)["ok"] is False and A.verify(t)["broken_at"] == 2
    assert A.verify([rows[0], rows[2], rows[1], rows[3]])["ok"] is False
    assert A.verify(rows[2:])["ok"] is False
    assert A.verify(rows[2:], anchor=rows[1]["row_hash"])["ok"] is True
    assert A.verify([]) == {"ok": True, "count": 0, "head": ""}


def test_file_store_rejects_edits_via_api(tmp_path):
    st = A.FileStore(tmp_path / "a.jsonl")
    assert not hasattr(st, "update") and not hasattr(st, "delete")


def test_record_uses_context_identity(tmp_path, cat):
    st = A.FileStore(tmp_path / "a.jsonl")
    with I.acting_as(I.delegated(cat["agent-den"], "ali", "jti-9")):
        A.record(action="x.y", resource="repo:daily-ev-news-agent", decision="allow", source="temporal", store=st)
    e = json.loads(st.rows()[0]["body"])
    assert e["actor_id"] == "agent-den" and e["actor_type"] == "agent" and e["on_behalf_of"] == "ali"
    assert e["credential_id"] == "jti-9" and e["credential_fingerprint"] == A.fingerprint("jti-9")
    with pytest.raises(A.AuditError, match="no actor"):
        A.record(action="x", resource="r", decision="allow", source="temporal", store=st)


def test_store_factory(tmp_path):
    c = S.load(env={"AAA_AUDIT_STORE": "file", "AAA_AUDIT_FILE": str(tmp_path / "f.jsonl")})
    assert isinstance(A.store(c), A.FileStore)
    assert isinstance(A.store(S.load(env={"AAA_AUDIT_STORE": "pg"})), A.PgStore)
