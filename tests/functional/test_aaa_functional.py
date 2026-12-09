"""Functional: AAA ingestion paths end-to-end on a file audit store (keychain wrapper, GitHub before/after,
Keycloak events, dashboard RBAC), CLI (verify, catalog, realm, pat-spec) and redaction across DB + logs."""
import io, json, logging, os, pathlib, stat, subprocess, sys
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest
from orchestrator import config as OC
from orchestrator.aaa import settings as S, identity as I, audit as A, credentials as K, ghaudit as G
from orchestrator.aaa import keycloak_ingest as KI, dashboard as D, cli as CLI, authz as Z

FAKE_PAT = "github" + "_pat_11ABCDEFG0123456789_" + "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOP"  # fake
FAKE_JWT = ".".join(["eyJ" + "hbGciOiJQUzI1NiJ9", "eyJ" + "zdWIiOiJhbGkiLCJleHAiOjF9", "c2lnbmF0dXJl" + "LXNpZ25hdHVyZS1zaWc"])  # fake, built at runtime


@pytest.fixture()
def cat():
    return I.catalog(OC.load(env={}), S.load(env={}))


@pytest.fixture()
def st(tmp_path):
    return A.FileStore(tmp_path / "audit.jsonl")


def bodies(st):
    return [json.loads(r["body"]) for r in st.rows()]


def fake_security(tmp_path, secret, rc=0):
    b = tmp_path / "bin"; b.mkdir(exist_ok=True)
    s = b / "security"
    s.write_text(f"#!/bin/sh\n[ \"$1\" = find-generic-password ] || exit 9\n"
                 f"if [ {rc} -ne 0 ]; then echo 'security: SecKeychainSearchCopyNext: not found {FAKE_PAT}' >&2; exit {rc}; fi\n"
                 f"printf '%s\\n' '{secret}'\n")
    s.chmod(s.stat().st_mode | stat.S_IEXEC)
    return str(b / "security")


def test_keychain_wrapper_returns_secret_and_logs_only_fingerprint(tmp_path, st, cat, caplog):
    caplog.set_level(logging.DEBUG)
    sec = fake_security(tmp_path, FAKE_PAT)
    v = K.get_secret("chief.den.github-pat", identity=cat["worker-den"], store=st, security_bin=sec)
    assert v == FAKE_PAT
    first, e = bodies(st)[0], bodies(st)[-1]
    assert first["action"] == "authz.read" and first["decision"] == "allow" and first["resource"] == "credential:chief.den.github-pat"
    assert e["source"] == "keychain" and e["action"] == "credential.read" and e["decision"] == "allow"
    assert e["credential_id"] == "chief.den.github-pat" and e["credential_fingerprint"] == A.fingerprint("chief.den.github-pat")
    assert e["actor_id"] == "worker-den" and e["auth_method"] == "keychain"
    assert FAKE_PAT not in (tmp_path / "audit.jsonl").read_text() and FAKE_PAT not in caplog.text


def test_keychain_wrapper_denies_unauthorised_identity_without_reading(tmp_path, st, cat):
    marker = tmp_path / "called"
    b = tmp_path / "bin"; b.mkdir(); s = b / "security"
    s.write_text(f"#!/bin/sh\ntouch {marker}\necho x\n"); s.chmod(0o755)
    with pytest.raises(Z.Denied):
        K.get_secret("chief.den.github-pat", identity=cat["agent-con"], store=st, security_bin=str(s))
    assert not marker.exists()
    assert [e["decision"] for e in bodies(st)] == ["deny"]


def test_keychain_wrapper_missing_item_is_logged_masked(tmp_path, st, cat):
    sec = fake_security(tmp_path, "unused", rc=44)
    with pytest.raises(K.CredentialError) as ex:
        K.get_secret("chief.den.github-pat", identity=cat["worker-den"], store=st, security_bin=sec)
    assert FAKE_PAT not in str(ex.value)
    e = bodies(st)[-1]
    assert e["decision"] == "allow" and e["reason"].startswith("error:") and FAKE_PAT not in json.dumps(e)


def test_keychain_cli_prints_secret_for_wrapper_use(tmp_path, cat, monkeypatch, capsys):
    sec = fake_security(tmp_path, FAKE_PAT)
    monkeypatch.setenv("AAA_AUDIT_STORE", "file"); monkeypatch.setenv("AAA_AUDIT_FILE", str(tmp_path / "c.jsonl"))
    monkeypatch.setenv("AAA_SECURITY_BIN", sec)
    S.cfg(reload=True)
    assert CLI.main(["secret", "--as", "worker-den", "--service", "chief.den.github-pat"]) == 0
    assert capsys.readouterr().out.strip() == FAKE_PAT
    assert FAKE_PAT not in (tmp_path / "c.jsonl").read_text()
    assert CLI.main(["secret", "--as", "agent-con", "--service", "chief.den.github-pat"]) == 3
    assert CLI.main(["secret", "--as", "agent-ghost", "--service", "chief.den.github-pat"]) == 2


