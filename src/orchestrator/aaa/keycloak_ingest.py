"""Keycloak user + admin events -> audit rows (polling the admin events API; token ids only as fingerprints)."""
import datetime, json, urllib.parse, urllib.request
from orchestrator.aaa import audit
from orchestrator.aaa.redact import redact_obj

DENY_SUFFIX = "_ERROR"


def _ts(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _actor_type(client_id, user_id):
    if client_id and client_id.startswith(("agent-", "worker-", "ci-")):
        return {"agent": "agent", "worker": "worker", "ci": "ci"}[client_id.split("-", 1)[0]]
    if client_id and client_id.endswith("-svc"):
        return "service"
    return "human" if user_id else "agent"


def map_user_event(e):
    d = e.get("details") or {}
    typ = e.get("type", "UNKNOWN")
    tok = d.get("token_id") or d.get("refresh_token_id")
    cid = e.get("clientId") or "unknown"
    exch = typ.startswith("TOKEN_EXCHANGE")
    return audit.build_event(
        actor_type=_actor_type(cid, None if exch else e.get("userId")), actor_id=cid,
        on_behalf_of=e.get("userId") if exch else None, credential_id=None,
        credential_fingerprint=audit.fingerprint(tok) if tok else None,
        auth_method=d.get("client_auth_method") or d.get("auth_method") or d.get("grant_type"),
        action=f"keycloak.{typ.lower()}", resource=f"keycloak:{e.get('realmId', '?')}/client/{cid}",
        decision="deny" if typ.endswith(DENY_SUFFIX) else "allow", reason=e.get("error") or typ,
        source="keycloak", client_ip=e.get("ipAddress"), ts=_ts(e["time"]),
        metadata={"keycloak_event_id": e.get("id"), "details": redact_obj({k: v for k, v in d.items() if k != "token_id"})})


def map_admin_event(e):
    a = e.get("authDetails") or {}
    op = (e.get("operationType") or "UNKNOWN").lower()
    return audit.build_event(
        actor_type="human", actor_id=a.get("userId") or a.get("clientId") or "unknown", auth_method="keycloak-admin",
        action=f"keycloak.admin.{op}", resource=f"keycloak:{e.get('realmId', '?')}/{e.get('resourcePath', '')}",
        decision="deny" if e.get("error") else "allow", reason=e.get("error") or e.get("resourceType"),
        source="keycloak", client_ip=a.get("ipAddress"), ts=_ts(e["time"]),
        metadata={"keycloak_event_id": e.get("id"), "client": a.get("clientId"), "resource_type": e.get("resourceType")})


def _http(url, headers):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:   # nosec: admin API on loopback
        return json.loads(r.read().decode())


def poll(base_url, realm, token_provider, *, since_ms, store=None, http=None, max_results=500):
    """Fetch user + admin events newer than since_ms, append them, return (count, new_cursor_ms)."""
    http = http or _http
    h = {"Authorization": f"Bearer {token_provider()}", "Accept": "application/json"}
    day = datetime.datetime.fromtimestamp(since_ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%d")
    q = urllib.parse.urlencode({"dateFrom": day, "max": max_results})
    r = urllib.parse.quote(realm)
    evs = [(e, map_user_event) for e in http(f"{base_url}/admin/realms/{r}/events?{q}", h)]
    evs += [(e, map_admin_event) for e in http(f"{base_url}/admin/realms/{r}/admin-events?{q}", h)]
    n, cur = 0, since_ms
    for e, fn in sorted(evs, key=lambda x: x[0]["time"]):
        if e["time"] <= since_ms:
            continue
        (store or audit.store(__import__("orchestrator.aaa.settings", fromlist=["cfg"]).cfg())).append(fn(e))
        n, cur = n + 1, max(cur, e["time"])
    return n, cur
