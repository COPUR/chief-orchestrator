"""After-turn hook for a chief (Antigravity .agents/hooks.json Stop / after-turn hook, EL-45 plan): heartbeat, then pull
the next dispatched card. Same gateway code path, same token and RBAC as the MCP server; prints one JSON document the
agent reads. Exit codes: 0 ok, 3 unauthenticated, 4 forbidden, 5 registry error. GUI paste stays the wake path only for a
fully idle chief; a working chief picks its next card here."""
from __future__ import annotations
import argparse, json, os, sys
from .. import config as C
from . import gateway as G


def _call(gw, ident, tool, **args):
    return gw.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}, ident)


def main(argv=None, env=None, out=None, signal=None):
    ap = argparse.ArgumentParser(description="chief after-turn hook: heartbeat + next_work")
    ap.add_argument("--family", required=True)
    ns = ap.parse_args(argv)
    out = out or sys.stdout
    e = dict(os.environ) if env is None else env
    c = C.load(env=e)
    ident = G.identity_from_env(c, e)
    if ident is None:
        out.write(json.dumps({"error": "unauthenticated: set CHIEF_GATEWAY_TOKEN_SECRET to your vault entry"}) + "\n")
        return 3
    gw = G.build(c, env=e, signal=signal)
    hb = _call(gw, ident, "heartbeat")
    nw = _call(gw, ident, "next_work", family=ns.family)
    errs = [r["error"] for r in (hb, nw) if "error" in r]
    if errs:
        forb = [x for x in errs if x["code"] == G.FORBIDDEN]
        out.write(json.dumps({"error": (forb or errs)[0]["message"]}) + "\n")
        return 4 if forb else 3
    for r in (hb, nw):
        if r["result"]["isError"]:
            out.write(json.dumps({"error": r["result"]["structuredContent"].get("error")}) + "\n")
            return 5
    hbv, nwv = hb["result"]["structuredContent"], nw["result"]["structuredContent"]
    w = nwv.get("work")
    msg = (f"New card {w['card_key']} ({w.get('title', '')}): read the orders at {w.get('orders')}, work test-first, then call "
           f"report_progress while working and complete_work with the pull request number when done." if w else "No new card; carry on.")
    out.write(json.dumps({"heartbeat": hbv, "next_work": nwv, "message": msg}, default=str) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
