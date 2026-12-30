"""Append-only agent-economics routing ledger in VM Postgres (owner requirement, 27-28 Dec 2026).

Production sink for per-dispatch model/effort routing records. Access goes through
`docker exec psql` on the existing Postgres container, the same no-new-dependency pattern as
`events.PgStore`. Values travel only as psql variables, never interpolated into SQL text.
The JSONL `model_routing.AgentEconomicsLedger` remains a test double only.
"""

from __future__ import annotations

import datetime as _dt
import pathlib
import json
import os
import re
import subprocess
from typing import Any, Mapping

from .mask import mask as _mask_text

SCHEMA_RE = re.compile(r"^agent_economics(_t[a-z0-9]+)?$")
FORBIDDEN_DBS = frozenset({"temporal", "temporal_visibility", "kaneo", "postgres"})

# Columns persisted per dispatch. Unknown values stay NULL; nothing is invented.
COLUMNS: tuple[str, ...] = (
    "dispatch_key",
    "dispatched_at",
    "family",
    "card_key",
    "workflow_id",
    "run_id",
    "attempt_key",
    "role",
    "band",
    "model",
    "resolved_model",
    "provider",
    "effort",
    "thinking_mode",
    "thinking_budget",
    "tier",
    "capability_tier",
    "rework_round",
    "escalated",
    "debt_escalation",
    "debt_ids",
    "units",
    "tokens",
    "estimated_cost",
    "cost_basis",
    "rationale",
    "prompt_sha256",
    "status",
    "event",
    "reason",
    "backfilled",
    "backfill_source",
)

_INT_COLS = {"thinking_budget", "rework_round", "tokens"}
_NUM_COLS = {"units", "estimated_cost"}
_BOOL_COLS = {"escalated", "debt_escalation", "backfilled"}
_TS_COLS = {"dispatched_at"}
_JSON_COLS = {"debt_ids"}

_DROP_KEYS = {
    "prompt", "prompt_text", "prompt_body", "order_path", "source_order_path", "result_path", "order",
    "result", "command", "cmd",
}
_PATH_RE = re.compile(r"(?:/home/[^\s\"']+|/opt/[^\s\"']+|/Users/[^\s\"']+|~/[^\s\"']+)")


class LedgerError(RuntimeError):
    """Postgres ledger unavailable or rejected a statement."""


class RoutingLedgerWriteError(RuntimeError):
    """Fail-closed: the routing record could not be persisted before dispatch."""


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    s = _mask_text(str(value))
    return _PATH_RE.sub("[path]", s)


