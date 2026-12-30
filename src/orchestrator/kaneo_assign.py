"""Assign-only Kaneo client for the orchestrator (Ali approved 9 Dec 2026 10:31 Dubai, relayed by Kai).

Kaneo's role model cannot express "assign-only" for us without an instance-admin session, so the scope is enforced
here, in the orchestrator's own Kaneo client:
  * operation allowlist: only GET /api/task/{taskId} (read the card to learn its project and current assignee) and
    PUT /api/task/assignee/{taskId}. Every other method/path is refused before any network call.
  * owner check: the new assignee must be the owner the runner expects for the card's project
    (config kaneo.expected_owners, keyed by Kaneo project id). Unassigning (null) is refused.
  * audit: every attempt (planned, assigned, noop, refused, failed) is appended to an orchestrator-side
    append-only, hash-chained JSONL record with card, old/new assignee, reason and timestamp. Kaneo itself also
    records an `assignee_changed` activity row for each applied assignment.
The API key is never stored in config or audit; it is read at call time from the orchestrator MCP container env.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import re
import subprocess
import urllib.error
import urllib.request

from . import config as _config

_ID = r"[A-Za-z0-9_-]+"


class OperationRefused(PermissionError):
    """The Kaneo operation is not on the assign-only allowlist."""


class AssigneeRefused(PermissionError):
    """The requested assignee is not the owner the runner expects for this card's project."""


def _compile(template: str) -> re.Pattern:
    parts = re.split(r"(\{[a-zA-Z_]+\})", template)
    rx = "".join(f"(?P<{p[1:-1]}>{_ID})" if p.startswith("{") else re.escape(p) for p in parts)
    return re.compile("^" + rx + "$")


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _canon(rec: dict) -> bytes:
    return json.dumps({k: v for k, v in rec.items() if k != "hash"}, sort_keys=True, separators=(",", ":")).encode()


def _last_hash(path: pathlib.Path) -> str:
    if not path.exists():
        return "0" * 64
    last = ""
    for line in path.read_text().splitlines():
        if line.strip():
            last = line
    return json.loads(last)["hash"] if last else "0" * 64


def append_audit(path: pathlib.Path, rec: dict) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = dict(rec)
    rec["prev_hash"] = _last_hash(path)
    rec["hash"] = hashlib.sha256(rec["prev_hash"].encode() + _canon(rec)).hexdigest()
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(rec, sort_keys=True) + "\n")
    return rec


def verify_audit_chain(path: pathlib.Path) -> bool:
    prev = "0" * 64
    if not path.exists():
        return True
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("prev_hash") != prev:
            return False
        if hashlib.sha256(prev.encode() + _canon(rec)).hexdigest() != rec.get("hash"):
            return False
        prev = rec["hash"]
    return True


