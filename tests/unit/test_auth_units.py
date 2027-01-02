"""Unit: local hashed-credential login, sessions, RBAC and the OIDC (Keycloak) client pieces."""
import pathlib, sys, time, urllib.parse
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import auth as A


def test_password_hash_roundtrip_and_format():
    h = A.hash_password("s3cret-pw", iterations=1000)
    assert h.startswith("pbkdf2_sha256$1000$") and "s3cret-pw" not in h
    assert A.verify_password("s3cret-pw", h) and not A.verify_password("nope", h)
    assert not A.verify_password("x", "garbage")


def test_users_authenticate_returns_role_only():
    u = A.Users({("a" + "li"): {"hash": A.hash_password("pw1", iterations=1000), "role": "release-manager"},
                 "v": {"hash": A.hash_password("pw2", iterations=1000), "role": "viewer"}})
    assert u.authenticate(("a" + "li"), "pw1") == "release-manager" and u.authenticate("v", "pw2") == "viewer"
    assert u.authenticate(("a" + "li"), "bad") is None and u.authenticate("ghost", "pw1") is None
    with pytest.raises(A.AuthError, match="role"):
        A.Users({"x": {"hash": "h", "role": "admin"}})


def test_load_users_from_keychain_json(monkeypatch):
    seen = []
    monkeypatch.setattr(A, "_run", lambda cmd: (seen.append(cmd) or (0, ('{"a' + 'li": {"hash": "h", "role": "viewer"}}'), "")))
    assert A.load_users("svc")[("a" + "li")]["role"] == "viewer" and seen[0][-1] == "-w"
    monkeypatch.setattr(A, "_run", lambda cmd: (44, "", "not found"))
    with pytest.raises(A.AuthError, match="keychain"):
        A.load_users("svc")


def test_sessions_and_expiry():
    s = A.Sessions(ttl=1)
    sid, csrf = s.create(("a" + "li"), "viewer")
    assert s.get(sid)["user"] == ("a" + "li") and s.get(sid)["csrf"] == csrf and len(sid) >= 32
    s._d[sid]["exp"] = time.time() - 1
    assert s.get(sid) is None and s.get("nope") is None
    sid2, _ = s.create("a", "viewer"); s.drop(sid2); assert s.get(sid2) is None


def test_rbac_matrix():
    assert A.can("viewer", "read") and not A.can("viewer", "plan")
    assert A.can("release-manager", "read") and A.can("release-manager", "plan")
    assert not A.can(None, "read") and not A.can("admin", "read")


def test_oidc_role_mapping_and_authorize_url():
    cfg = {"issuer": "http://127.0.0.1:8180/realms/elms", "client_id": "chief-orch", "redirect_uri": "http://127.0.0.1:8765/auth/cb",
           "role_claim": "realm_access.roles", "role_map": {"release-manager": "release-manager", "viewer": "viewer"}}
    assert A.oidc_role({"realm_access": {"roles": ["viewer", "release-manager"]}}, cfg) == "release-manager"
    assert A.oidc_role({"realm_access": {"roles": ["viewer"]}}, cfg) == "viewer"
    assert A.oidc_role({"realm_access": {"roles": []}}, cfg) is None and A.oidc_role({}, cfg) is None
    url, verifier = A.oidc_authorize_url(cfg, "st4te")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert url.startswith(cfg["issuer"] + "/protocol/openid-connect/auth")
    assert q["code_challenge_method"] == ["S256"] and q["state"] == ["st4te"] and q["client_id"] == ["chief-orch"]
    assert A.pkce_challenge(verifier) == q["code_challenge"][0] and "secret" not in url
