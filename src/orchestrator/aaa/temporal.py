"""Temporal interceptors: the client stamps the caller identity into the `aaa-identity` header, workflows carry it
to their activities, and the activity interceptor authorises (queue submit + per-activity repo policy), audits the
decision and the result, and runs the activity inside identity.acting_as(...). Deny = non-retryable aaa-denied."""
from typing import Any, Mapping, Optional, Type
from temporalio import activity, converter, workflow
from temporalio.api.common.v1 import Payload
from temporalio.client import Interceptor as ClientInterceptor, OutboundInterceptor, StartWorkflowInput
from temporalio.exceptions import ApplicationError
from temporalio.worker import (ActivityInboundInterceptor, ExecuteActivityInput, ExecuteWorkflowInput, Interceptor,
                               StartActivityInput, StartLocalActivityInput, StartChildWorkflowInput,
                               WorkflowInboundInterceptor, WorkflowInterceptorClassInput, WorkflowOutboundInterceptor)
from orchestrator.aaa import identity as I, authz, audit

HEADER = "aaa-identity"
_pc = converter.default().payload_converter


def _encode(s: str) -> Payload:
    return _pc.to_payloads([s])[0]


def _decode(p: Optional[Payload]):
    return None if p is None else _pc.from_payloads([p])[0]


class _ClientOut(OutboundInterceptor):
    async def start_workflow(self, input: StartWorkflowInput):
        me = I.current()
        if me is not None:
            input.headers = {**(input.headers or {}), HEADER: _encode(I.to_header(me))}
        return await super().start_workflow(input)


class ClientIdentityInterceptor(ClientInterceptor):
    def intercept_client(self, next: OutboundInterceptor) -> OutboundInterceptor:
        return _ClientOut(next)


class _WfOut(WorkflowOutboundInterceptor):
    def __init__(self, next, holder):
        super().__init__(next); self._h = holder

    def _stamp(self, input):
        if self._h.get("p") is not None:
            input.headers = {**(input.headers or {}), HEADER: self._h["p"]}

    def start_activity(self, input: StartActivityInput):
        self._stamp(input); return super().start_activity(input)

    def start_local_activity(self, input: StartLocalActivityInput):
        self._stamp(input); return super().start_local_activity(input)

    async def start_child_workflow(self, input: StartChildWorkflowInput):
        self._stamp(input); return await super().start_child_workflow(input)


class _WfIn(WorkflowInboundInterceptor):
    def init(self, outbound: WorkflowOutboundInterceptor) -> None:
        self._h = {"p": None}
        super().init(_WfOut(outbound, self._h))

    async def execute_workflow(self, input: ExecuteWorkflowInput) -> Any:
        self._h["p"] = (input.headers or {}).get(HEADER)
        return await super().execute_workflow(input)


class _ActIn(ActivityInboundInterceptor):
    def __init__(self, next, owner):
        super().__init__(next); self.o = owner

    async def execute_activity(self, input: ExecuteActivityInput) -> Any:
        info = activity.info()
        name, q = info.activity_type, info.task_queue
        trace = f"{info.workflow_id}/{info.workflow_run_id}/{info.activity_id}"
        act_name = f"temporal.activity.{name}"
        raw = _decode((input.headers or {}).get(HEADER))
        action, kind = self.o.policy.get(name, ("read", "repo"))
        target = self.o.queue_repo.get(q, q) if kind == "repo" else q
        res = f"{kind}:{target}"
        try:
            ident = I.from_header(raw, self.o.catalog)
        except I.UnknownIdentity as ex:
            ident = None
            self.o.deny(None, act_name, f"queue:{q}", f"no valid identity: {ex}", trace)
        if ident is not None:
            if not authz.decide(ident, "submit", f"queue:{q}").allowed:
                self.o.deny(ident, act_name, f"queue:{q}", f"{ident.client_id} lacks queue:{q}:submit", trace)
            d = authz.decide(ident, action, res)
            if not d.allowed:
                self.o.deny(ident, act_name, res, d.reason, trace)
            else:
                self.o.rec(ident, act_name, res, "allow", d.reason, trace)
        with I.acting_as(ident):
            try:
                out = await super().execute_activity(input)
            except Exception as ex:
                self.o.rec(ident, act_name + ".result", res, "allow", f"error: {type(ex).__name__}", trace)
                raise
        self.o.rec(ident, act_name + ".result", res, "allow", "ok", trace)
        return out


class AaaWorkerInterceptor(Interceptor):
    """Pass to Worker(interceptors=[...]). catalog: identity catalog; policy: {activity: (action, kind)};
    queue_repo: {task_queue: repo name} (from orchestrator repos)."""

    def __init__(self, *, catalog, store=None, policy=None, queue_repo=None, enforce=True):
        self.catalog, self.store, self.policy = catalog, store, dict(policy or {})
        self.queue_repo, self.enforce = dict(queue_repo or {}), enforce

    def rec(self, ident, action, res, decision, reason, trace):
        audit.record(identity=ident, actor_id=None if ident else "unknown", actor_type=None if ident else "agent",
                     action=action, resource=res, decision=decision, reason=reason, source="temporal",
                     trace_id=trace, store=self.store)

    def deny(self, ident, action, res, reason, trace):
        if not self.enforce:
            self.rec(ident, action, res, "deny", f"not enforced: {reason}", trace)
            return
        self.rec(ident, action, res, "deny", reason, trace)
        raise ApplicationError(f"aaa-denied: {reason}", type="aaa-denied", non_retryable=True)

    def intercept_activity(self, next: ActivityInboundInterceptor) -> ActivityInboundInterceptor:
        return _ActIn(next, self)

    def workflow_interceptor_class(self, input: WorkflowInterceptorClassInput) -> Optional[Type[WorkflowInboundInterceptor]]:
        return _WfIn


def from_config(orch_cfg, aaa_cfg, store=None):
    cat = I.catalog(orch_cfg, aaa_cfg)
    qr = {r["queue"]: r["repo"].split("/", 1)[1].lower() for r in orch_cfg["repos"]}
    return AaaWorkerInterceptor(catalog=cat, store=store, policy=aaa_cfg["activity_policy"], queue_repo=qr,
                                enforce=aaa_cfg["enforce"])
