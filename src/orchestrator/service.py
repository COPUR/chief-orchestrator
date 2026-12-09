"""One entrypoint for every orchestration service (container, Kubernetes, or a plain host process):

    python -m orchestrator.service run <name>     (den, security-cve, release, janitor, web; see `services` in the config)
    python -m orchestrator.service list

Services never call each other: workers interact only through Temporal workflows, signals and schedules (choreography); the
web GUI reads Temporal and the event store. A disabled service, or one whose module is not there yet, exits 78 (EX_CONFIG)."""
from __future__ import annotations
import asyncio, importlib, inspect, json, logging, os, sys
from . import config as C

EX_CONFIG = 78


def _load_main(module: str):
    return importlib.import_module(module).main


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in ("run", "list"):
        print("usage: python -m orchestrator.service run <name> | list", file=sys.stderr); return 2
    c = C.load()
    if argv[0] == "list":
        print(json.dumps({n: {k: s.get(k) for k in ("kind", "queue", "profile", "enabled")} for n, s in c["services"].items()}, indent=1))
        return 0
    name = argv[1] if len(argv) > 1 else ""
    svc = c["services"].get(name)
    if svc is None:
        print(f"unknown service {name!r}", file=sys.stderr); return 2
    if not svc["enabled"]:
        print(f"service {name} is disabled in the config (services.{name}.enabled)"); return EX_CONFIG
    if svc["kind"] == "worker":
        os.environ.setdefault(svc["queue_env"], svc["queue"])
    os.environ.setdefault("CHIEF_SERVICE", name)
    try:
        fn = _load_main(svc["module"])
    except ModuleNotFoundError as e:
        print(f"service {name}: module {svc['module']} is not available ({e.name})"); return EX_CONFIG
    logging.getLogger("orchestrator.service").info("starting service %s (%s)", name, svc["module"])
    if inspect.iscoroutinefunction(fn):
        asyncio.run(fn())
    else:
        fn()
    return 0


if __name__ == "__main__":
    sys.exit(main())
