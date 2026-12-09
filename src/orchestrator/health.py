"""Health check for a service (container HEALTHCHECK, Kubernetes liveness/readiness, or a host supervisor):
a worker is healthy when Temporal answers AND Temporal lists a poller from THIS host on the service's queue; the web GUI is
healthy when its HTTP endpoint answers below 500.   python -m orchestrator.health <service>   (exit 0 healthy, 1 not, 2 unknown)"""
from __future__ import annotations
import asyncio, json, os, socket, sys, urllib.error, urllib.request
from . import config as C
from .mask import mask


def _http(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


async def check(svc: dict, connect=None, pollers=None, hostname=None, http=None) -> dict:
    if svc["kind"] == "web":
        c = C.load()
        url = f"http://127.0.0.1:{c['web']['port']}/"
        try:
            code = await asyncio.to_thread(http or _http, url)
        except Exception as e:   # noqa: BLE001
            return {"ok": False, "reason": f"web not answering: {type(e).__name__}"}
        return {"ok": code < 500, "reason": f"http {code}"}
    if connect is None:
        from .client import connect
    if pollers is None:
        from .temporal_probe import pollers
    host = hostname or socket.gethostname()
    q = os.environ.get(svc["queue_env"]) or svc["queue"]
    try:
        cl = await asyncio.wait_for(connect(), 10)
        p = await asyncio.wait_for(pollers(cl, q), 10)
    except Exception as e:   # noqa: BLE001
        return {"ok": False, "reason": mask(f"temporal unreachable: {type(e).__name__}: {e}")[:300]}
    mine = [i for i in p["workflow"] if i.endswith("@" + host)]
    return {"ok": bool(mine), "queue": q, "reason": f"poller {mine[0]}" if mine else f"no poller from {host} on {q}"}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    svc = C.load()["services"].get(argv[0] if argv else "")
    if svc is None:
        print(json.dumps({"ok": False, "reason": "unknown service"})); return 2
    r = asyncio.run(check(svc))
    print(json.dumps(r))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
