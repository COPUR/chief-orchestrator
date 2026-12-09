"""Deterministic export of the canonical (Postgres) event log to `.release/events.jsonl`, committed with each chief PR.
One line per event: {"seq","prev_hash","hash","body"} with sorted keys; same events -> byte-identical file in any store.
The chain is verifiable offline and the file is checked against the store (current / behind / diverged / broken)."""
from __future__ import annotations
import hashlib, json, pathlib, re
from . import events as E

SECRET_RES = {"github_pat": re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "ghp": re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
              "private_key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "aws": re.compile(r"AKIA[0-9A-Z]{16}"),
              "api_key": re.compile(r"\bsk-[A-Za-z0-9]{20,}")}


class ExportError(ValueError):
    pass


def _line(r):
    return json.dumps({"seq": r["seq"], "prev_hash": r["prev_hash"], "hash": r["hash"], "body": r["body"]}, sort_keys=True) + "\n"


def render(rows) -> str:
    return "".join(_line(r) for r in rows)


def _parse(text):
    rows = []
    for ln in text.splitlines():
        d = json.loads(ln)
        if not isinstance(d, dict) or set(d) != {"seq", "prev_hash", "hash", "body"}:
            raise ValueError("bad row")
        d["event"] = json.loads(d["body"]); rows.append(d)
    return rows


def verify_text(text) -> dict:
    try:
        rows = _parse(text)
    except ValueError:
        return {"ok": False, "count": 0, "broken_at": 1, "secrets": []}
    if not rows:
        return {"ok": False, "count": 0, "broken_at": 1, "secrets": []}
    ch = E.verify_chain(rows)
    secrets = sorted(k for k, rx in SECRET_RES.items() if rx.search(text))
    return {"ok": ch["ok"] and not secrets, "count": len(rows), "broken_at": ch["broken_at"], "secrets": secrets}


def _target(dest, rel):
    p = pathlib.PurePosixPath(rel)
    if p.is_absolute() or ".." in p.parts or not rel:
        raise ExportError(f"export file must be a relative path inside the worktree, got {rel!r}")
    return pathlib.Path(dest) / rel


def write(store, repo, dest, rel) -> dict:
    target = _target(dest, rel)
    rows = store.read(repo)
    if not rows:
        raise ExportError(f"{repo}: no events to export")
    text = render(rows)
    v = verify_text(text)
    if v["secrets"]:
        raise ExportError(f"{repo}: refusing to export, secret-like content in events: {v['secrets']}")
    if not v["ok"]:
        raise ExportError(f"{repo}: event chain is broken at {v['broken_at']}; refusing to export")
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists() or target.read_text() != text:
        target.write_text(text)
    return {"path": str(target), "count": len(rows), "head_hash": rows[-1]["hash"],
            "sha256": hashlib.sha256(text.encode()).hexdigest()}


def check(store, repo, path) -> dict:
    p = pathlib.Path(path)
    if not p.exists():
        return {"status": "missing", "path": str(p)}
    text = p.read_text(); v = verify_text(text)
    if not v["ok"]:
        return {"status": "broken", "path": str(p), "broken_at": v["broken_at"], "secrets": v["secrets"]}
    have = [json.loads(l) for l in text.splitlines()]
    rows = store.read(repo)
    n = len(have)
    same_prefix = n <= len(rows) and all(h["hash"] == r["hash"] for h, r in zip(have, rows))
    st = "diverged" if not same_prefix else "current" if n == len(rows) else "behind"
    return {"status": st, "path": str(p), "export_count": n, "store_count": len(rows)}
