"""Phase 1 entry point for the den-sweep schedule.

Rule (the owner, 9 Dec 2026 05:53 / 07:08): den-sweep is paused IF AND ONLY IF the DEN PAT keychain entry is missing.
Unpausing additionally requires the PAT to be VALID (GET /repos/COPUR/daily-ev-news-agent == 200).
The token is read from the keychain into memory only, passed to curl through a stdin config (-K -), never argv, never printed,
and never returned in any result."""
from __future__ import annotations
import asyncio, subprocess

SVC, ACCT, REPO, SCHEDULE = "chief.den.github-pat", "COPUR", "COPUR/daily-ev-news-agent", "den-sweep"


def _run(cmd, **k):
    r = subprocess.run(cmd, text=True, capture_output=True, **k)
    return r.returncode, r.stdout, r.stderr


def _run_in(cmd, input=None, **k):
    r = subprocess.run(cmd, input=input, text=True, capture_output=True, **k)
    return r.returncode, r.stdout, r.stderr


def pat_present() -> bool:
    """Existence only: no -w, so the secret is not read."""
    rc, _, _ = _run(["security", "find-generic-password", "-s", SVC, "-a", ACCT])
    return rc == 0


def _keychain_token():
    rc, out, _ = _run(["security", "find-generic-password", "-s", SVC, "-a", ACCT, "-w"])
    tok = out.strip() if rc == 0 else ""
    return tok if tok.startswith("github_pat_") else None


def probe() -> dict:
    tok = _keychain_token()
    if not tok:
        return {"status": "missing", "http": None}
    cfg = f'header = "Authorization: Bearer {tok}"\nheader = "Accept: application/vnd.github+json"\n'
    rc, out, _ = _run_in(["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "20", "-K", "-",
                          f"https://api.github.com/repos/{REPO}"], input=cfg)
    code = (out or "").strip()
    if code == "200":
        return {"status": "ok", "http": 200}
    if code in ("401", "403", "404"):
        return {"status": "invalid", "http": int(code)}
    return {"status": "unreachable", "http": int(code) if code.isdigit() else None}


def rule_holds(present: bool, paused: bool) -> bool:
    return paused == (not present)


async def reconcile(client) -> dict:
    p = probe()
    h = client.get_schedule_handle(SCHEDULE)
    paused = (await h.describe()).schedule.state.paused
    if p["status"] == "ok":
        if paused:
            await h.unpause(note="DEN Phase 1: PAT present and valid (owner 9 Dec 07:08)")
            return {"action": "unpaused", "pat": p, "paused": False}
        return {"action": "already_unpaused", "pat": p, "paused": False}
    if not paused:
        await h.pause(note=f"DEN PAT {p['status']}: schedule paused (rule: paused iff PAT missing)")
        return {"action": "paused_pat_missing" if p["status"] == "missing" else "paused_pat_not_ok", "pat": p, "paused": True}
    return {"action": "refused", "pat": p, "paused": True}


def reconcile_sync(client) -> dict:
    return asyncio.run(reconcile(client))


async def _main(argv):
    from .client import connect
    from .mask import mask
    import json
    c = await connect()
    if argv and argv[0] == "status":
        h = c.get_schedule_handle(SCHEDULE)
        paused = (await h.describe()).schedule.state.paused
        present = pat_present()
        r = {"schedule": SCHEDULE, "paused": paused, "pat_present": present, "rule_holds": rule_holds(present, paused), "probe": probe()}
    else:
        r = await reconcile(c)
    print(mask(json.dumps(r)))
    return 0 if r.get("action") in (None, "unpaused", "already_unpaused") and r.get("rule_holds", True) else 2


if __name__ == "__main__":
    import sys
    sys.exit(asyncio.run(_main(sys.argv[1:])))
