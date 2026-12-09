"""Agent identities: the catalog (one confidential service-account client per agent/worker/CI/service, derived
from the orchestrator repo list + AAA settings), the per-task identity context, Temporal header (de)serialisation
and RFC 8693 delegation checks. Roles are ALWAYS taken from the catalog, never from a header."""
import contextlib, contextvars, json
from dataclasses import dataclass, replace
from orchestrator.aaa.authz import parse_role, WILDCARD_OK

ACTOR_TYPES = ("human", "agent", "worker", "ci", "service")
_current = contextvars.ContextVar("aaa_identity", default=None)


class UnknownIdentity(LookupError):
    pass


class DelegationError(PermissionError):
    pass


@dataclass(frozen=True)
class Identity:
    client_id: str
    actor_type: str
    roles: frozenset
    on_behalf_of: str = None
    credential_id: str = None
    auth_method: str = "private_key_jwt"
    credential_service: str = None

    def __post_init__(self):
        if self.actor_type not in ACTOR_TYPES:
            raise ValueError(f"bad actor_type {self.actor_type}")
        for r in self.roles:
            _, t, a = parse_role(r)
            if t == "*" and a not in WILDCARD_OK:
                raise ValueError(f"wildcard role not allowed for {a}: {r}")


def _repo_name(full):
    return full.split("/", 1)[1].lower()


def catalog(orch_cfg, aaa_cfg):
    ic = aaa_cfg["identity"]
    out = {}

    def add(i):
        out[i.client_id] = i
    for r in orch_cfg["repos"]:
        slug, name, q = r["slug"], _repo_name(r["repo"]), r["queue"]
        cred = r.get("keychain_service") or f"chief.{slug}.github-pat"
        add(Identity(f"agent-{slug}", "agent", frozenset({f"repo:{name}:write", f"queue:{q}:submit", f"release:{slug}:plan",
                                                         f"credential:{cred}:read"}), credential_service=cred))
        for sub in ic["chief_subagents"]:
            act = "review" if sub == "reviewer" else "write"
            add(Identity(f"agent-{slug}-{sub}", "agent", frozenset({f"repo:{name}:{act}"})))
        add(Identity(f"worker-{slug}", "worker", frozenset({f"queue:{q}:consume", f"repo:{name}:read",
                                                           f"credential:{cred}:read"}), credential_service=cred))
        add(Identity(f"ci-{slug}", "ci", frozenset({f"repo:{name}:read", f"checks:{name}:write"})))
    for a in ic["bdat_architects"]:
        add(Identity(f"agent-bdat-{a}", "agent", frozenset({"repo:*:read", "repo:*:review"})))
    add(Identity("release-dashboard-svc", "service", frozenset({"release:*:read"})))
    return out


def current():
    return _current.get()


@contextlib.contextmanager
def acting_as(identity):
    tok = _current.set(identity)
    try:
        yield identity
    finally:
        _current.reset(tok)


def delegated(identity, human, credential_id=None):
    return replace(identity, on_behalf_of=human, credential_id=credential_id, auth_method="token-exchange")


def to_header(identity) -> str:
    return json.dumps({"client_id": identity.client_id, "on_behalf_of": identity.on_behalf_of,
                       "credential_id": identity.credential_id, "auth_method": identity.auth_method}, sort_keys=True)


def from_header(raw, cat):
    try:
        d = json.loads(raw)
        base = cat[d["client_id"]]
    except (TypeError, ValueError, KeyError) as ex:
        raise UnknownIdentity(f"unknown or malformed identity: {type(ex).__name__}")
    return replace(base, on_behalf_of=d.get("on_behalf_of"), credential_id=d.get("credential_id"),
                   auth_method=d.get("auth_method") or base.auth_method)


def verify_delegation(claims, cat, *, expected_agent, human, issuer, max_lifespan):
    """RFC 8693 on-behalf-of: sub = the human, azp = the requesting agent client, act.sub (when present) = the agent.
    The token signature/expiry must already be verified by the JWT decoder; this checks the delegation semantics."""
    if claims.get("iss") != issuer:
        raise DelegationError("iss mismatch")
    if claims.get("sub") != human:
        raise DelegationError("sub is not the delegating human")
    if claims.get("azp") != expected_agent:
        raise DelegationError("azp is not the expected agent")
    if "act" in claims:
        act = claims["act"]
        if not isinstance(act, dict) or act.get("sub") != expected_agent:
            raise DelegationError("act.sub is not the expected agent")
    if int(claims.get("exp", 0)) - int(claims.get("iat", 0)) > max_lifespan:
        raise DelegationError("token lifespan exceeds the limit")
    if expected_agent not in cat:
        raise DelegationError("unknown agent")
    return delegated(cat[expected_agent], human, claims.get("jti"))