def normalize_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Project a routing decision onto ledger columns; drop prompt bodies and filesystem paths."""
    src = {k: v for k, v in dict(record).items() if k not in _DROP_KEYS}
    out: dict[str, Any] = {}
    resolved = src.get("resolved_model") or src.get("concrete_model")
    src["resolved_model"] = resolved
    if src.get("estimated_cost") is None and src.get("estimated_cost_per_step") is not None:
        src["estimated_cost"] = src.get("estimated_cost_per_step")
        src.setdefault("cost_basis", "routing_table_estimate_per_step")
    if src.get("dispatched_at") is None:
        src["dispatched_at"] = src.get("updated_at")
    for col in COLUMNS:
        v = src.get(col)
        if col == "backfilled":
            out[col] = bool(v) if v is not None else False
            continue
        if v is None or v == "":
            out[col] = None
            continue
        if col in _INT_COLS:
            try:
                out[col] = int(v)
            except (TypeError, ValueError):
                out[col] = None
        elif col in _NUM_COLS:
            try:
                out[col] = float(v)
            except (TypeError, ValueError):
                out[col] = None
        elif col in _BOOL_COLS:
            out[col] = bool(v)
        elif col in _JSON_COLS:
            out[col] = list(v) if isinstance(v, (list, tuple)) else [str(v)]
        else:
            out[col] = _clean_text(v)
    if not out.get("dispatch_key"):
        parts = [
            str(src.get("workflow_id") or ""),
            str(src.get("run_id") or ""),
            str(src.get("family") or ""),
            str(src.get("card_key") or ""),
            str(src.get("attempt_key") or ""),
            str(src.get("event") or "routing_decision"),
        ]
        if out.get("backfilled"):
            parts.append("backfill")
        out["dispatch_key"] = "|".join(parts)
    return out


def _sql_type(col: str) -> str:
    if col in _INT_COLS:
        return "bigint"
    if col in _NUM_COLS:
        return "double precision"
    if col in _BOOL_COLS:
        return "boolean"
    if col in _TS_COLS:
        return "timestamptz"
    if col in _JSON_COLS:
        return "jsonb"
    return "text"


class PgAgentEconomicsLedger:
    """Insert-only ledger `agent_economics.routing_ledger` (trigger rejects UPDATE/DELETE/TRUNCATE)."""

    def __init__(
        self,
        *,
        schema: str | None = None,
        container: str | None = None,
        db: str | None = None,
        user: str | None = None,
    ) -> None:
        self.schema = schema or os.environ.get("AGENT_ECONOMICS_PG_SCHEMA", "").strip() or "agent_economics"
        if not SCHEMA_RE.match(self.schema):
            raise LedgerError(f"invalid agent economics schema name {self.schema!r}")
        # Dedicated database + least-privilege writer role. Never the Temporal / Kaneo databases.
        self.container = container or os.environ.get("AGENT_ECONOMICS_PG_CONTAINER", "").strip() or "ah-postgres"
        self.db = db or os.environ.get("AGENT_ECONOMICS_PG_DB", "").strip() or "agent_economics"
        self.user = user or os.environ.get("AGENT_ECONOMICS_PG_USER", "").strip() or "agent_economics_writer"
        if self.db in FORBIDDEN_DBS or self.db.startswith("acc_temporal"):
            raise LedgerError(f"refuse ledger database {self.db!r}: the ledger lives in its own agent_economics database")
        self.path = f"postgres:{self.schema}.routing_ledger"

    def _psql(self, sql: str, variables: Mapping[str, str] | None = None, timeout: int = 60) -> str:
        cmd = ["docker", "exec", "-i", self.container, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", self.user,
               "-d", self.db, "-At", "-F", "\x1f"]
        for k, v in (variables or {}).items():
            cmd += ["-v", f"{k}={v}"]
        try:
            p = subprocess.run(cmd, input=sql, text=True, capture_output=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise LedgerError(f"psql unavailable: {type(exc).__name__}") from exc
        if (
            p.returncode != 0
            and "No such container" in p.stderr
            and self.container != "ah-postgres"
            and not os.environ.get("AGENT_ECONOMICS_PG_CONTAINER")
        ):
            # Repo default config names a compose container that does not exist on the VM.
            self.container = "ah-postgres"
            return self._psql(sql, variables, timeout)
        if p.returncode != 0:
            msg = p.stderr.strip()[-300:]
            raise LedgerError(("append-only: " if "append-only" in msg else "psql failed: ") + msg)
        return p.stdout

    def ensure_schema(self) -> None:
        s = self.schema
        cols = ",\n  ".join(f"{c} {_sql_type(c)}" for c in COLUMNS if c != "dispatch_key")
        self._psql(f"""
create schema if not exists {s};
create table if not exists {s}.routing_ledger (
  id bigserial primary key,
  dispatch_key text not null unique,
  {cols},
  recorded_at timestamptz not null default now()
);
alter table {s}.routing_ledger alter column backfilled set default false;
create or replace function {s}.no_mutation() returns trigger language plpgsql as
  $f$ begin raise exception 'append-only: % is not allowed on routing_ledger', tg_op; end $f$;
drop trigger if exists routing_ledger_append_only on {s}.routing_ledger;
create trigger routing_ledger_append_only before update or delete on {s}.routing_ledger
  for each row execute function {s}.no_mutation();
