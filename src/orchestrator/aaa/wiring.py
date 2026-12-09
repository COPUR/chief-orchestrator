"""Start-up wiring into existing orchestrator seams (kept here so other modules change by one line each):
- install_decisions(): forwards orchestrator.decisions RBAC + planner actions (GUI/CLI) to audit.record
- worker_interceptors(queue): the worker proves its own identity (worker-<slug> may consume the queue) and gets
  the AAA activity interceptor."""
from orchestrator import config as OC
from orchestrator.aaa import audit, authz, identity as I, settings as S, temporal as T

_installed = {}


def decisions_sink(store=None):
    def sink(kind, actor, role, via, action, resource, outcome, detail=None):
        audit.record(actor_type="human", actor_id=actor or "unknown", action=f"dashboard.{kind}.{action}",
                     resource=f"release:{resource}", decision="deny" if outcome == "deny" else "allow",
                     reason=outcome, source="dashboard", auth_method=via or "gui",
                     metadata={"role": role, "via": via, "detail": detail or {}}, store=store)
    sink.__name__ = "aaa_audit_sink"
    return sink


def install_decisions(store=None):
    from orchestrator import decisions as DS
    key = id(store)
    if key in _installed and _installed[key] in DS._AUDIT:
        return _installed[key]
    _installed[key] = DS.register_audit(decisions_sink(store))
    return _installed[key]


def worker_interceptors(queue, store=None):
    oc, c = OC.load(), S.cfg()
    cat = I.catalog(oc, c)
    slug = next((r["slug"] for r in oc["repos"] if r["queue"] == queue), None)
    me = cat.get(f"worker-{slug}") if slug else None
    # audit mode (temporal_enforce=false): an unmapped queue (tests, canaries) is logged as "not enforced" deny
    authz.require(me, "consume", f"queue:{queue}", store=store, source="temporal", enforce=c["temporal_enforce"])
    it = T.from_config(oc, c, store=store)
    it.enforce = c["temporal_enforce"]
    return [it]
