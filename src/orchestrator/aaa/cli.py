"""python -m orchestrator.aaa <cmd>: verify | catalog | realm | pat-spec | provision | purge | secret."""
import argparse, json, sys
from orchestrator import config as OC
from orchestrator.aaa import settings as S, identity as I, audit as A, authz as Z

CHIEF_EVENTS = ["CLIENT_LOGIN", "CLIENT_LOGIN_ERROR", "TOKEN_EXCHANGE", "TOKEN_EXCHANGE_ERROR", "INTROSPECT_TOKEN",
                "INTROSPECT_TOKEN_ERROR", "LOGIN", "LOGIN_ERROR", "LOGOUT", "REFRESH_TOKEN", "REFRESH_TOKEN_ERROR",
                "PERMISSION_TOKEN", "PERMISSION_TOKEN_ERROR"]


def build_realm(cat, c, placeholders=False, public_safe=False):
    """placeholders=True emits ${CBDC_AGENTS_*} loader placeholders (ELMS realm-as-code, resolved at import).
    public_safe=True drops every identity tied to a private repository (for committing into a PUBLIC repo)."""
    if public_safe:
        private = {r.split("/", 1)[1].lower() for r in c["private_repos"]}
        cat = {k: i for k, i in cat.items() if not any(f":{p}:" in r for r in i.roles for p in private)}
    ic = c["identity"]
    life = "${CBDC_AGENTS_ACCESS_TOKEN_LIFESPAN}" if placeholders else str(ic["access_token_lifespan_seconds"])
    chiefs = {cid for cid, i in cat.items() if i.actor_type == "agent" and cid.count("-") == 1 and not cid.startswith("agent-bdat")}
    clients, users = [], []
    for cid in sorted(cat):
        i = cat[cid]
        clients.append({
            "clientId": cid, "name": cid, "enabled": True, "protocol": "openid-connect", "publicClient": False,
            "bearerOnly": False, "serviceAccountsEnabled": True, "standardFlowEnabled": False,
            "implicitFlowEnabled": False, "directAccessGrantsEnabled": False, "frontchannelLogout": False,
            "clientAuthenticatorType": "client-jwt", "fullScopeAllowed": True,
            "attributes": {"token.endpoint.auth.signing.alg": ic["signing_alg"], "use.jwks.url": "true",
                           "jwks.url": f"{ic['jwks_base_url_placeholder']}/{cid}.jwks.json",
                           "access.token.lifespan": life, "use.refresh.tokens": "false",
                           "client_credentials.use_refresh_token": "false",
                           "standard.token.exchange.enabled": "true" if cid in chiefs else "false"},
            "protocolMappers": [
                {"name": "audience-chief-orchestrator", "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
                 "config": {"included.custom.audience": "chief-orchestrator", "access.token.claim": "true", "id.token.claim": "false"}},
                {"name": "actor-type", "protocol": "openid-connect", "protocolMapper": "oidc-hardcoded-claim-mapper",
                 "config": {"claim.name": "actor_type", "claim.value": i.actor_type, "jsonType.label": "String",
                            "access.token.claim": "true", "id.token.claim": "false"}}]})
        users.append({"username": f"service-account-{cid}", "enabled": True, "serviceAccountClientId": cid,
                      "realmRoles": sorted(i.roles)})
    roles = sorted({r for i in cat.values() for r in i.roles})
    return {"realm": "${CBDC_AGENTS_REALM}" if placeholders else ic["realm"], "enabled": True, "sslRequired": "external",
            "accessTokenLifespan": life if placeholders else int(life), "revokeRefreshToken": True, "refreshTokenMaxReuse": 0,
            "eventsEnabled": True,
            "eventsExpiration": "${CBDC_AGENTS_EVENTS_EXPIRATION}" if placeholders else c["audit"]["retention_days"] * 86400,
            "enabledEventTypes": CHIEF_EVENTS, "adminEventsEnabled": True, "adminEventsDetailsEnabled": False,
            "bruteForceProtected": True, "attributes": {"generated-by": "chief-orchestrator: python -m orchestrator.aaa realm"},
            "roles": {"realm": [{"name": r, "description": "agent least-privilege role"} for r in roles]},
            "clients": clients, "users": users}


PAT_PERMS = ["Contents: Read and write", "Pull requests: Read and write", "Issues: Read and write",
             "Actions: Read-only", "Checks: Read-only", "Commit statuses: Read-only", "Metadata: Read-only (mandatory)"]


def pat_spec(orch_cfg):
    out = ["# Per-chief fine-grained PATs (create in GitHub > Settings > Developer settings > Fine-grained tokens)", "",
           "Resource owner: COPUR. Expiration: 90 days. Repository access: Only select repositories (exactly one row below).",
           "Store each token ONLY in the macOS keychain: `security add-generic-password -U -a COPUR -s <service> -w` (prompted, never on the command line).", "",
           "| Chief | Keychain service | Repository | Permissions |", "|---|---|---|---|"]
    for r in orch_cfg["repos"]:
        svc = r.get("keychain_service") or f"chief.{r['slug']}.github-pat"
        out.append(f"| {r['slug'].upper()} | {svc} | {r['repo']} | {'; '.join(PAT_PERMS)} |")
    out += ["", "Not granted: Administration, Secrets, Variables, Environments, Webhooks, Workflows (no CI file edits), Members.",
            "BDAT architects, sub-agents, workers and CI do NOT get their own PAT: they act through the chief's token "
            "only after the AAA RBAC check, and every use is audited (keychain + github sources).",
            "Target state: one GitHub App per chief (same permissions, installation limited to that repo, 1-hour tokens).", ""]
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m orchestrator.aaa")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("verify"); sub.add_parser("catalog"); sub.add_parser("pat-spec")
    rp = sub.add_parser("realm"); rp.add_argument("--placeholders", action="store_true")
    rp.add_argument("--public-safe", action="store_true")
    sub.add_parser("provision")
    p = sub.add_parser("purge"); p.add_argument("--days", type=int)
    s = sub.add_parser("secret"); s.add_argument("--as", dest="who", required=True); s.add_argument("--service", required=True)
    a = ap.parse_args(argv)
    c = S.cfg()
    oc = OC.load()
    if a.cmd == "verify":
        v = A.store(c).verify()
        print(json.dumps(v, sort_keys=True)); return 0 if v["ok"] else 1
    if a.cmd == "catalog":
        print(json.dumps({k: {"actor_type": i.actor_type, "roles": sorted(i.roles)} for k, i in I.catalog(oc, c).items()},
                         indent=1, sort_keys=True)); return 0
    if a.cmd == "realm":
        print(json.dumps(build_realm(I.catalog(oc, c), c, a.placeholders, a.public_safe), indent=2, sort_keys=True)); return 0
    if a.cmd == "pat-spec":
        print(pat_spec(oc)); return 0
    from orchestrator.aaa import provision as P
    if a.cmd == "provision":
        print(json.dumps(P.provision(c))); return 0
    if a.cmd == "purge":
        print(P.purge(c, a.days)); return 0
    from orchestrator.aaa import credentials as K
    cat = I.catalog(oc, c)
    if a.who not in cat:
        print(f"unknown identity {a.who}", file=sys.stderr); return 2
    try:
        print(K.get_secret(a.service, identity=cat[a.who]))
    except Z.Denied as ex:
        print(f"denied: {ex}", file=sys.stderr); return 3
    except K.CredentialError as ex:
        print(str(ex), file=sys.stderr); return 4
    return 0
