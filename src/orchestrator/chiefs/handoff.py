"""Agent handoff & protected-artifact non-deletion guard (DDD Bounded Context: Chief Lifecycle Continuity).

Ali, 9 Dec 12:08 & 10 Dec 2026: Methodology, skills, rules, briefs, ADRs and conversation history must NEVER be
deleted. Unneeded agents can only be retired with a SHA-256 sealed handoff record preserving decisions, finished/remaining
items and protected paths."""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import re
import threading
import time

from .. import kaneo_assign as KA
from ..mask import mask

AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


class HandoffError(ValueError):
    """Raised when an agent retirement handoff is incomplete or invalid."""


class ProtectedArtifactError(PermissionError):
    """Raised when an operation attempts to delete a protected methodology or history artifact."""


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds")


class AgentHandoffGuard:
    def __init__(self, store_dir, protected_paths: list[str] | tuple[str, ...], clock=time.time):
        self.root = pathlib.Path(store_dir)
        self.protected = tuple(str(p).strip().lower() for p in protected_paths if str(p).strip())
        self.clock = clock
        self.index_path = self.root / "handoffs.json"
        self.audit_path = self.root / "audit.jsonl"
        self._tl = threading.Lock()

    @classmethod
    def from_config(cls, c: dict, store_dir=None, clock=time.time) -> "AgentHandoffGuard":
        vf = c["verification"]
        return cls(store_dir or vf["handoff_dir"], vf["protected_paths"], clock=clock)

    def validate_deletion_target(self, target_path: str) -> bool:
        norm = str(target_path or "").replace("\\", "/").strip().lower()
        if not norm:
            raise ProtectedArtifactError("empty deletion target refused")
        parts = [p for p in norm.split("/") if p]
        for prot in self.protected:
            if norm == prot or prot in parts or norm.endswith("/" + prot) or f"/{prot}/" in f"/{norm}/":
                raise ProtectedArtifactError(
                    f"refusing deletion of protected methodology/history artifact {target_path!r} (matched {prot!r})"
                )
        return True

    @contextlib.contextmanager
    def _tx(self, write=True):
        self.root.mkdir(parents=True, exist_ok=True)
        with self._tl, open(self.root / ".lock", "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                doc = json.loads(self.index_path.read_text()) if self.index_path.exists() else {"agents": {}}
                doc.setdefault("agents", {})
                yield doc
                if write:
                    tmp = self.index_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(doc, indent=1, sort_keys=True))
                    os.replace(tmp, self.index_path)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def retire_agent(
        self,
        agent_id: str,
        summary: str,
        decisions: list[str],
        finished: list[str],
        remaining: list[str],
        preserved_paths: list[str] | None = None,
        by: str = "orchestrator",
    ) -> dict:
        aid = str(agent_id or "").strip()
        if not AGENT_ID_RE.match(aid):
            raise HandoffError(f"invalid agent_id {agent_id!r}")
        clean_summary = mask(str(summary or "").strip())
        if not clean_summary:
            raise HandoffError("handoff summary is required before retiring an agent")
        if not isinstance(decisions, list) or not decisions:
            raise HandoffError("handoff decisions list must be non-empty")
        if not isinstance(finished, list) or not isinstance(remaining, list):
            raise HandoffError("finished and remaining must be lists")
        payload = {
            "agent_id": aid,
            "summary": clean_summary,
            "decisions": [mask(str(x)) for x in decisions],
            "finished": [mask(str(x)) for x in finished],
            "remaining": [mask(str(x)) for x in remaining],
            "preserved_paths": list(preserved_paths or self.protected),
            "retired_at": _iso(self.clock()),
            "retired_by": mask(by),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(canonical).hexdigest()
        record = {**payload, "sha256": digest}
        with self._tx() as d:
            d["agents"][aid] = record
        KA.append_audit(self.audit_path, {"event": "agent_retired", "by": mask(by), "agent_id": aid,
                                          "sha256": digest, "at": payload["retired_at"]})
        return record

    def verify_handoff(self, agent_id: str) -> dict:
        with self._tx(write=False) as d:
            rec = d["agents"].get(agent_id)
        if not rec:
            return {"valid": False, "reason": "handoff not found"}
        body = {k: v for k, v in rec.items() if k != "sha256"}
        expected = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {"valid": rec.get("sha256") == expected, "agent_id": agent_id, "sha256": rec.get("sha256")}

    def list_handoffs(self) -> list[dict]:
        with self._tx(write=False) as d:
            return [dict(v) for _, v in sorted(d["agents"].items())]
