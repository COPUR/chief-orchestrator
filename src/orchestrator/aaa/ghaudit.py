"""GitHub calls made by the orchestrator: authorise on the repo, log BEFORE (attempt) and AFTER (result) the call."""
from orchestrator.aaa import audit, authz
from orchestrator.aaa.redact import redact


def audited(identity, action, repo_full, op, fn, *, store=None, trace_id=None):
    res = f"repo:{repo_full.split('/', 1)[-1].lower()}"
    authz.require(identity, action, res, store=store, source="github", trace_id=trace_id)
    audit.record(identity=identity, action=f"github.{op}.attempt", resource=res, decision="allow", source="github",
                 trace_id=trace_id, store=store, metadata={"repo": repo_full})
    try:
        out = fn()
    except Exception as ex:
        audit.record(identity=identity, action=f"github.{op}.result", resource=res, decision="allow", source="github",
                     reason=f"error: {type(ex).__name__}: {redact(str(ex))[:200]}", trace_id=trace_id, store=store)
        raise
    audit.record(identity=identity, action=f"github.{op}.result", resource=res, decision="allow", source="github",
                 reason="ok", trace_id=trace_id, store=store)
    return out
