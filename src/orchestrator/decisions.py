"""One seam for every access decision and every planner action (GUI and CLI).

feature/agent-aaa (agent identity + AAA audit) plugs in here: call register_audit(audit.record) once at start-up and
every RBAC decision and replay/pause/rollback action is forwarded to it. No separate audit store lives here: planner
actions are also written as AuditAction events into the release event log, which the locked tests require."""
from __future__ import annotations
import logging
from . import auth as A, events as E, release as R

log = logging.getLogger("chief.decisions")
_AUDIT = []          # registered sinks, e.g. audit.record from feature/agent-aaa


def register_audit(fn):
    _AUDIT.append(fn)
    return fn


def clear_audit():
    _AUDIT.clear()


def _emit(kind, identity, action, resource, outcome, detail=None):
    rec = {"kind": kind, "actor": (identity or {}).get("user"), "role": (identity or {}).get("role"),
           "via": (identity or {}).get("via", "gui"), "action": action, "resource": resource, "outcome": outcome,
           "detail": detail or {}}
    for fn in list(_AUDIT):
        try:
            fn(**rec)
        except Exception as e:  # an audit sink failure must not break the decision itself; it is logged
            log.warning("audit sink %s failed: %s", getattr(fn, "__name__", fn), type(e).__name__)
    return rec


def decide(identity, action, resource):
    """RBAC decision: viewer may read, release-manager may read and plan. Every decision goes to the audit sinks."""
    ok = A.can((identity or {}).get("role"), action)
    _emit("authz", identity, action, resource, "allow" if ok else "deny")
    return ok


def planner_action(c, store, identity, repo, mvp, replay=(), pause=(), rollback=None):
    """The only entry point for replay / pause / rollback planning. Emits the plan events, one AuditAction event in the
    release log and an audit record to the registered sinks (success and failure)."""
    req = {"pause": list(pause), "replay": list(replay), "rollback": dict(rollback or {})}
    try:
        p = R.plan(c, store, repo, mvp, replay=replay, pause=pause, rollback=rollback, actor=identity["user"])
    except Exception as e:
        _emit("action", identity, "plan", repo, "error", {"request": req, "error": str(e)})
        raise
    store.append(E.make_event("AuditAction", repo, actor=identity["user"], mvp=mvp,
                              data={"action": "plan", "role": identity.get("role"), "via": identity.get("via", "gui"),
                                    "plan_id": p["plan_id"], "request": req}))
    _emit("action", identity, "plan", repo, "ok", {"request": req, "plan_id": p["plan_id"]})
    return p
