"""Release-dashboard RBAC decisions -> audit. web.py calls record_decision() after each role check."""
from orchestrator.aaa import audit


def record_decision(*, user, roles, action, resource, allowed, reason, client_ip=None, trace_id=None, store=None):
    return audit.record(actor_type="human", actor_id=user, action=action, resource=resource,
                        decision="allow" if allowed else "deny", reason=reason, source="dashboard",
                        auth_method="oidc", client_ip=client_ip, trace_id=trace_id, metadata={"roles": list(roles)},
                        store=store)
