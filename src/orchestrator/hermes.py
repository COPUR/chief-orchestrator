"""Hermes API-first work distribution & bounded 24h GUI fallback bridge (DDD Bounded Context).

Ali, 10 Dec 2026: API is the primary delivery path (127.0.0.1:8770 / /api/hermes/dispatch). Bounded desktop GUI fallback
is allowed ONLY when the API delivery fails, with fallback_reason set, allowed_apps subset of {Antigravity,
Antigravity IDE, Docker Desktop}, and allowlist_ttl_s <= 86400 (24h). Secrets are always masked via mask.py and every
state transition is recorded in an append-only hash-chained audit log (hermes/audit.jsonl)."""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import threading
import time

from . import config as C, kaneo_assign as KA
from .intake import gherkin_lint as GL
from .mask import mask

WORK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
CHIEF_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,40}$")
FAMILY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,15}$")
ALLOWED_DESKTOP_APPS = ("Antigravity", "Antigravity IDE", "Docker Desktop")
RECEIPT_STATES = ("delivered", "failed", "blocked", "expired")
MAX_ALLOWLIST_TTL_S = 86400


class HermesError(ValueError):
    """Domain validation or state error for Hermes work distribution."""


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds")


def _mask_obj(val):
    if isinstance(val, str):
        return mask(val)
    if isinstance(val, list):
        return [_mask_obj(x) for x in val]
    if isinstance(val, dict):
        return {k: _mask_obj(v) for k, v in val.items()}
    return val


@dataclasses.dataclass(frozen=True)
class BoundedDesktopPolicy:
    """Bounded desktop allowlist: at most 3 approved apps and at most 24h TTL."""

    allowed_apps: tuple[str, ...]
    max_ttl_s: int = MAX_ALLOWLIST_TTL_S
    fallback_gui_enabled: bool = True

    def validate(self, apps: list[str] | tuple[str, ...], ttl_s: int) -> tuple[str, ...]:
        if not isinstance(ttl_s, int) or isinstance(ttl_s, bool) or not (1 <= ttl_s <= self.max_ttl_s):
            raise HermesError(f"allowlist_ttl_s must be 1..{self.max_ttl_s}")
        if not isinstance(apps, (list, tuple)) or not apps:
            raise HermesError("allowed_apps must be a non-empty list")
        bad = [a for a in apps if a not in set(self.allowed_apps)]
        if bad:
            raise HermesError(f"allowed_apps contains disallowed apps {bad}; allowed: {list(self.allowed_apps)}")
        return tuple(dict.fromkeys(str(a) for a in apps))


