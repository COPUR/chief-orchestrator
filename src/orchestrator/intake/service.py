"""One entrypoint for the intake containers: `worker` (Temporal worker on the intake queue), `http` (webhooks + MCP HTTP),
`mcp-stdio`, `poll <source>` (start one IntakePollWorkflow), `schedule <source>` (create or update the Temporal Schedule
that polls the source every poll_interval_s; no launchd, no cron), `report <audience> [sink,...]` (build + deliver locally) and
`adapters` (list registered and enabled adapters)."""
from __future__ import annotations
import asyncio, getpass, json, sys
from .. import config as C


def build_http(c, ctx, starter):
    from . import mcp, ports
    from .core import IntakeService
    from .server import IntakeHttp
    ad = ports.build(ctx)
    svc = IntakeService(c, ctx.store, starter=starter)
    return IntakeHttp(c, svc, ad["sources"], mcp.McpServer(c, svc, audit=lambda **kw: ctx.store.audit(**kw)), mcp.load_registry(ctx))


def report(c, ctx, audience, sinks, out=None):
    from . import activities as IA
    IA.configure(ctx=ctx)
    ident = {"user": f"local:{getpass.getuser()}", "roles": list(c["reports"]["local_operator_roles"]), "via": "cli"}
    rep = IA.report_build(audience, ident)
    res = IA.report_deliver(rep, sinks, ident)
    (out or sys.stdout).write(json.dumps({"audience": audience, "deliveries": res}, indent=1, default=str) + "\n")
    return 0 if all(r.get("action") not in ("error",) for r in res) else 1


async def ensure_schedule(client, c, source, schedule_id=None) -> str:
    """Idempotent: create the poll Schedule for an enabled source, or update it to the current config (overlap: skip)."""
    from datetime import timedelta
    from temporalio.client import (Schedule, ScheduleActionStartWorkflow, ScheduleAlreadyRunningError, ScheduleIntervalSpec,
                                   ScheduleOverlapPolicy, SchedulePolicy, ScheduleSpec, ScheduleUpdate)
    from .core import TemporalStarter
    src = c["intake"]["sources"].get(source) or {}
    if not src.get("enabled"):
        raise C.ConfigError(f"intake source {source!r} is not enabled")
    sid = schedule_id or f"intake-poll-{source}"
    q = C.check_intake_queue(c["intake"]["queue"], c)
    sched = Schedule(action=ScheduleActionStartWorkflow("IntakePollWorkflow", {"source": source, **TemporalStarter(c, None).extra},
                                                        id=f"{sid}-run", task_queue=q),
                     spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=int(src.get("poll_interval_s", 300))))]),
                     policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP))
    try:
        await client.create_schedule(sid, sched)
        return "created"
    except ScheduleAlreadyRunningError:
        await client.get_schedule_handle(sid).update(lambda inp: ScheduleUpdate(schedule=sched))
        return "updated"


def main(argv=None, out=None, connect=None, serve=True):
    argv = sys.argv[1:] if argv is None else argv
    out = out or sys.stdout
    cmd = argv[0] if argv else ""
    c = C.cfg()
    from .core import TemporalStarter, context
    from . import ports
    ctx = context(c)
    if connect is None:
        from ..client import connect
    if cmd == "worker":
        from . import worker
        asyncio.run(worker.run(c, connect))
        return 0
    if cmd == "http":
        from .server import make_server
        srv = make_server(c, build_http(c, ctx, TemporalStarter(c, connect)))
        out.write(f"intake http on {c['intake']['http']['host']}:{srv.server_address[1]}\n")
        if serve:
            srv.serve_forever()
        srv.server_close()
        return 0
    if cmd == "mcp-stdio":
        from . import mcp
        return mcp.main(starter=TemporalStarter(c, connect))
    if cmd == "poll" and len(argv) == 2:
        async def go():
            cl = await connect()
            import time
            h = await cl.start_workflow("IntakePollWorkflow", {"source": argv[1], **TemporalStarter(c, connect).extra},
                                        id=f"intake-poll-{argv[1]}-{int(time.time())}", task_queue=C.check_intake_queue(c["intake"]["queue"], c))
            return await h.result()
        out.write(json.dumps(asyncio.run(go()), default=str) + "\n")
        return 0
    if cmd == "schedule" and len(argv) == 2:
        async def sch():
            return await ensure_schedule(await connect(), c, argv[1])
        out.write(json.dumps({"schedule": f"intake-poll-{argv[1]}", "result": asyncio.run(sch())}) + "\n")
        return 0
    if cmd == "report" and len(argv) in (2, 3):
        return report(c, ctx, argv[1], argv[2].split(",") if len(argv) == 3 else ["report-file", "report-json"], out)
    if cmd == "adapters":
        ad = ports.build(ctx)
        out.write(json.dumps({"registered": {k: ports.REGISTRY.names(k) for k in ("source", "sink")},
                              "enabled": {k: sorted(v) for k, v in ad.items()}}, indent=1) + "\n")
        return 0
    print("usage: python -m orchestrator.intake.service worker|http|mcp-stdio|poll <source>|schedule <source>|report <audience> [sinks]|adapters", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
