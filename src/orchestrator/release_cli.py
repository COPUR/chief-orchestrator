"""bin/release: release management CLI (JSON on stdout). Config comes from the single loader (CHIEF_CONFIG)."""
from __future__ import annotations
import argparse, asyncio, json, sys
import getpass
import pathlib
from . import config as C, decisions as DEC, events as E, export as X, ingest as I, packages as P, release as R


def _latest_mvp(s, repo):
    m = sorted({e["mvp"] for e in (r["event"] for r in s.read(repo)) if e.get("mvp")}, key=E.mvp_num)
    if not m:
        raise R.ReleaseError(f"{repo}: no MVP in the event log (run backfill)")
    return m[-1]


def _cli_identity():
    # Local shell operator on the owner's Mac; feature/agent-aaa can replace this with its identity context.
    return {"user": f"cli:{getpass.getuser()}", "role": "release-manager", "via": "cli"}


def _public(p):
    return {k: v for k, v in p.items() if k != "events_view"}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bin/release")
    sp = ap.add_subparsers(dest="cmd", required=True)
    b = sp.add_parser("backfill"); b.add_argument("repo"); b.add_argument("file", nargs="?")
    b = sp.add_parser("build"); b.add_argument("repo"); b.add_argument("mvp"); b.add_argument("--sha", required=True); b.add_argument("--plan")
    b = sp.add_parser("regress"); b.add_argument("repo"); b.add_argument("package")
    b.add_argument("--runner", choices=sorted(R.RUNNERS), help="default: the repo's test_runner (command = re-executes the suite); manifest = labelled pre-check")
    b = sp.add_parser("verify"); b.add_argument("repo"); b.add_argument("package"); b.add_argument("--against")
    b = sp.add_parser("plan"); b.add_argument("repo"); b.add_argument("--mvp")
    b.add_argument("--pause", action="append", default=[]); b.add_argument("--replay", action="append", default=[])
    b = sp.add_parser("rollback"); b.add_argument("repo"); b.add_argument("feature"); b.add_argument("--to", type=int); b.add_argument("--mvp")
    b = sp.add_parser("events"); b.add_argument("repo"); b.add_argument("--verify", action="store_true")
    b = sp.add_parser("export"); b.add_argument("repo"); b.add_argument("--to"); b.add_argument("--check", action="store_true")
    b = sp.add_parser("demo"); b.add_argument("repo")
    a = ap.parse_args(argv)
    c = C.cfg(); s = E.store(c)
    try:
        if a.cmd == "backfill":
            out = {"appended": len(I.backfill(s, a.file or c["release"]["backfill"][a.repo]))}
        elif a.cmd == "build":
            out = R.build(c, s, a.repo, a.mvp, a.sha, plan_id=a.plan)
        elif a.cmd == "regress":
            out = R.regress(c, s, a.repo, a.package, runner=a.runner)
        elif a.cmd == "verify":
            out = R.verify(c, s, a.repo, a.package, against=a.against)
        elif a.cmd == "plan":
            out = _public(DEC.planner_action(c, s, _cli_identity(), a.repo, a.mvp or _latest_mvp(s, a.repo), replay=a.replay, pause=a.pause))
        elif a.cmd == "rollback":
            out = _public(DEC.planner_action(c, s, _cli_identity(), a.repo, a.mvp or _latest_mvp(s, a.repo), rollback={a.feature: a.to}))
        elif a.cmd == "events":
            rows = s.read(a.repo)
            out = {"count": len(rows), "events": [r["event"] for r in rows]}
            if a.verify:
                out = {"count": len(rows), "chain": E.verify_chain(rows)}
        elif a.cmd == "export":
            if a.repo not in {r["slug"] for r in c["repos"]}:
                raise R.ReleaseError(f"unknown repo {a.repo}")
            dest = a.to or str(pathlib.Path(c["release"]["export_dir"]) / a.repo)
            if a.check:
                out = X.check(s, a.repo, pathlib.Path(dest) / c["release"]["export_file"])
                print(json.dumps(out, indent=1)); return 0 if out["status"] == "current" else 1
            out = X.write(s, a.repo, dest, c["release"]["export_file"])
        else:
            from .client import connect

            async def go():
                return await R.demo(await connect(), a.repo)
            out = asyncio.run(go())
    except (R.ReleaseError, P.PlanError, I.IngestError, E.EventError, C.ConfigError, X.ExportError) as e:
        print(json.dumps({"error": str(e)}))
        return 2
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