@dataclasses.dataclass(frozen=True)
class HermesOrder:
    work_id: str
    chief: str
    family: str
    command: str
    acceptance: str
    kpis: tuple[dict, ...]
    context: str = ""
    allowed_apps: tuple[str, ...] = ALLOWED_DESKTOP_APPS
    allowlist_ttl_s: int = MAX_ALLOWLIST_TTL_S
    fallback_reason: str = ""
    deadline: str = ""
    guardrails: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict, policy: BoundedDesktopPolicy) -> "HermesOrder":
        if not isinstance(raw, dict):
            raise HermesError("order payload must be a JSON object")
        wid = str(raw.get("work_id") or "").strip()
        if not WORK_ID_RE.match(wid):
            raise HermesError(f"invalid work_id {wid!r}")
        chief = str(raw.get("chief") or "").strip()
        if not CHIEF_RE.match(chief):
            raise HermesError(f"invalid chief {chief!r}")
        family = str(raw.get("family") or "").strip()
        if not FAMILY_RE.match(family):
            raise HermesError(f"invalid family {family!r}")
        command = mask(str(raw.get("command") or "").strip())
        if not command:
            raise HermesError("command is required")
        acceptance = mask(str(raw.get("acceptance") or ""))
        lint = GL.lint(acceptance)
        if not lint["ok"]:
            raise HermesError("acceptance must be a valid Gherkin feature: " + "; ".join(lint["errors"]))
        kpis = raw.get("kpis")
        if not isinstance(kpis, list) or not kpis or not all(
            isinstance(k, dict) and k.get("measure") and k.get("op") and "target" in k for k in kpis
        ):
            raise HermesError("kpis must be a non-empty list of {measure, op, target}")
        apps = policy.validate(raw.get("allowed_apps", list(policy.allowed_apps)),
                               raw.get("allowlist_ttl_s", policy.max_ttl_s))
        guardrails = tuple(mask(str(g)) for g in (raw.get("guardrails") or ()) if str(g).strip())
        return cls(
            work_id=wid,
            chief=chief,
            family=family,
            command=command,
            acceptance=acceptance,
            kpis=tuple(_mask_obj(k) for k in kpis),
            context=mask(str(raw.get("context") or "")),
            allowed_apps=apps,
            allowlist_ttl_s=int(raw.get("allowlist_ttl_s", policy.max_ttl_s)),
            fallback_reason=mask(str(raw.get("fallback_reason") or "").strip()),
            deadline=mask(str(raw.get("deadline") or "").strip()),
            guardrails=guardrails,
        )

    def to_dict(self) -> dict:
        return {
            "work_id": self.work_id,
            "chief": self.chief,
            "family": self.family,
            "command": self.command,
            "context": self.context,
            "acceptance": self.acceptance,
            "kpis": list(self.kpis),
            "allowed_apps": list(self.allowed_apps),
            "allowlist_ttl_s": self.allowlist_ttl_s,
            "fallback_reason": self.fallback_reason,
            "deadline": self.deadline,
            "guardrails": list(self.guardrails),
        }