def container_transport(cfg: dict):
    """HTTP transport executed inside the orchestrator MCP container, which holds the orchestrator's Kaneo API key
    in its environment. The key never leaves the container and is never logged."""
    k = cfg["kaneo"]
    container = k["container"]

    def call(method, path, body=None):
        script = (
            "const k=process.env.KANEO_API_KEY,b=process.env.KANEO_API_URL;"
            "let s='';process.stdin.on('data',d=>s+=d).on('end',async()=>{"
            "const q=JSON.parse(s);const o={method:q.method,headers:{'x-api-key':k,'content-type':'application/json'}};"
            "if(q.body!==null&&q.body!==undefined)o.body=JSON.stringify(q.body);"
            "const r=await fetch(b+q.path,o);const t=await r.text();"
            "process.stdout.write(JSON.stringify({status:r.status,text:t}));});"
        )
        p = subprocess.run(["docker", "exec", "-i", container, "node", "-e", script],
                           input=json.dumps({"method": method, "path": path, "body": body}),
                           capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise RuntimeError(f"kaneo transport failed: {p.stderr[-200:]}")
        out = json.loads(p.stdout)
        try:
            payload = json.loads(out["text"]) if out["text"] else {}
        except ValueError:
            payload = {"raw": out["text"][:200]}
        return out["status"], payload

    return call


class AssignOnlyKaneoClient:
    def __init__(self, cfg: dict, transport=None):
        self.cfg = cfg
        self.k = cfg["kaneo"]
        self.allow = [(o["method"].upper(), _compile(o["path"])) for o in self.k["allowed_operations"]]
        self.transport = transport or container_transport(cfg)
        self.audit_path = pathlib.Path(os.path.expanduser(self.k["audit_file"]))
        if not self.audit_path.is_absolute():
            self.audit_path = _config.ROOT / self.audit_path

    # ---- allowlist -------------------------------------------------------------------------------
    def _check_allowed(self, method: str, path: str):
        m = method.upper()
        clean = path.split("?", 1)[0]
        for am, rx in self.allow:
            if am == m and rx.match(clean):
                return
        raise OperationRefused(f"refused: {m} {clean} is not on the orchestrator assign-only allowlist")

    def request(self, method: str, path: str, body=None):
        self._check_allowed(method, path)
        return self.transport(method.upper(), path, body)

    # ---- assign ----------------------------------------------------------------------------------
    def _audit(self, **rec):
        rec.setdefault("at", _now())
        rec.setdefault("actor", "orchestrator-agent")
        return append_audit(self.audit_path, rec)

    def assign(self, task_id: str, assignee_user_id: str | None, reason: str, dry_run: bool = False) -> dict:
        if not re.fullmatch(_ID, task_id or ""):
            raise OperationRefused("invalid task id")
        status, task = self.request("GET", f"/api/task/{task_id}")
        if status != 200:
            self._audit(card="?", task_id=task_id, old_assignee=None, new_assignee=assignee_user_id,
                        reason=reason, result="failed", detail=f"GET task HTTP {status}")
            return {"result": "failed", "detail": f"GET task HTTP {status}"}
        project_id = task.get("projectId")
        owner = self.k["expected_owners"].get(project_id)
        slug = owner["project"] if owner else "?"
        card = f"{slug}-{task.get('number')}"
        old = task.get("assigneeId") or task.get("userId")
        base = dict(card=card, task_id=task_id, project_id=project_id, old_assignee=old,
                    new_assignee=assignee_user_id, reason=reason)
        if owner is None:
            self._audit(**base, result="refused-no-owner-mapping")
            raise AssigneeRefused(f"refused: no expected-owner mapping for project {project_id}")
        if not assignee_user_id or assignee_user_id != owner["user_id"]:
            self._audit(**base, result="refused-not-expected-owner", expected_owner=owner["user_id"])
            raise AssigneeRefused(f"refused: {assignee_user_id!r} is not the expected owner of {card} ({owner['agent']})")
        if old == assignee_user_id:
            self._audit(**base, result="noop-already-expected-owner")
            return {"result": "noop-already-expected-owner", "card": card}
        if dry_run:
            self._audit(**base, result="planned")
            return {"result": "planned", "card": card, "new_assignee": assignee_user_id}
        st, resp = self.request("PUT", f"/api/task/assignee/{task_id}", {"userId": assignee_user_id})
        if st != 200:
            msg = resp.get("message") if isinstance(resp, dict) else str(resp)
            self._audit(**base, result="failed", detail=f"PUT assignee HTTP {st}: {msg}")
            return {"result": "failed", "card": card, "detail": f"HTTP {st}: {msg}"}
        self._audit(**base, result="assigned")
        return {"result": "assigned", "card": card, "old_assignee": old, "new_assignee": assignee_user_id}


class ProjectRefused(PermissionError):
    """The Kaneo project is not one of the orchestrator's configured projects (kaneo.expected_owners)."""


class KaneoClient(AssignOnlyKaneoClient):
    """The orchestrator's Kaneo client, widened by Ali on 9 Dec 2026 15:31 Dubai (step C): besides the assign-only
    operations it may list a configured project's cards, create a card, post a comment and move a card's status.
    The extra operations are allowlisted only while kaneo.writes_enabled is true; every write targets a project in
    kaneo.expected_owners (checked by reading the card first), honours dry_run and is appended to the hash-chained audit."""

    def __init__(self, cfg: dict, transport=None):
        super().__init__(cfg, transport)
        if self.k.get("writes_enabled") is True:
            self.allow += [(o["method"].upper(), _compile(o["path"])) for o in self.k.get("write_operations", [])]

    def project_id(self, slug: str) -> str:
        for pid, o in self.k["expected_owners"].items():
            if str(o["project"]).upper() == str(slug).upper():
                return pid
        raise ProjectRefused(f"refused: Kaneo project {slug!r} is not configured for the orchestrator")

    def _card_project(self, task_id: str) -> tuple:
        if not re.fullmatch(_ID, task_id or ""):
            raise OperationRefused("invalid task id")
        st, task = self.request("GET", f"/api/task/{task_id}")
        owner = self.k["expected_owners"].get(task.get("projectId")) if st == 200 and isinstance(task, dict) else None
        if owner is None:
            self._audit(card="?", task_id=task_id, result="refused-project-not-configured", detail=f"GET task HTTP {st}")
            raise ProjectRefused(f"refused: card {task_id} is not in a configured Kaneo project")
        return f"{owner['project']}-{task.get('number')}", task

    def list_tasks(self, slug: str, statuses) -> list:
        """Every card of the given statuses, paged per status (Kaneo returns only 50 cards when no limit is given)."""
        pid = self.project_id(slug)
        limit, max_pages = int(self.k.get("list_page_limit", 100)), int(self.k.get("list_max_pages", 50))
        out, seen = [], set()
        for status in statuses:
            if not re.fullmatch(r"[a-z0-9-]{1,40}", str(status)):
                raise OperationRefused("invalid status slug")
            for page in range(1, max_pages + 1):
                st, doc = self.request("GET", f"/api/task/tasks/{pid}?status={status}&limit={limit}&page={page}")
                if st != 200:
                    raise RuntimeError(f"kaneo list failed: HTTP {st}")
                d = doc.get("data", doc) if isinstance(doc, dict) else {}
                got = 0
                for col in d.get("columns") or []:
                    if col.get("slug") != status:
                        continue
                    for t in col.get("tasks") or []:
                        got += 1
                        if t["id"] in seen:
                            continue
                        seen.add(t["id"])
                        out.append({"id": t["id"], "number": t.get("number"), "title": t.get("title") or "", "description": t.get("description") or "",
                                    "status": col["slug"], "slug": str(slug).upper(), "assignee": t.get("assigneeId") or t.get("userId")})
                if got < limit:
                    break
        return out

    def _write(self, base: dict, ok_result: str, dry_run: bool, method: str, path: str, body: dict, extra=None):
        if dry_run:
            self._audit(**base, result="planned")
            return {"result": "planned", **base}
        st, resp = self.request(method, path, body)
        if st not in (200, 201):
            msg = resp.get("message") if isinstance(resp, dict) else str(resp)
            self._audit(**base, result="failed", detail=f"HTTP {st}: {msg}"[:300])
            return {"result": "failed", **base, "detail": f"HTTP {st}"}
        more = extra(resp) if extra else {}
        self._audit(**base, **more, result=ok_result)
        return {"result": ok_result, **base, **more}

    def comment(self, task_id: str, body: str, dry_run: bool = False, card=None) -> dict:
        key, _ = self._card_project(task_id)
        text = str(body)[:10000]
        return self._write({"card": key, "task_id": task_id, "op": "comment", "chars": len(text)}, "commented", dry_run,
                           "POST", f"/api/comment/{task_id}", {"content": text})

    def set_status(self, task_id: str, status: str, dry_run: bool = False, card=None) -> dict:
        if not re.fullmatch(r"[a-z0-9-]{1,40}", status or ""):
            raise OperationRefused("invalid status slug")
        key, task = self._card_project(task_id)
        lcfg = (self.cfg.get("locks") or {}) if hasattr(self, "cfg") and isinstance(self.cfg, dict) else {}
        if lcfg.get("enabled") and not dry_run:
            from . import locks as _locks
            lm = _locks.LockManager(lcfg)
            with lm.hold(_locks.resources.kaneo_status(key), f"kaneo:{key}"):
                return self._write({"card": key, "task_id": task_id, "op": "status", "from": task.get("status"), "to": status}, "moved", dry_run,
                                   "PUT", f"/api/task/status/{task_id}", {"status": status})
        return self._write({"card": key, "task_id": task_id, "op": "status", "from": task.get("status"), "to": status}, "moved", dry_run,
                           "PUT", f"/api/task/status/{task_id}", {"status": status})

    def create_task(self, slug: str, title: str, description: str, status: str = "to-do", user_id=None, dry_run: bool = False) -> dict:
        pid = self.project_id(slug)
        body = {"title": str(title)[:200], "description": str(description)[:20000], "status": status, "priority": "no-priority"}
        if user_id:
            body["userId"] = user_id
        r = self._write({"project": str(slug).upper(), "op": "create", "title": body["title"][:120]}, "created", dry_run, "POST",
                        f"/api/task/{pid}", body, extra=lambda resp: {"card": f"{str(slug).upper()}-{resp.get('number')}", "task_id": resp.get("id")})
        if r["result"] == "created":
            return {"result": "created", "card": r["card"], "task_id": r["task_id"]}
        return {"result": r["result"], "card": None, "task_id": None}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Assign-only Kaneo client (orchestrator)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("assign")
    a.add_argument("--task-id", required=True)
    a.add_argument("--assignee", required=True)
    a.add_argument("--reason", default="runner expected owner")
    a.add_argument("--dry-run", action="store_true")
    sub.add_parser("verify-audit")
    ns = ap.parse_args(argv)
    c = _config.cfg()
    client = AssignOnlyKaneoClient(c)
    if ns.cmd == "verify-audit":
        ok = verify_audit_chain(client.audit_path)
        print(json.dumps({"audit_file": str(client.audit_path), "chain_ok": ok}))
        return 0 if ok else 1
    try:
        r = client.assign(ns.task_id, ns.assignee, ns.reason, dry_run=ns.dry_run)
    except (OperationRefused, AssigneeRefused) as e:
        print(json.dumps({"result": "refused", "detail": str(e)}))
        return 2
    print(json.dumps(r))
    return 0 if r["result"] in ("assigned", "planned", "noop-already-expected-owner") else 1


if __name__ == "__main__":
    raise SystemExit(main())