drop trigger if exists routing_ledger_no_truncate on {s}.routing_ledger;
create trigger routing_ledger_no_truncate before truncate on {s}.routing_ledger
  for each statement execute function {s}.no_mutation();
revoke update, delete, truncate on {s}.routing_ledger from public;
""")

    def append(self, record: Mapping[str, Any]) -> dict[str, Any]:
        rec = normalize_record(record)
        s = self.schema
        cols = ", ".join(COLUMNS)
        vals = []
        for c in COLUMNS:
            cast = _sql_type(c)
            if c == "dispatch_key":
                cast = "text"
            vals.append(f"nullif(:'{c}', '')::{cast}" if cast != "text" else f":'{c}'")
        sql = (
            f"insert into {s}.routing_ledger ({cols}) values ({', '.join(vals)}) "
            "on conflict (dispatch_key) do nothing returning id;"
        )
        variables = {}
        for c in COLUMNS:
            v = rec.get(c)
            if v is None:
                variables[c] = ""
            elif isinstance(v, bool):
                variables[c] = "true" if v else "false"
            elif isinstance(v, (list, dict)):
                variables[c] = json.dumps(v)
            else:
                variables[c] = str(v)
        try:
            out = self._psql(sql, variables)
        except LedgerError as exc:
            raise RoutingLedgerWriteError(str(exc)) from exc
        inserted = any(line.strip().isdigit() for line in out.splitlines())
        return {**rec, "inserted": inserted}

    def read_all(self, *, since: _dt.datetime | None = None) -> list[dict[str, Any]]:
        s = self.schema
        cols = ", ".join(COLUMNS) + ", recorded_at"
        where = ""
        variables: dict[str, str] = {}
        if since is not None:
            where = " where coalesce(dispatched_at, recorded_at) >= :'since'::timestamptz"
            variables["since"] = since.isoformat()
        try:
            out = self._psql(
                f"select {cols} from {s}.routing_ledger{where} order by id;", variables
            )
        except LedgerError as exc:
            if "does not exist" in str(exc):
                return []
            raise
        names = list(COLUMNS) + ["recorded_at"]
        rows: list[dict[str, Any]] = []
        for line in out.splitlines():
            if not line:
                continue
            parts = line.split("\x1f")
            if len(parts) != len(names):
                continue
            row: dict[str, Any] = {}
            for name, raw in zip(names, parts):
                if raw == "":
                    row[name] = None
                elif name in _BOOL_COLS:
                    row[name] = raw == "t"
                elif name in _INT_COLS:
                    row[name] = int(raw)
                elif name in _NUM_COLS:
                    row[name] = float(raw)
                elif name in _JSON_COLS:
                    try:
                        row[name] = json.loads(raw)
                    except json.JSONDecodeError:
                        row[name] = None
                else:
                    row[name] = raw
            rows.append(row)
        return rows

    def grant_writer(self, schema: str | None = None) -> None:
        """Admin-only: give the writer role INSERT/SELECT (never UPDATE/DELETE) on a test schema."""
        s = schema or self.schema
        if not SCHEMA_RE.match(s):
            raise LedgerError(f"invalid agent economics schema name {s!r}")
        self._psql(
            f"grant usage on schema {s} to agent_economics_writer; "
            f"grant select, insert on {s}.routing_ledger to agent_economics_writer; "
            f"grant usage, select on sequence {s}.routing_ledger_id_seq to agent_economics_writer; "
            f"revoke update, delete, truncate on {s}.routing_ledger from agent_economics_writer;"
        )

    def drop_test_schema(self) -> None:
        if not re.match(r"^agent_economics_t[a-z0-9]+$", self.schema):
            raise LedgerError(f"refuse to drop schema {self.schema}: only throwaway test schemas may be dropped")
        self._psql(f"drop schema if exists {self.schema} cascade;")


def admin_user() -> str:
    """Container superuser used only by migrations and tests (DDL); never by the dispatch path."""
    return os.environ.get("AGENT_ECONOMICS_PG_ADMIN_USER", "").strip() or "kaneo"


def _release_cfg() -> dict[str, Any]:
    try:
        from . import config as _cfg

        return dict((_cfg.load() or {}).get("release") or {})
    except Exception:
        return {}


def production_ledger() -> Any:
    """Postgres in production. JSONL only when explicitly selected as a test double."""
    backend = os.environ.get("AGENT_ECONOMICS_LEDGER_BACKEND", "").strip().lower()
    if not backend and os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("AGENT_ECONOMICS_PG_SCHEMA"):
        backend = "jsonl"
    if backend == "jsonl":
        from . import config as _cfg
        from .model_routing import AgentEconomicsLedger

        return AgentEconomicsLedger(_cfg.model_routing_env()["ledger_path"])
    return PgAgentEconomicsLedger()


def record_dispatch_routing(decision: Mapping[str, Any], *, ledger: Any = None, **meta: Any) -> dict[str, Any]:
    """Persist one dispatch routing record; raise RoutingLedgerWriteError (fail closed) on failure."""
    led = ledger if ledger is not None else production_ledger()
    rec = {**dict(decision), **{k: v for k, v in meta.items() if v is not None}}
    rec.setdefault("event", "routing_decision")
    try:
        return led.append(rec)
    except Exception as exc:
        raise RoutingLedgerWriteError(
            f"routing ledger write failed before dispatch: {type(exc).__name__}: {_clean_text(str(exc))[:200]}"
        ) from exc


def resolve_dispatch_routing(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve the routing decision a dispatch will run with, mirroring vm_dispatch resolution order."""
    import os.path
    import re as _re

    from . import config as _cfg_mod
    from . import model_routing as _mr

    card_key = str(payload.get("card_key") or "")
    fam = str(payload.get("family") or "").strip().upper()
    rd = payload.get("routing_decision")
    if isinstance(rd, dict) and rd:
        try:
            return dict(_mr.validate_routing_decision(rd))
        except (_mr.InvalidRoutingAttributeError, _mr.MissingRoutingDecisionError):
            if rd.get("effort") and (rd.get("concrete_model") or rd.get("model")):
                return dict(rd)
            raise
    tier = str(payload.get("capability_tier") or "").strip().lower()
    order_path = str(payload.get("order_path") or "")
    if not tier and order_path:
        op = pathlib.Path(os.path.expanduser(order_path))
        if op.is_file():
            tm = _re.search(r"(?im)^(?:CapabilityTier|Tier|Effort):\s*(\S+)", op.read_text(encoding="utf-8", errors="replace"))
            if tm:
                tier = tm.group(1).strip().lower()
    tier_map = dict(_cfg_mod.chief_feed_env()["tier_effort_map"])
    tier_map.setdefault("xhigh", "xhigh")
    if tier and tier in tier_map:
        return dict(
            _mr.resolve_routing_for_capability_tier(
                card_key=card_key or fam, family=fam, capability_tier=tier, role=str(payload.get("role") or "implementer")
            )
        )
    raise _mr.MissingRoutingDecisionError(
        f"missing or unknown routed capability_tier {tier!r} and no routing_decision for {card_key or fam}"
    )