class HermesBridge:
    """Aggregate managing Hermes work orders, API-first dispatch, bounded GUI fallback and receipts."""

    def __init__(self, root, policy: BoundedDesktopPolicy, api_sender=None, gui_sender=None, clock=time.time):
        self.root = pathlib.Path(root)
        self.policy = policy
        self.api_sender = api_sender or (lambda order: {"status": "delivered", "detail": "queued_for_api"})
        self.gui_sender = gui_sender
        self.clock = clock
        self.orders_path = self.root / "orders.json"
        self.audit_path = self.root / "audit.jsonl"
        self._tl = threading.Lock()

    @classmethod
    def from_config(cls, c: dict, api_sender=None, gui_sender=None, clock=time.time) -> "HermesBridge":
        hm = c["hermes"]
        policy = BoundedDesktopPolicy(
            allowed_apps=tuple(hm["allowed_apps"]),
            max_ttl_s=int(hm["max_allowlist_ttl_s"]),
            fallback_gui_enabled=bool(hm["fallback_gui_enabled"]),
        )
        return cls(hm["store_dir"], policy, api_sender=api_sender, gui_sender=gui_sender, clock=clock)

    @contextlib.contextmanager
    def _tx(self, write=True):
        self.root.mkdir(parents=True, exist_ok=True)
        with self._tl, open(self.root / ".lock", "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                doc = self._read()
                yield doc
                if write:
                    tmp = self.orders_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(doc, indent=1, sort_keys=True))
                    os.replace(tmp, self.orders_path)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _read(self) -> dict:
        if not self.orders_path.exists():
            return {"orders": {}}
        try:
            d = json.loads(self.orders_path.read_text())
        except ValueError as e:
            raise HermesError(f"hermes store is corrupt: {e}")
        d.setdefault("orders", {})
        return d

    def _audit(self, event: str, actor: str, **kw) -> None:
        KA.append_audit(self.audit_path, _mask_obj({"event": event, "by": actor, "at": _iso(self.clock()), **kw}))

    def dispatch(self, raw_order: dict, actor: str = "orchestrator") -> dict:
        order = HermesOrder.from_dict(raw_order, self.policy)
        now = self.clock()
        expires_at = _iso(now + order.allowlist_ttl_s)
        path_used, status, detail = "api", "delivered", ""
        try:
            res = self.api_sender(order.to_dict()) or {}
            status = str(res.get("status") or "delivered")
            detail = mask(str(res.get("detail") or "accepted via API"))
        except Exception as api_err:
            api_msg = mask(f"{type(api_err).__name__}: {api_err}")
            if not self.policy.fallback_gui_enabled or self.gui_sender is None:
                path_used, status, detail = "none", "failed", f"api_failed ({api_msg}); gui_fallback_disabled"
            elif not order.fallback_reason:
                raise HermesError("fallback_reason is required when API delivery fails and GUI fallback is used")
            else:
                try:
                    gres = self.gui_sender(order.to_dict()) or {}
                    path_used = "gui"
                    status = str(gres.get("status") or "delivered")
                    detail = mask(str(gres.get("detail") or f"delivered via bounded GUI ({order.fallback_reason})"))
                except Exception as gui_err:
                    path_used = "gui"
                    status = "blocked"
                    detail = mask(f"gui_failed: {type(gui_err).__name__}: {gui_err}")

        if status not in RECEIPT_STATES:
            status = "failed"
        rec = {
            **order.to_dict(),
            "path_used": path_used,
            "status": status,
            "detail": detail,
            "created_at": _iso(now),
            "updated_at": _iso(now),
            "expires_at_ts": now + order.allowlist_ttl_s,
            "expires_at": expires_at,
            "receipts": [{"status": status, "path_used": path_used, "detail": detail, "by": mask(actor), "at": _iso(now)}],
        }
        with self._tx() as d:
            d["orders"][order.work_id] = rec
        self._audit("hermes_dispatch", mask(actor), work_id=order.work_id, chief=order.chief,
                    family=order.family, path_used=path_used, status=status)
        return dict(rec)

    def record_receipt(self, work_id: str, status: str, detail: str = "", actor: str = "hermes") -> dict:
        if status not in RECEIPT_STATES:
            raise HermesError(f"status must be one of {RECEIPT_STATES}")
        now = self.clock()
        receipt = {"status": status, "detail": mask(str(detail)), "by": mask(actor), "at": _iso(now)}
        with self._tx() as d:
            rec = d["orders"].get(work_id)
            if not rec:
                raise HermesError(f"unknown work_id {work_id!r}")
            rec["status"] = status
            rec["detail"] = receipt["detail"]
            rec["updated_at"] = _iso(now)
            rec.setdefault("receipts", []).append(receipt)
        self._audit("hermes_receipt", mask(actor), work_id=work_id, status=status)
        return receipt

    def expire_stale_orders(self) -> list[str]:
        now = self.clock()
        expired: list[str] = []
        with self._tx() as d:
            for wid, rec in d["orders"].items():
                if rec["status"] in ("delivered", "blocked") and now > float(rec.get("expires_at_ts", 0)):
                    rec["status"] = "expired"
                    rec["updated_at"] = _iso(now)
                    rec.setdefault("receipts", []).append(
                        {"status": "expired", "detail": "allowlist_ttl_s elapsed", "by": "orchestrator", "at": _iso(now)}
                    )
                    expired.append(wid)
        for wid in expired:
            self._audit("hermes_expired", "orchestrator", work_id=wid)
        return sorted(expired)

    def get_order(self, work_id: str) -> dict | None:
        with self._tx(write=False) as d:
            rec = d["orders"].get(work_id)
            return dict(rec) if rec else None

    def list_orders(self, chief: str | None = None, status: str | None = None) -> list[dict]:
        with self._tx(write=False) as d:
            items = list(d["orders"].values())
        return [
            dict(r) for r in sorted(items, key=lambda x: x["created_at"], reverse=True)
            if (chief is None or r["chief"] == chief) and (status is None or r["status"] == status)
        ]