def test_github_call_logged_before_and_after(st, cat):
    out = G.audited(cat["agent-den"], "write", "COPUR/daily-ev-news-agent", "pr.create",
                    lambda: {"number": 7}, store=st, trace_id="tr-1")
    assert out == {"number": 7}
    ev = bodies(st)
    assert [e["action"] for e in ev] == ["authz.write", "github.pr.create.attempt", "github.pr.create.result"]
    assert ev[2]["reason"] == "ok" and all(e["trace_id"] == "tr-1" for e in ev) and ev[1]["source"] == "github"


def test_github_call_failure_logged_masked_and_reraised(st, cat):
    def boom():
        raise RuntimeError(f"HTTP 401 Bad credentials Authorization: Bearer {FAKE_PAT}")
    with pytest.raises(RuntimeError):
        G.audited(cat["agent-den"], "write", "COPUR/daily-ev-news-agent", "pr.merge", boom, store=st)
    last = bodies(st)[-1]
    assert last["action"] == "github.pr.merge.result" and last["reason"].startswith("error:")
    assert FAKE_PAT not in json.dumps(bodies(st))


def test_github_call_denied_never_executes(st, cat):
    called = []
    with pytest.raises(Z.Denied):
        G.audited(cat["agent-den"], "write", "COPUR/MasruFi_Framework", "push", lambda: called.append(1), store=st)
    assert called == [] and [e["decision"] for e in bodies(st)] == ["deny"]


USER_EVENTS = [
    {"id": "u1", "time": 1765260000123, "type": "CLIENT_LOGIN", "realmId": "agents", "clientId": "agent-den",
     "userId": "sa-1", "ipAddress": "172.18.0.1", "details": {"grant_type": "client_credentials",
     "client_auth_method": "client-jwt", "token_id": "tok-123", "refresh_token": FAKE_JWT}},
    {"id": "u2", "time": 1765260001000, "type": "CLIENT_LOGIN_ERROR", "realmId": "agents", "clientId": "agent-ghost",
     "ipAddress": "172.18.0.1", "error": "invalid_client", "details": {"assertion": FAKE_JWT}},
    {"id": "u3", "time": 1765260002000, "type": "TOKEN_EXCHANGE", "realmId": "agents", "clientId": "agent-den",
     "userId": "ali", "ipAddress": "172.18.0.1", "details": {"subject_token_client_id": "release-dashboard"}},
]
ADMIN_EVENTS = [
    {"id": "a1", "time": 1765260003000, "operationType": "UPDATE", "resourceType": "CLIENT", "realmId": "agents",
     "resourcePath": "clients/abc", "authDetails": {"clientId": "admin-cli", "userId": "admin-1", "ipAddress": "10.0.0.2"},
     "representation": json.dumps({"secret": "s3cr3t-value-123"})},
]


def test_keycloak_events_map_to_audit_rows():
    rows = [KI.map_user_event(e) for e in USER_EVENTS] + [KI.map_admin_event(e) for e in ADMIN_EVENTS]
    assert [r["decision"] for r in rows] == ["allow", "deny", "allow", "allow"]
    assert rows[0]["actor_id"] == "agent-den" and rows[0]["auth_method"] == "client-jwt"
    assert rows[0]["credential_fingerprint"] == A.fingerprint("tok-123") and rows[0]["ts"] == "2025-12-09T06:00:00.123000Z"
    assert rows[1]["reason"] == "invalid_client" and rows[2]["on_behalf_of"] == "ali" and rows[2]["actor_type"] == "agent"
    assert rows[3]["actor_type"] == "human" and rows[3]["action"] == "keycloak.admin.update" and rows[3]["resource"] == "keycloak:agents/clients/abc"
    s = json.dumps(rows)
    assert FAKE_JWT not in s and "s3cr3t-value-123" not in s and "tok-123" not in s


def test_keycloak_poller_ingests_since_cursor(st, tmp_path):
    seen = []

    def http(url, headers):
        seen.append((url, headers))
        return USER_EVENTS if "/events?" in url else ADMIN_EVENTS
    n, cur = KI.poll("http://127.0.0.1:8080", "agents", lambda: FAKE_JWT, since_ms=1765259999000, store=st, http=http)
    assert n == 4 and cur == 1765260003000
    assert "dateFrom=" in seen[0][0] and seen[0][1]["Authorization"] == f"Bearer {FAKE_JWT}"
    n2, _ = KI.poll("http://127.0.0.1:8080", "agents", lambda: FAKE_JWT, since_ms=cur, store=st, http=http)
    assert n2 == 0
    assert FAKE_JWT not in (tmp_path / "audit.jsonl").read_text()