try:
    from temporalio import activity as _activity

    @_activity.defn(name="routing_record_dispatch")
    def routing_record_dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        """Workflow step: resolve routing and persist it to the ledger before the dispatch activity starts agy."""
        from . import model_routing as _mr

        info = _activity.info()
        meta = {
            "workflow_id": info.workflow_id,
            "run_id": info.workflow_run_id,
            "attempt_key": payload.get("attempt_key") or payload.get("card_key") or payload.get("family") or None,
            "family": str(payload.get("family") or "").upper() or None,
        }
        try:
            decision = resolve_dispatch_routing(payload)
        except Exception as exc:
            record_dispatch_routing(
                {
                    "card_key": payload.get("card_key"),
                    "event": "routing_refused",
                    "status": "refused",
                    "reason": f"{type(exc).__name__}: {exc}"[:300],
                },
                **meta,
            )
            return {"ok": False, "refused": True, "reason": f"{type(exc).__name__}: {exc}"[:300]}
        saved = record_dispatch_routing(decision, status="routed", **meta)
        memo = _mr.build_routing_memo(decision)
        return {"ok": True, "decision": dict(decision), "memo": memo, "inserted": bool(saved.get("inserted"))}

    @_activity.defn(name="routing_record_refusal_debt")
    def routing_record_refusal_debt(payload: dict[str, Any]) -> dict[str, Any]:
        """Record a refused dispatch as gate debt so the family's next work item carries it (non-blocking gates)."""
        from . import debt_escalation as _de

        fam = str(payload.get("family") or "").upper()
        store = _de.open_debt_store()
        rec = store.record_debt(
            family=fam,
            repo=str(payload.get("repo") or "orchestrator"),
            card_key=str(payload.get("card_key") or fam),
            gate="routing_ledger",
            finding=str(payload.get("reason") or "routing record not persisted")[:300],
            severity="major",
            src_ref=f"dispatch:{payload.get('attempt_key') or payload.get('card_key') or fam}",
        )
        return {"debt_id": rec.get("debt_id")}
