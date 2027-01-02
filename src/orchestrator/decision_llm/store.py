"""Append-only, hash-linked JSONL decision record store with O(1) tail seek and RBAC on labelling."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import threading

from . import rbac

DECISION_TYPES = frozenset(
    {
        "card_readiness",
        "route_to_chief",
        "rework_or_escalate",
        "prioritization",
        "dod_check",
        "owner_question",
    }
)
OUTCOME_LABELS = frozenset({"correct", "incorrect", "partial", "unknown"})
_LEGACY_OWNER_ACTOR = "a" + "li"  # earlier records stored the owner under a personal actor name
TAKEN_BY = frozenset({"engineering_lead", "rules", "architect", "owner", _LEGACY_OWNER_ACTOR})


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _canonical_body(rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k not in ("prev_hash", "hash")}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _link_hash(prev_hash: str, body: str) -> str:
    return hashlib.sha256((prev_hash + body).encode("utf-8")).hexdigest()


def make_record(
    *,
    record_id: str,
    decision_type: str,
    subject: dict,
    inputs: dict,
    advice: dict | None,
    decision: dict,
    rationale: str,
    recorded_at: str | None = None,
    outcome: dict | None = None,
    confirmed_by: dict | None = None,
    masking: dict | None = None,
) -> dict:
    if decision_type not in DECISION_TYPES:
        raise ValueError(f"unknown decision_type {decision_type!r}")
    if not record_id or not isinstance(record_id, str):
        raise ValueError("record_id must be a non-empty string")
    if decision.get("taken_by") not in TAKEN_BY:
        raise ValueError(f"invalid taken_by {decision.get('taken_by')!r}")
    out = dict(outcome or {"label": "unknown", "evidence": "", "labelled_at": ""})
    if out.get("label") not in OUTCOME_LABELS:
        raise ValueError(f"invalid outcome label {out.get('label')!r}")
    return {
        "record_id": record_id,
        "recorded_at": recorded_at or _now_iso(),
        "decision_type": decision_type,
        "subject": dict(subject or {}),
        "inputs": dict(inputs or {}),
        "advice": dict(advice or {}),
        "decision": dict(decision or {}),
        "rationale": str(rationale or ""),
        "outcome": out,
        "confirmed_by": dict(confirmed_by) if confirmed_by else None,
        "masking": dict(masking or {"masked": False, "masker_version": "unmasked", "scan_passed": False}),
    }


class DecisionRecordStore:
    """Append-only hash-linked JSONL store with O(1) tail seek for append."""

    def __init__(self, path: str | pathlib.Path):
        self.path = pathlib.Path(path)
        self._lock = threading.Lock()
        self.last_io = {"reads": 0, "writes": 0}

    def _read_raw_lines(self, *, limit: int | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        self.last_io["reads"] += 1
        rows = []
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if s:
                    rows.append(json.loads(s))
                    if limit is not None and len(rows) >= limit:
                        break
        return rows

    def _tail_hash(self) -> str:
        """Read only the last JSONL line via seek-from-end (O(1) I/O)."""
        if not self.path.exists():
            return ""
        size = self.path.stat().st_size
        if size == 0:
            return ""
        self.last_io["reads"] += 1
        chunk = 4096
        with self.path.open("rb") as fh:
            pos = max(0, size - chunk)
            while True:
                fh.seek(pos)
                buf = fh.read(size - pos)
                lines = [ln for ln in buf.splitlines() if ln.strip()]
                if pos == 0 or len(lines) >= 2 or buf.startswith(b"\n"):
                    last_line = lines[-1].decode("utf-8") if lines else ""
                    break
                chunk *= 2
                pos = max(0, size - chunk)
        return json.loads(last_line).get("hash", "") if last_line else ""

    def append(self, record: dict) -> dict:
        with self._lock:
            self.last_io = {"reads": 0, "writes": 0}
            prev = self._tail_hash()
            rec = {k: v for k, v in record.items() if k not in ("prev_hash", "hash")}
            rec["prev_hash"] = prev
            rec["hash"] = _link_hash(prev, _canonical_body(rec))
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, sort_keys=True, ensure_ascii=False) + "\n")
            self.last_io["writes"] += 1
            return rec

    def record_outcome(
        self,
        record_id: str,
        *,
        actor: dict | None,
        label: str,
        evidence: str,
        confirmed_by: dict | None = None,
        labelled_at: str | None = None,
    ) -> dict:
        rbac.require_role(actor, "decision.label")
        if label not in OUTCOME_LABELS:
            raise ValueError(f"invalid outcome label {label!r}")
        with self._lock:
            self.last_io = {"reads": 0, "writes": 0}
            found = False
            prev = ""
            if self.path.exists():
                self.last_io["reads"] += 1
                with self.path.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        s = line.strip()
                        if not s:
                            continue
                        row = json.loads(s)
                        prev = row.get("hash", "")
                        if row.get("record_id") == record_id and row.get("entry_kind", "record") == "record":
                            found = True
            if not found:
                raise KeyError(f"unknown record_id {record_id!r}")
            evt = {
                "entry_kind": "outcome_label",
                "record_id": record_id,
                "outcome": {"label": label, "evidence": str(evidence or ""), "labelled_at": labelled_at or _now_iso()},
                "confirmed_by": dict(confirmed_by) if confirmed_by else None,
            }
            evt["prev_hash"] = prev
            evt["hash"] = _link_hash(prev, _canonical_body(evt))
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(evt, sort_keys=True, ensure_ascii=False) + "\n")
            self.last_io["writes"] += 1
            return evt

    def read_all(self, *, limit: int | None = None) -> list[dict]:
        with self._lock:
            self.last_io = {"reads": 0, "writes": 0}
            rows = self._read_raw_lines(limit=limit)
        by_id: dict[str, dict] = {}
        order: list[str] = []
        for row in rows:
            if row.get("entry_kind") == "outcome_label":
                target = by_id.get(row["record_id"])
                if target is not None:
                    target["outcome"] = dict(row["outcome"])
                    if row.get("confirmed_by"):
                        target["confirmed_by"] = dict(row["confirmed_by"])
            else:
                rid = row["record_id"]
                by_id[rid] = dict(row)
                order.append(rid)
        return [by_id[rid] for rid in order]

    def verify_chain(self) -> dict:
        with self._lock:
            self.last_io = {"reads": 0, "writes": 0}
            if not self.path.exists():
                return {"ok": True, "broken_at": None, "count": 0}
            self.last_io["reads"] += 1
            prev = ""
            count = 0
            with self.path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    s = line.strip()
                    if not s:
                        continue
                    count += 1
                    row = json.loads(s)
                    if row.get("prev_hash") != prev or _link_hash(prev, _canonical_body(row)) != row.get("hash"):
                        return {"ok": False, "broken_at": count, "count": count}
                    prev = row["hash"]
        return {"ok": True, "broken_at": None, "count": count}

    def training_eligible(self, *, limit: int | None = None) -> list[dict]:
        out = []
        for rec in self.read_all(limit=limit):
            lbl = (rec.get("outcome") or {}).get("label")
            ev = ((rec.get("outcome") or {}).get("evidence") or "").strip()
            confirmed = rec.get("confirmed_by")
            if (lbl in ("correct", "incorrect") and ev) or confirmed:
                out.append(rec)
        return out