def test_dashboard_rbac_decisions_logged(st):
    D.record_decision(user="ali", roles=["release-manager"], action="release.approve", resource="release:den",
                      allowed=True, reason="role release-manager", client_ip="127.0.0.1", store=st)
    D.record_decision(user="viewer1", roles=["viewer"], action="release.approve", resource="release:den",
                      allowed=False, reason="missing release-manager", client_ip="127.0.0.1", store=st)
    ev = bodies(st)
    assert [e["decision"] for e in ev] == ["allow", "deny"] and ev[0]["actor_type"] == "human" and ev[0]["source"] == "dashboard"
    assert ev[1]["metadata"] == {"roles": ["viewer"]}


def test_cli_verify_catalog_realm_patspec(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AAA_AUDIT_STORE", "file"); monkeypatch.setenv("AAA_AUDIT_FILE", str(tmp_path / "v.jsonl"))
    S.cfg(reload=True)
    st = A.FileStore(tmp_path / "v.jsonl")
    for i in range(3):
        st.append(A.build_event(actor_type="ci", actor_id="ci-den", action=f"x{i}", resource="r", decision="allow", source="github"))
    assert CLI.main(["verify"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 3
    lines = (tmp_path / "v.jsonl").read_text().splitlines()
    d = json.loads(lines[1]); d["body"] = d["body"].replace("x1", "x9"); lines[1] = json.dumps(d)
    (tmp_path / "v.jsonl").write_text("\n".join(lines) + "\n")
    assert CLI.main(["verify"]) == 1
    capsys.readouterr()
    assert CLI.main(["catalog"]) == 0
    cat = json.loads(capsys.readouterr().out)
    assert cat["agent-den"]["roles"] and cat["agent-den"]["actor_type"] == "agent"
    assert CLI.main(["realm"]) == 0
    realm = json.loads(capsys.readouterr().out)
    assert realm["realm"] == "agents"
    assert CLI.main(["pat-spec"]) == 0
    md = capsys.readouterr().out
    assert "chief.con.github-pat" in md and "COPUR/EV_PnC_Consent_decision" in md and "Contents: Read and write" in md


def test_generated_realm_is_least_privilege_and_secretless():
    realm = CLI.build_realm(I.catalog(OC.load(env={}), S.load(env={})), S.load(env={}))
    s = json.dumps(realm)
    assert realm["accessTokenLifespan"] == 300 and realm["eventsEnabled"] and realm["adminEventsEnabled"]
    assert realm["adminEventsDetailsEnabled"] is False
    assert "secret" not in s.lower().replace("client_secret", "") or '"secret":' not in s
    clients = {c["clientId"]: c for c in realm["clients"]}
    for cid, c in clients.items():
        assert c["publicClient"] is False and c["serviceAccountsEnabled"] is True and c["standardFlowEnabled"] is False
        assert c["directAccessGrantsEnabled"] is False and c["clientAuthenticatorType"] == "client-jwt"
        a = c["attributes"]
        assert a["access.token.lifespan"] == "300" and a["client_credentials.use_refresh_token"] == "false"
        assert a["use.refresh.tokens"] == "false" and a["jwks.url"] == "${CBDC_AGENTS_JWKS_BASE_URL}/" + cid + ".jwks.json"
        assert a["token.endpoint.auth.signing.alg"] == "PS256" and "secret" not in c
        assert not any("secret" in k for k in a), a
        assert a.get("standard.token.exchange.enabled", "false") == ("true" if cid in {f"agent-{x}" for x in
               ("den", "con", "opf", "msf", "lend", "cbdc", "plt")} else "false")
    users = {u["serviceAccountClientId"]: u for u in realm["users"]}
    assert set(users) == set(clients)
    assert set(users["agent-den"]["realmRoles"]) == {"repo:daily-ev-news-agent:write", "queue:chief-den:submit",
                                                    "release:den:plan", "credential:chief.den.github-pat:read"}
    assert {r["name"] for r in realm["roles"]["realm"]} >= set(users["agent-den"]["realmRoles"])
    assert "TOKEN_EXCHANGE" in realm["enabledEventTypes"] and "CLIENT_LOGIN_ERROR" in realm["enabledEventTypes"]
    assert CLI.build_realm(I.catalog(OC.load(env={}), S.load(env={})), S.load(env={})) == realm  # deterministic


def test_redaction_end_to_end_db_and_logs(st, cat, caplog, capsys, tmp_path):
    caplog.set_level(logging.DEBUG)
    G_ = G.audited
    with pytest.raises(RuntimeError):
        G_(cat["agent-den"], "write", "COPUR/daily-ev-news-agent", "push",
           lambda: (_ for _ in ()).throw(RuntimeError(f"token={FAKE_PAT} jwt {FAKE_JWT}")), store=st)
    D.record_decision(user="ali", roles=[FAKE_JWT], action=f"x {FAKE_PAT}", resource="release:den", allowed=True,
                      reason=FAKE_JWT, client_ip="127.0.0.1", store=st)
    raw = (tmp_path / "audit.jsonl").read_text() + caplog.text + "".join(capsys.readouterr())
    assert FAKE_PAT not in raw and FAKE_JWT not in raw
    assert A.verify(st.rows())["ok"]


# ---------- wiring into the existing orchestrator seams ----------
def test_decisions_seam_forwards_rbac_and_planner_actions_to_audit(st):
    from orchestrator import decisions as DS
    from orchestrator.aaa import wiring as W
    DS.clear_audit()
    try:
        W.install_decisions(store=st)
        W.install_decisions(store=st)            # idempotent
        assert DS.decide({"user": "ali", "role": "release-manager", "via": "gui"}, "plan", "den") is True
        assert DS.decide({"user": "v1", "role": "viewer"}, "plan", "den") is False
        DS._emit("action", {"user": "ali", "role": "release-manager"}, "plan", "den", "error",
                 {"error": f"boom token={FAKE_PAT}"})
    finally:
        DS.clear_audit()
    ev = bodies(st)
    assert [(e["actor_id"], e["action"], e["decision"]) for e in ev] == [
        ("ali", "dashboard.authz.plan", "allow"), ("v1", "dashboard.authz.plan", "deny"), ("ali", "dashboard.action.plan", "allow")]
    assert ev[0]["resource"] == "release:den" and ev[0]["metadata"]["role"] == "release-manager" and ev[2]["reason"] == "error"
    assert FAKE_PAT not in json.dumps(ev)


def test_worker_interceptors_check_worker_identity(st, monkeypatch):
    from orchestrator.aaa import wiring as W, temporal as T
    its = W.worker_interceptors("chief-den", store=st)
    assert len(its) == 1 and isinstance(its[0], T.AaaWorkerInterceptor)
    assert its[0].queue_repo["chief-den"] == "daily-ev-news-agent" and its[0].policy["dispatch"] == ("write", "repo")
    assert its[0].enforce is False                     # audit mode until agent tokens are verified (see ADR)
    e = bodies(st)[0]
    assert e["actor_id"] == "worker-den" and e["action"] == "authz.consume" and e["decision"] == "allow"
    W.worker_interceptors("it-unmapped", store=st)          # audit mode: logged, not raised
    assert bodies(st)[-1]["decision"] == "deny" and bodies(st)[-1]["reason"].startswith("not enforced:")
    monkeypatch.setenv("AAA_TEMPORAL_ENFORCE", "1"); S.cfg(reload=True)
    try:
        assert W.worker_interceptors("chief-den", store=st)[0].enforce is True
        with pytest.raises(Z.Denied):
            W.worker_interceptors("chief-unknown", store=st)
    finally:
        monkeypatch.delenv("AAA_TEMPORAL_ENFORCE"); S.cfg(reload=True)


def test_realm_placeholder_mode_for_elms_realm_as_code(capsys):
    r = CLI.build_realm(I.catalog(OC.load(env={}), S.load(env={})), S.load(env={}), placeholders=True)
    assert r["realm"] == "${CBDC_AGENTS_REALM}" and r["accessTokenLifespan"] == "${CBDC_AGENTS_ACCESS_TOKEN_LIFESPAN}"
    assert r["eventsExpiration"] == "${CBDC_AGENTS_EVENTS_EXPIRATION}"
    assert all(c["attributes"]["access.token.lifespan"] == "${CBDC_AGENTS_ACCESS_TOKEN_LIFESPAN}" for c in r["clients"])
    assert CLI.main(["realm", "--placeholders"]) == 0
    assert json.loads(capsys.readouterr().out) == r


def test_public_safe_realm_never_names_private_repositories(capsys):
    c = S.load(env={})
    assert "COPUR/daily-ev-news-agent" in c["private_repos"]
    full = CLI.build_realm(I.catalog(OC.load(env={}), c), c, placeholders=True)
    safe = CLI.build_realm(I.catalog(OC.load(env={}), c), c, placeholders=True, public_safe=True)
    s = json.dumps(safe)
    for full_name in c["private_repos"]:
        name = full_name.split("/", 1)[1].lower()
        assert name in json.dumps(full) and name not in s
    ids = {x["clientId"] for x in safe["clients"]}
    assert "agent-con" in ids and "agent-den" not in ids and "worker-lend" not in ids and "agent-bdat-data" in ids
    assert CLI.main(["realm", "--placeholders", "--public-safe"]) == 0
    assert json.loads(capsys.readouterr().out) == safe