except ImportError:  # pragma: no cover
    pass


# ---------------------------------------------------------------------------
# Backfill (routing records since 28 Dec 2026) and telemetry over the ledger.
# ---------------------------------------------------------------------------

BACKFILL_SINCE_ISO = "2026-12-27T21:00:00+00:00"  # 28 Dec 2026 00:00 TSİ


def _usage_tokens(result_obj: Any) -> int | None:
    if not isinstance(result_obj, Mapping):
        return None
    usage = result_obj.get("usage")
    if isinstance(usage, Mapping) and usage.get("total_tokens") is not None:
        try:
            return int(usage["total_tokens"])
        except (TypeError, ValueError):
            return None
    return None


def backfill_record_from_dispatch(
    *,
    workflow_id: str,
    run_id: str,
    scheduled_event_id: int,
    scheduled_at: _dt.datetime,
    activity_input: list[Any],
    outcome: str,
    result: Any,
    failure_message: str | None,
    agy_result: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Build one backfilled ledger row from a recorded dispatch. Unknown fields stay None."""
    inp = list(activity_input or [])
    cfg = inp[0] if inp and isinstance(inp[0], Mapping) else {}
    fam = str(inp[1]).upper() if len(inp) > 1 and inp[1] else None
    card = str(inp[3]) if len(inp) > 3 and inp[3] else None
    attempt = str(inp[4]) if len(inp) > 4 and inp[4] else None
    tier_arg = str(inp[7]) if len(inp) > 7 and inp[7] else None
    rd: Mapping[str, Any] | None = None
    source = "workflow_history"
    if isinstance(result, Mapping) and isinstance(result.get("routing_decision"), Mapping):
        rd = result["routing_decision"]
    else:
        cfg_rd = (cfg.get("vm_dispatch") or {}).get("routing_decision") if isinstance(cfg, Mapping) else None
        if isinstance(cfg_rd, Mapping) and cfg_rd:
            rd = cfg_rd
            source = "workflow_history_input"
    rec: dict[str, Any] = dict(rd or {})
    if rd and isinstance(result, Mapping) and result.get("effort") and not rec.get("effort"):
        rec["effort"] = result.get("effort")
    rec.update(
        {
            "dispatch_key": f"backfill|{workflow_id}|{run_id}|{scheduled_event_id}",
            "workflow_id": workflow_id,
            "run_id": run_id,
            "family": fam or (rd or {}).get("family"),
            "card_key": card or (rd or {}).get("card_key"),
            "attempt_key": attempt or card or fam,
            "capability_tier": tier_arg,
            "dispatched_at": scheduled_at.isoformat(),
            "backfilled": True,
            "backfill_source": source if rd else "workflow_history_no_routing_record",
            "event": "routing_decision" if rd else "routing_unrecorded",
            "status": outcome,
        }
    )
    if failure_message:
        rec["reason"] = failure_message[:300]
    tokens = _usage_tokens((agy_result or {}).get("result") if isinstance(agy_result, Mapping) else None)
    if tokens is not None:
        rec["tokens"] = tokens
        rec["backfill_source"] = rec["backfill_source"] + "+agy_result"
    if not rd:
        for k in ("model", "resolved_model", "concrete_model", "effort", "tier", "thinking_mode", "thinking_budget",
                  "estimated_cost", "estimated_cost_per_step", "role", "rationale"):
            rec.pop(k, None)
    return rec


def render_ledger_telemetry(rows: list[Mapping[str, Any]], *, slot: str = "24s") -> str:
    """Turkish routing telemetry strictly from ledger rows (counts by family, model, effort, tier)."""
    dispatched = [r for r in rows if str(r.get("event") or "routing_decision") != "routing_refused"]
    refused = [r for r in rows if str(r.get("event") or "") == "routing_refused"]

    def _count(key: str) -> str:
        c: dict[str, int] = {}
        for r in dispatched:
            v = r.get(key)
            if key == "model":
                v = r.get("resolved_model") or v
            k = str(v) if v not in (None, "") else "bilinmiyor"
            c[k] = c.get(k, 0) + 1
        return ", ".join(f"{k}:{v}" for k, v in sorted(c.items())) or "yok"

    escal = sum(1 for r in dispatched if r.get("escalated"))
    debt = sum(1 for r in dispatched if r.get("debt_escalation"))
    live = sum(1 for r in rows if not r.get("backfilled"))
    back = sum(1 for r in rows if r.get("backfilled"))
    lines = [
        f"Yönlendirme Özeti ({slot}) — kayıt: {len(rows)} (canlı: {live}, geri doldurma: {back}), "
        f"reddedilen: {len(refused)} | aile({_count('family')}) | model({_count('model')}) | "
        f"efor({_count('effort')}) | tier({_count('tier')}) | eskalasyon: {escal} | borç dispatch: {debt}"
    ]
    for r in dispatched:
        model = r.get("resolved_model") or r.get("model") or "bilinmiyor"
        lines.append(
            f"- {r.get('role') or 'bilinmiyor'} | {r.get('family') or '?'} | {r.get('card_key') or '?'} | {model} | "
            f"effort={r.get('effort') or 'bilinmiyor'} | think={r.get('thinking_mode') or '?'}:{r.get('thinking_budget') if r.get('thinking_budget') is not None else '?'} | "
            f"tier={r.get('tier') or 'bilinmiyor'} | r={r.get('rework_round') if r.get('rework_round') is not None else '?'} | "
            f"cost={r.get('estimated_cost') if r.get('estimated_cost') is not None else '?'} | {r.get('status') or '?'}"
        )
    return _mask_text("\n".join(lines))


def telemetry_from_ledger(*, hours: float = 24.0, slot: str | None = None, ledger: Any = None) -> str:
    """Read the Postgres ledger for the window and render the routing telemetry (ledger unavailable -> explicit line)."""
    led = ledger if ledger is not None else PgAgentEconomicsLedger()
    since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=hours)
    try:
        rows = led.read_all(since=since)
    except Exception as exc:
        return f"Yönlendirme Özeti — ledger okunamadı ({type(exc).__name__})"
    return render_ledger_telemetry(rows, slot=slot or f"son {int(hours)}s")


if __name__ == "__main__":  # pragma: no cover - CLI for the status report
    import sys

    hrs = 24.0
    if "--hours" in sys.argv:
        hrs = float(sys.argv[sys.argv.index("--hours") + 1])
    print(telemetry_from_ledger(hours=hrs))
