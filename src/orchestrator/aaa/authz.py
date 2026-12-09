"""RBAC for agent identities. Role = <kind>:<target>:<action>, e.g. repo:daily-ev-news-agent:write,
queue:chief-den:consume, release:den:plan. Wildcard targets are allowed only for read/review."""
import re
from dataclasses import dataclass

ROLE = re.compile(r"^([a-z]+):([a-z0-9*][a-z0-9._*-]*):([a-z]+)$")
RES = re.compile(r"^([a-z]+):([a-z0-9][a-z0-9._/-]*)$")
IMPLIES = {"write": {"write", "review", "read"}, "review": {"review", "read"}}
WILDCARD_OK = {"read", "review"}


class Denied(PermissionError):
    pass


def parse_role(role):
    m = ROLE.match(role or "")
    if not m or ("*" in m.group(2) and m.group(2) != "*"):
        raise ValueError(f"bad role: {role!r}")
    return m.groups()


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    role: str = None


def decide(identity, action, resource) -> Decision:
    m = RES.match(resource or "")
    if not m:
        raise ValueError(f"bad resource: {resource!r}")
    kind, target = m.groups()
    if identity is None:
        return Decision(False, "no identity presented")
    for r in sorted(identity.roles):
        rk, rt, ra = parse_role(r)
        if rk != kind or action not in IMPLIES.get(ra, {ra}):
            continue
        if rt == target or (rt == "*" and ra in WILDCARD_OK):
            return Decision(True, f"granted by {r}", r)
    return Decision(False, f"{identity.client_id} lacks {kind}:{target}:{action}")


def require(identity, action, resource, *, store=None, source="temporal", trace_id=None, enforce=None,
            fail_closed=None, client_ip=None):
    """Decide, write the decision to the audit store, and raise Denied when not allowed (if enforced).
    Fail-closed: if the decision cannot be audited, the action is denied."""
    from orchestrator.aaa import audit, settings
    c = settings.cfg()
    enforce = c["enforce"] if enforce is None else enforce
    fail_closed = c["audit"]["fail_closed"] if fail_closed is None else fail_closed
    d = decide(identity, action, resource)
    reason = d.reason if (d.allowed or enforce) else f"not enforced: {d.reason}"
    try:
        audit.record(identity=identity, action=f"authz.{action}", resource=resource,
                     decision="allow" if d.allowed else "deny", reason=reason, source=source, trace_id=trace_id,
                     client_ip=client_ip, store=store, actor_id=None if identity else "unknown",
                     actor_type=None if identity else "agent")
    except audit.AuditError as ex:
        if fail_closed:
            raise Denied(f"audit unavailable, failing closed: {ex}")
    if not d.allowed and enforce:
        raise Denied(d.reason)
    return d
