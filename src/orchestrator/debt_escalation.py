"""Temporal-native non-blocking gates, DEBT carry-forward store, and failure recovery (PLT-275).

Trace: UC-PLT-145 / PLT-FS-96 / PLT-F195.
Zero new dependencies; no external bot/EL in loop; Temporal-native child workflows, retries,
start-to-close timeouts, and activity heartbeats.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import pathlib
import re
import subprocess
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from . import config as _cfg_mod
    from . import model_routing as _mr
    from .mask import mask as _mask

RECOVERY_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    non_retryable_error_types=["ValueError"],
)

_SECURITY_BLOCKER_CODES = frozenset({"secrets_detected", "critical_cve", "secret_leak", "cve_critical"})
_DEBT_HOOKS: dict[str, Any] = {}


def set_debt_runtime_hooks(**hooks: Any) -> dict[str, Any]:
    for k, v in hooks.items():
        if v is not None:
            _DEBT_HOOKS[k] = v
    return dict(_DEBT_HOOKS)


def clear_debt_runtime_hooks() -> None:
    _DEBT_HOOKS.clear()


def _safe_heartbeat(detail: str) -> None:
    try:
        activity.heartbeat(detail)
    except RuntimeError:
        pass



_RERECORD_KEEPS_CLOSED = frozenset({"source_pr_merged", "source_pr_closed", "duplicate"})


def _stays_closed_on_rerecord(rec: Mapping[str, Any]) -> bool:
    status = str(rec.get("status") or "")
    if status == "voided":
        return True
    if status == "duplicate":
        return True
    if status == "resolved" and str(rec.get("resolve_reason") or "") in _RERECORD_KEEPS_CLOSED:
        return True
    return False


GATE_B_REPORTED_CODES = frozenset({
    "ci_pending", "ci_failed", "independent_audit_missing", "independent_audit_self_review",
    "independent_audit_failed", "coverage_below_85", "manifest_broken", "gherkin_missing",
    "java_25_required", "dep_adoption_missing", "open_blockers", "not_mergeable",
}) | _SECURITY_BLOCKER_CODES


def is_gate_b_reported_debt(debt: Mapping[str, Any]) -> bool:
    """True only for findings that Gate B itself reports; internal debt follows its own lifecycle."""
    if str(debt.get("gate") or "").strip().lower() != "gate_b":
        return False
    finding = str(debt.get("finding") or "").strip().lower()
    if not finding.startswith("gate_b:"):
        return False
    return finding[len("gate_b:"):].split(":", 1)[0].strip() in GATE_B_REPORTED_CODES


def _is_duplicate(rec: Mapping[str, Any]) -> bool:
    status = str(rec.get("status") or "")
    return status == "duplicate" or (status == "resolved" and str(rec.get("resolve_reason") or "") == "duplicate")


def _repair_event(debt_id: str, expected: Mapping[str, Any], status: str, reason: str, ref: str,
                  duplicate_of: str) -> dict[str, Any]:
    if status not in ("open", "resolved", "duplicate"):
        raise ValueError("invalid debt repair status")
    if status != "open" and (not reason or not ref):
        raise ValueError("resolving debt requires reason and reference")
    return {
        "event": "debt_repair",
        "debt_id": str(debt_id),
        "status": status,
        "resolve_reason": "" if status == "open" else _mask(reason),
        "resolve_ref": "" if status == "open" else _mask(ref),
        "duplicate_of": duplicate_of if status == "duplicate" else "",
        "previous_status": str(expected.get("status") or "open"),
        "previous_reason": str(expected.get("resolve_reason") or ""),
        "previous_duplicate_of": str(expected.get("duplicate_of") or ""),
        "repaired_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


class DebtLedgerStore:
    """Append-only DEBT ledger store keyed by debt_id (with optional Kaneo debt sync)."""

    def __init__(self, path: str | pathlib.Path, *, kaneo_debt_recorder: Callable[[dict[str, Any]], Any] | None = None) -> None:
        self.path = pathlib.Path(path)
        self._kaneo_debt_recorder = kaneo_debt_recorder

    def _read_events(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        out.append(obj)
                except json.JSONDecodeError:
                    continue
        return out

    def _append_event(self, rec: Mapping[str, Any]) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safe = dict(rec)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(_mask(json.dumps(safe, sort_keys=True)) + "\n")
        return safe

    def record_debt(
        self,
        *,
        family: str,
        repo: str,
        card_key: str,
        gate: str,
        finding: str,
        severity: str,
        src_ref: str,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        digest = hashlib.sha256(f"{family}|{repo}|{card_key}|{gate}|{finding}|{src_ref}".encode("utf-8")).hexdigest()[:8].upper()
        debt_id = f"DEBT-{str(family).strip().upper()}-{digest}"
        rec = {
            "event": "debt_opened",
            "debt_id": debt_id,
            "family": str(family).strip().upper(),
            "repo": str(repo).strip(),
            "card_key": str(card_key).strip().upper(),
            "gate": str(gate).strip().lower(),
            "finding": _mask(str(finding).strip()),
            "severity": str(severity).strip().lower(),
            "src_ref": str(src_ref).strip(),
            "status": "open",
            "created_at": now,
        }
        out = self._append_event(rec)
        if self._kaneo_debt_recorder is not None:
            self._kaneo_debt_recorder(dict(out))
        return out

    def mark_cleared(self, debt_id: str, *, pr_ref: str) -> dict[str, Any]:
        rec = {
            "event": "debt_cleared",
            "debt_id": str(debt_id).strip(),
            "status": "cleared",
            "cleared_by_pr": str(pr_ref).strip(),
            "cleared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        out = self._append_event(rec)
        if self._kaneo_debt_recorder is not None:
            self._kaneo_debt_recorder(dict(out))
        return out

    def mark_voided(self, debt_id: str, *, reason: str, ref: str) -> dict[str, Any]:
        """Audited purge: mark one debt record voided (append-only; never deletes the original record)."""
        did = str(debt_id).strip()
        why = str(reason or "").strip()
        ref_s = str(ref or "").strip()
        if not did or not why or not ref_s:
            raise ValueError("voiding debt requires debt_id, reason and reference")
        for ev in self._read_events():
            if ev.get("event") == "debt_voided" and str(ev.get("debt_id") or "") == did:
                return {
                    "event": "debt_voided", "debt_id": did, "status": "voided",
                    "void_reason": ev.get("void_reason", ""), "void_ref": ev.get("void_ref", ""),
                    "voided_at": ev.get("voided_at"), "already_voided": True,
                }
        rec = {
            "event": "debt_voided",
            "debt_id": did,
            "status": "voided",
            "void_reason": _mask(why),
            "void_ref": ref_s,
            "voided_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        return self._append_event(rec)

    def open_debt_for(self, *, family: str, repo: str | None = None) -> list[dict[str, Any]]:
        fam_u = str(family).strip().upper()
        repo_s = str(repo or "").strip()
        return [
            rec
            for rec in self._file_state().values()
            if rec.get("status") == "open"
            and rec.get("family") == fam_u
            and (not repo_s or rec.get("repo") == repo_s)
        ]

    def _file_state(self) -> dict[str, dict[str, Any]]:
        state: dict[str, dict[str, Any]] = {}
        for ev in self._read_events():
            did = str(ev.get("debt_id") or "")
            if not did:
                continue
            kind = ev.get("event")
            if kind == "debt_opened":
                prev = state.get(did)
                if prev is not None and _stays_closed_on_rerecord(prev):
                    canonical = state.get(str(prev.get("duplicate_of") or ""))
                    if not _is_duplicate(prev) or (canonical is not None and canonical.get("status") == "open"):
                        continue  # voided, covered duplicate, or merged/closed debt is not undone by re-recording
                state[did] = dict(ev)
            elif kind == "debt_cleared" and did in state:
                state[did]["status"] = "cleared"
            elif kind == "debt_voided" and did in state:
                state[did]["status"] = "voided"
                state[did]["void_reason"] = ev.get("void_reason", "")
                state[did]["void_ref"] = ev.get("void_ref", "")
            elif kind in ("debt_resolved", "debt_duplicate", "debt_repair") and did in state:
                if kind == "debt_repair" and state[did].get("status") == "voided":
                    continue
                state[did]["status"] = str(ev.get("status") or "resolved")
                state[did]["resolve_reason"] = ev.get("resolve_reason", "")
                state[did]["duplicate_of"] = ev.get("duplicate_of", "")
        return state

    def all_debt_for(self, *, family: str) -> list[dict[str, Any]]:
        fam_u = str(family).strip().upper()
        return [dict(r) for r in self._file_state().values() if str(r.get("family") or "").upper() == fam_u]

    def apply_debt_repair(self, debt_id: str, *, expected: Mapping[str, Any], status: str,
                          reason: str = "", ref: str = "", duplicate_of: str = "") -> dict[str, Any]:
        """Conditional, audited transition repairing orphaned duplicates or wrongly resolved internal debt."""
        rec = _repair_event(debt_id, expected, status, reason, ref, duplicate_of)
        cur = self._file_state().get(str(debt_id))
        if cur is None or cur.get("status") == "voided" or any(
            str(cur.get(k) or ("open" if k == "status" else "")) != str(expected.get(k) or ("open" if k == "status" else ""))
            for k in ("status", "resolve_reason", "duplicate_of")
        ):
            return {"debt_id": str(debt_id), "changed": False}
        self._append_event(rec)
        return {"debt_id": str(debt_id), "changed": True}

    def families_needing_repair(self) -> list[str]:
        state = self._file_state()
        fams: set[str] = set()
        for rec in state.values():
            orphan = _is_duplicate(rec) and (state.get(str(rec.get("duplicate_of") or "")) or {}).get("status") != "open"
            wrong = (rec.get("status") == "resolved" and rec.get("resolve_reason") == "no_longer_reported"
                     and str(rec.get("gate") or "").lower() == "gate_b" and not is_gate_b_reported_debt(rec))
            wrong = wrong or (rec.get("status") == "resolved" and rec.get("resolve_reason") == "no_longer_reported"
                              and str(rec.get("gate") or "").lower() == "gate_a"
                              and str(rec.get("resolve_ref") or "").startswith("gate-a-approval:"))
            if orphan or wrong:
                fams.add(str(rec.get("family") or "").strip().upper())
        return sorted(f for f in fams if f)

    def mark_resolved(
        self,
        debt_id: str,
        *,
        reason: str,
        ref: str,
        duplicate_of: str = "",
    ) -> dict[str, Any]:
        """Audited lifecycle close: resolved or duplicate. The original record is kept."""
        did = str(debt_id).strip()
        why = str(reason or "").strip()
        ref_s = str(ref or "").strip()
        dup = str(duplicate_of or "").strip()
        if not did or not why or not ref_s:
            raise ValueError("resolving debt requires debt_id, reason and reference")
        cur = self._file_state().get(did)
        if cur is None or cur.get("status") != "open":
            return {"event": "debt_resolved", "debt_id": did, "status": (cur or {}).get("status", "missing"), "changed": False}
        status = "duplicate" if why == "duplicate" else "resolved"
        rec = {
            "event": "debt_duplicate" if status == "duplicate" else "debt_resolved",
            "debt_id": did,
            "status": status,
            "resolve_reason": why,
            "resolve_ref": ref_s,
            "duplicate_of": dup,
            "resolved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        out = self._append_event(rec)
        out = dict(out)
        out["changed"] = True
        return out

    def families_with_open_debt(self) -> list[str]:
        fams = {
            str(rec.get("family") or "").strip().upper()
            for rec in self._file_state().values()
            if rec.get("status") == "open" and str(rec.get("family") or "").strip()
        }
        return sorted(fams)


class PgDebtStore:
    """Postgres-backed DEBT store using existing container psql with parameterized -v variables (0 new deps/services)."""

    def __init__(
        self,
        cfg: Mapping[str, Any] | None = None,
        *,
        psql_runner: Callable[[list[str], str], str] | None = None,
        kaneo_debt_recorder: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        loaded = cfg if cfg is not None else _cfg_mod.load()
        rel = loaded.get("release") or {}
        container = str(rel.get("pg_container") or "").strip()
        db = str(rel.get("pg_db") or "").strip()
        user = str(rel.get("pg_user") or "").strip()
        schema = str(rel.get("schema") or "").strip()
        if not container or not db or not user or not schema:
            raise ValueError(
                "missing required release Postgres settings (pg_container, pg_db, pg_user, schema) in orchestrator config"
            )
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", schema):
            raise ValueError(f"invalid Postgres schema name: {schema!r}")
        self.container = container
        self.db = db
        self.user = user
        self.schema = schema
        self._psql_runner = psql_runner
        self._kaneo_debt_recorder = kaneo_debt_recorder
        self._schema_ensured = False

    def _psql(self, args: list[str], sql: str, timeout: int = 30) -> str:
        if self._psql_runner is not None:
            return self._psql_runner(args, sql)
        cmd = [
            "docker", "exec", "-i", self.container, "psql", "-X", "-q",
            "-v", "ON_ERROR_STOP=1", "-U", self.user, "-d", self.db, "-At", "-F", "\x1f", *args,
        ]
        try:
            p = subprocess.run(cmd, input=sql, text=True, capture_output=True, timeout=timeout, shell=False, check=False)
        except OSError as exc:
            raise RuntimeError(f"configured Postgres container {self.container!r} is absent or unreachable: {_mask(str(exc))}") from None
        if p.returncode != 0:
            err = _mask(p.stderr.strip()[-240:])
            low = err.lower()
            if "no such container" in low or "is not running" in low:
                raise RuntimeError(f"configured Postgres container {self.container!r} is absent or not running: {err}")
            raise RuntimeError(f"pg_debt_store psql failed on container {self.container!r}: {err}")
        return p.stdout

    def ensure_schema(self) -> None:
        s = self.schema
        self._psql(
            [],
            f"""
create schema if not exists {s};
create table if not exists {s}.debt_ledger (
  debt_id text primary key,
  family text not null,
  repo text not null,
  card_key text not null,
  gate text not null,
  finding text not null,
  severity text not null,
  src_ref text not null,
  status text not null default 'open',
  created_at timestamptz not null default now(),
  cleared_by_pr text not null default '',
  cleared_at timestamptz
);
alter table {s}.debt_ledger add column if not exists void_reason text not null default '';
alter table {s}.debt_ledger add column if not exists void_ref text not null default '';
alter table {s}.debt_ledger add column if not exists voided_at timestamptz;
alter table {s}.debt_ledger add column if not exists resolve_reason text not null default '';
alter table {s}.debt_ledger add column if not exists resolve_ref text not null default '';
alter table {s}.debt_ledger add column if not exists resolved_at timestamptz;
alter table {s}.debt_ledger add column if not exists duplicate_of text not null default '';
""",
        )
        self._schema_ensured = True

    def record_debt(
        self,
        *,
        family: str,
        repo: str,
        card_key: str,
        gate: str,
        finding: str,
        severity: str,
        src_ref: str,
    ) -> dict[str, Any]:
        if not self._schema_ensured:
            self.ensure_schema()
        fam_u = str(family).strip().upper()
        repo_s = str(repo).strip()
        ck_u = str(card_key).strip().upper()
        gate_l = str(gate).strip().lower()
        finding_m = _mask(str(finding).strip())
        sev_l = str(severity).strip().lower()
        src_s = str(src_ref).strip()
        digest = hashlib.sha256(f"{fam_u}|{repo_s}|{ck_u}|{gate_l}|{finding_m}|{src_s}".encode("utf-8")).hexdigest()[:8].upper()
        debt_id = f"DEBT-{fam_u}-{digest}"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        t = f"{self.schema}.debt_ledger"
        promote = (
            f"({t}.status = 'duplicate' or ({t}.status = 'resolved' and {t}.resolve_reason = 'duplicate')) "
            f"and not exists (select 1 from {t} as canonical "
            f"where canonical.debt_id = {t}.duplicate_of and canonical.status = 'open')"
        )
        sql = f"""
insert into {self.schema}.debt_ledger(debt_id, family, repo, card_key, gate, finding, severity, src_ref, status)
values (:'debt_id', :'family', :'repo', :'card_key', :'gate', :'finding', :'severity', :'src_ref', 'open')
on conflict (debt_id) do update set status = case
  when {self.schema}.debt_ledger.status = 'voided' then 'voided'
  when ({self.schema}.debt_ledger.status = 'duplicate'
        or ({self.schema}.debt_ledger.status = 'resolved' and {self.schema}.debt_ledger.resolve_reason = 'duplicate')) then
    case when exists (
      select 1 from {self.schema}.debt_ledger as canonical
      where canonical.debt_id = {self.schema}.debt_ledger.duplicate_of and canonical.status = 'open'
    ) then {self.schema}.debt_ledger.status else 'open' end
  when {self.schema}.debt_ledger.status = 'resolved'
       and {self.schema}.debt_ledger.resolve_reason in ('source_pr_merged', 'source_pr_closed', 'duplicate') then 'resolved'
  else 'open' end,
duplicate_of = case when ({promote}) then '' else {self.schema}.debt_ledger.duplicate_of end,
resolve_reason = case when ({promote}) then '' else {self.schema}.debt_ledger.resolve_reason end,
resolve_ref = case when ({promote}) then '' else {self.schema}.debt_ledger.resolve_ref end,
resolved_at = case when ({promote}) then null else {self.schema}.debt_ledger.resolved_at end
returning debt_id;
"""
        self._psql(
            [
                "-v", f"debt_id={debt_id}",
                "-v", f"family={fam_u}",
                "-v", f"repo={repo_s}",
                "-v", f"card_key={ck_u}",
                "-v", f"gate={gate_l}",
                "-v", f"finding={finding_m}",
                "-v", f"severity={sev_l}",
                "-v", f"src_ref={src_s}",
            ],
            sql,
        )
        rec = {
            "event": "debt_opened",
            "debt_id": debt_id,
            "family": fam_u,
            "repo": repo_s,
            "card_key": ck_u,
            "gate": gate_l,
            "finding": finding_m,
            "severity": sev_l,
            "src_ref": src_s,
            "status": "open",
            "created_at": now,
        }
        if self._kaneo_debt_recorder is not None:
            self._kaneo_debt_recorder(dict(rec))
        return rec

    def mark_cleared(self, debt_id: str, *, pr_ref: str) -> dict[str, Any]:
        if not self._schema_ensured:
            self.ensure_schema()
        sql = f"""
update {self.schema}.debt_ledger
set status = 'cleared', cleared_by_pr = :'pr_ref', cleared_at = now()
where debt_id = :'debt_id'
returning debt_id;
"""
        self._psql(["-v", f"debt_id={str(debt_id).strip()}", "-v", f"pr_ref={str(pr_ref).strip()}"], sql)
        return {
            "event": "debt_cleared",
            "debt_id": str(debt_id).strip(),
            "status": "cleared",
            "cleared_by_pr": str(pr_ref).strip(),
            "cleared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    def mark_voided(self, debt_id: str, *, reason: str, ref: str) -> dict[str, Any]:
        """Audited purge: set status 'voided' with reason and reference; the row is kept (never deleted)."""
        did = str(debt_id).strip()
        why = str(reason or "").strip()
        ref_s = str(ref or "").strip()
        if not did or not why or not ref_s:
            raise ValueError("voiding debt requires debt_id, reason and reference")
        if not self._schema_ensured:
            self.ensure_schema()
        sql = f"""
update {self.schema}.debt_ledger
set status = 'voided', void_reason = :'why', void_ref = :'ref', voided_at = coalesce(voided_at, now())
where debt_id = :'debt_id' and status = 'open'
returning debt_id;
"""
        out = self._psql(["-v", f"debt_id={did}", "-v", f"why={_mask(why)}", "-v", f"ref={ref_s}"], sql)
        return {
            "event": "debt_voided",
            "debt_id": did,
            "status": "voided",
            "void_reason": _mask(why),
            "void_ref": ref_s,
            "voided_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "changed": bool(out.strip()),
        }

    def open_debt_for(self, *, family: str, repo: str | None = None) -> list[dict[str, Any]]:
        if not self._schema_ensured:
            self.ensure_schema()
        fam_u = str(family).strip().upper()
        repo_s = str(repo or "").strip()
        sql = (
            f"select debt_id, family, repo, card_key, gate, finding, severity, src_ref, status, created_at "
            f"from {self.schema}.debt_ledger where status = 'open' and family = :'family'"
            + (" and repo = :'repo'" if repo_s else "")
            + " order by created_at asc;"
        )
        args = ["-v", f"family={fam_u}"] + (["-v", f"repo={repo_s}"] if repo_s else [])
        out = self._psql(args, sql)
        rows: list[dict[str, Any]] = []
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f")
            if len(parts) >= 10:
                rows.append(
                    {
                        "debt_id": parts[0],
                        "family": parts[1],
                        "repo": parts[2],
                        "card_key": parts[3],
                        "gate": parts[4],
                        "finding": parts[5],
                        "severity": parts[6],
                        "src_ref": parts[7],
                        "status": parts[8],
                        "created_at": parts[9],
                    }
                )
        return rows



    def mark_resolved(
        self,
        debt_id: str,
        *,
        reason: str,
        ref: str,
        duplicate_of: str = "",
    ) -> dict[str, Any]:
        """Audited lifecycle close: set resolved or duplicate only while the row is open. Row is kept."""
        did = str(debt_id).strip()
        why = str(reason or "").strip()
        ref_s = str(ref or "").strip()
        dup = str(duplicate_of or "").strip()
        if not did or not why or not ref_s:
            raise ValueError("resolving debt requires debt_id, reason and reference")
        if not self._schema_ensured:
            self.ensure_schema()
        status = "duplicate" if why == "duplicate" else "resolved"
        sql = f"""
update {self.schema}.debt_ledger
set status = :'status', resolve_reason = :'why', resolve_ref = :'ref',
    duplicate_of = :'dup', resolved_at = coalesce(resolved_at, now())
where debt_id = :'debt_id' and status = 'open'
returning debt_id;
"""
        out = self._psql(
            ["-v", f"debt_id={did}", "-v", f"status={status}", "-v", f"why={_mask(why)}",
             "-v", f"ref={ref_s}", "-v", f"dup={dup}"],
            sql,
        )
        return {
            "event": "debt_duplicate" if status == "duplicate" else "debt_resolved",
            "debt_id": did,
            "status": status,
            "resolve_reason": _mask(why),
            "resolve_ref": ref_s,
            "duplicate_of": dup,
            "changed": bool(out.strip()),
        }

    def families_with_open_debt(self) -> list[str]:
        if not self._schema_ensured:
            self.ensure_schema()
        out = self._psql([], f"select distinct family from {self.schema}.debt_ledger where status = 'open' order by family;")
        return [line.strip() for line in out.splitlines() if line.strip()]

    def all_debt_for(self, *, family: str) -> list[dict[str, Any]]:
        if not self._schema_ensured:
            self.ensure_schema()
        cols = "debt_id, family, repo, card_key, gate, finding, severity, src_ref, status, created_at, resolve_reason, duplicate_of"
        out = self._psql(
            ["-v", f"family={str(family).strip().upper()}"],
            f"select row_to_json(d) from (select {cols} from {self.schema}.debt_ledger "
            "where family = :'family' order by created_at asc, debt_id asc) d;",
        )
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    def apply_debt_repair(self, debt_id: str, *, expected: Mapping[str, Any], status: str,
                          reason: str = "", ref: str = "", duplicate_of: str = "") -> dict[str, Any]:
        """Conditional transition; a concurrent change to the row leaves it untouched."""
        rec = _repair_event(debt_id, expected, status, reason, ref, duplicate_of)
        if not self._schema_ensured:
            self.ensure_schema()
        values = {
            "debt_id": str(debt_id), "status": status, "reason": rec["resolve_reason"],
            "ref": rec["resolve_ref"], "dup": rec["duplicate_of"],
            "old_status": rec["previous_status"], "old_reason": rec["previous_reason"],
            "old_dup": rec["previous_duplicate_of"],
        }
        sql = f"""
update {self.schema}.debt_ledger
set status = :'status', resolve_reason = :'reason', resolve_ref = :'ref',
    duplicate_of = :'dup', resolved_at = case when :'status' = 'open' then null else now() end
where debt_id = :'debt_id' and status <> 'voided'
  and status = :'old_status' and resolve_reason = :'old_reason' and duplicate_of = :'old_dup'
returning debt_id;
"""
        out = self._psql([arg for k, v in values.items() for arg in ("-v", f"{k}={v}")], sql)
        return {"debt_id": str(debt_id), "changed": bool(out.strip())}

    def families_needing_repair(self) -> list[str]:
        if not self._schema_ensured:
            self.ensure_schema()
        t = f"{self.schema}.debt_ledger"
        codes = ", ".join("'" + c + "'" for c in sorted(GATE_B_REPORTED_CODES))
        sql = f"""
select distinct d.family from {t} d
where ((d.status = 'duplicate' or (d.status = 'resolved' and d.resolve_reason = 'duplicate'))
       and not exists (select 1 from {t} c where c.debt_id = d.duplicate_of and c.status = 'open'))
   or (d.status = 'resolved' and d.resolve_reason = 'no_longer_reported' and lower(d.gate) = 'gate_b'
       and (lower(d.finding) not like 'gate_b:%'
            or btrim(split_part(substr(lower(d.finding), 8), ':', 1)) not in ({codes})))
   or (d.status = 'resolved' and d.resolve_reason = 'no_longer_reported' and lower(d.gate) = 'gate_a'
       and d.resolve_ref like 'gate-a-approval:%')
order by d.family;
"""
        return [line.strip() for line in self._psql([], sql).splitlines() if line.strip()]

def open_debt_store(
    cfg_data: Mapping[str, Any] | None = None,
    *,
    fallback_path: str | pathlib.Path | None = None,
    kaneo_debt_recorder: Callable[[dict[str, Any]], Any] | None = None,
) -> DebtLedgerStore | PgDebtStore:
    """Return PgDebtStore when Postgres release store is configured via CHIEF_CONFIG, else append-only DebtLedgerStore."""
    if fallback_path is not None:
        return DebtLedgerStore(fallback_path, kaneo_debt_recorder=kaneo_debt_recorder)
    loaded = cfg_data if cfg_data is not None else _cfg_mod.load()
    rel = loaded.get("release") or {}
    if str(rel.get("store") or "pg").lower() == "pg":
        return PgDebtStore(loaded, kaneo_debt_recorder=kaneo_debt_recorder)
    return DebtLedgerStore(pathlib.Path(str(rel.get("var_dir") or "var/debt")) / "debt-ledger.jsonl", kaneo_debt_recorder=kaneo_debt_recorder)


DEFAULT_DEBT_ATTACH_LIMIT = 3
_SEVERITY_RANK = {"blocker": 4, "critical": 4, "major": 3, "minor": 1, "low": 1, "trivial": 0, "info": 0}
_TRIVIAL_SEVERITIES = frozenset({"trivial", "info"})
_PR_REF_RE = re.compile(r"^(?P<repo>[^#\s]+)#(?P<num>[1-9][0-9]*)$")
_STALE_PR_STATES = frozenset({"closed", "merged"})


def debt_attach_limit(cfg_data: Mapping[str, Any] | None = None) -> int:
    """Configurable cap on debt items attached to one dispatch (default 3)."""
    if cfg_data is None:
        try:
            cfg_data = _cfg_mod.load()
        except Exception:
            cfg_data = {}
    raw = ((cfg_data or {}).get("debt") or {}).get("attach_limit", DEFAULT_DEBT_ATTACH_LIMIT)
    limit = int(raw)
    if limit < 1:
        raise ValueError("debt.attach_limit must be >= 1")
    return limit


def debt_pr_ref(debt: Mapping[str, Any]) -> tuple[str, int] | None:
    m = _PR_REF_RE.match(str(debt.get("src_ref") or "").strip())
    if not m:
        return None
    return m.group("repo"), int(m.group("num"))


def select_debt_for_dispatch(
    open_debts: list[Mapping[str, Any]],
    *,
    limit: int,
    pr_state: Callable[[str, int], str | None] | None = None,
) -> dict[str, Any]:
    """Pick the highest-severity open, real, non-trivial, non-stale debt for one dispatch.

    Stale = Gate B debt whose source PR is closed or merged. Unknown PR state is not stale.
    The rest stays open in the store for later jobs.
    """
    limit = int(limit)
    if limit < 1:
        raise ValueError("debt attach limit must be >= 1")
    eligible: list[Mapping[str, Any]] = []
    stale = 0
    trivial = 0
    inactive = 0
    seen: set[str] = set()
    state_cache: dict[tuple[str, int], str | None] = {}
    for d in open_debts or []:
        did = str(d.get("debt_id") or "").strip()
        if not did or did in seen:
            continue
        seen.add(did)
        if str(d.get("status") or "open").strip().lower() != "open":
            inactive += 1
            continue
        sev = str(d.get("severity") or "").strip().lower()
        if sev in _TRIVIAL_SEVERITIES:
            trivial += 1
            continue
        ref = debt_pr_ref(d)
        if pr_state is not None and ref is not None and str(d.get("gate") or "").lower() == "gate_b":
            if ref not in state_cache:
                try:
                    state_cache[ref] = pr_state(*ref)
                except Exception:
                    state_cache[ref] = None
            if str(state_cache[ref] or "").strip().lower() in _STALE_PR_STATES:
                stale += 1
                continue
        eligible.append(d)
    order = sorted(
        enumerate(eligible),
        key=lambda it: (-_SEVERITY_RANK.get(str(it[1].get("severity") or "").strip().lower(), 2), it[0]),
    )
    ranked = [d for _, d in order]
    attached = [dict(d) for d in ranked[:limit]]
    return {
        "attached": attached,
        "escalating_ids": [str(d["debt_id"]) for d in attached],
        "eligible_count": len(ranked),
        "deferred_count": max(0, len(ranked) - len(attached)),
        "stale_count": stale,
        "trivial_count": trivial,
        "inactive_count": inactive,
        "limit": limit,
    }


def format_debt_to_clear_section(open_debts: list[Mapping[str, Any]], *, max_chars: int = 1500) -> str:
    """Format open debt records as a strictly bounded <= max_chars 'Debt to clear' block with deduplicated IDs."""
    if not open_debts:
        return ""
    budget = max(32, int(max_chars))
    seen_ids: set[str] = set()
    unique_debts: list[Mapping[str, Any]] = []
    ids: list[str] = []
    for d in open_debts:
        did = str(d.get("debt_id") or "").strip()
        if did and did not in seen_ids:
            seen_ids.add(did)
            ids.append(did)
            unique_debts.append(d)
    if not ids:
        return ""
    prefix = "Debt to clear: "
    full_header = f"{prefix}{', '.join(ids)}"
    if len(full_header) <= budget:
        header = full_header
    else:
        kept: list[str] = []
        total = len(ids)
        for idx, did in enumerate(ids):
            rem = total - (idx + 1)
            suffix = f" (+{rem} more)" if rem > 0 else ""
            cand_hdr = f"{prefix}{', '.join(kept + [did])}{suffix}"
            if len(cand_hdr) <= budget:
                kept.append(did)
            else:
                break
        if not kept:
            return full_header[:budget]
        rem = total - len(kept)
        header = f"{prefix}{', '.join(kept)}" + (f" (+{rem} more)" if rem > 0 else "")
        return header[:budget]

    lines = [header]
    for d in unique_debts:
        did = str(d.get("debt_id") or "").strip()
        sev = str(d.get("severity") or "minor")
        gate = str(d.get("gate") or "gate_b")
        finding = _mask(str(d.get("finding") or "").strip())[:160]
        cand = f"- {did} [{gate}/{sev}] ({d.get('src_ref', '')}): {finding}"
        joined = "\n".join(lines + [cand])
        if len(joined) <= budget:
            lines.append(cand)
        else:
            break
    out = "\n".join(lines)
    return out[:budget]


_EXISTING_DEBT_BLOCK_RE = re.compile(r"(?ms)\n*^Debt to clear:.*?(?=\n\n(?!-\s)|\Z)")


def attach_debt_to_order(order_text: str, open_debts: list[Mapping[str, Any]], *, max_chars: int = 1500) -> str:
    """Idempotently replace or append a single 'Debt to clear' section (<=1500 chars) on the next order."""
    section = format_debt_to_clear_section(open_debts, max_chars=max_chars)
    if not section:
        return order_text
    cleaned = _EXISTING_DEBT_BLOCK_RE.sub("", str(order_text or "")).rstrip("\n")
    return f"{cleaned}\n\n{section}\n"


def verify_and_clear_debt(
    *,
    store: DebtLedgerStore,
    family: str,
    repo: str,
    cleared_ids: list[str],
    pr_ref: str,
) -> dict[str, Any]:
    """Gate B verification of cleared debt IDs against open debt for family/repo."""
    open_items = store.open_debt_for(family=family, repo=repo)
    open_ids = [str(d["debt_id"]) for d in open_items]
    cleared_set = {str(x).strip() for x in (cleared_ids or []) if str(x).strip()}
    actually_cleared: list[str] = []
    remaining: list[str] = []
    for oid in open_ids:
        if oid in cleared_set:
            store.mark_cleared(oid, pr_ref=pr_ref)
            actually_cleared.append(oid)
        else:
            remaining.append(oid)
    return {
        "all_cleared": len(remaining) == 0,
        "cleared_ids": actually_cleared,
        "remaining_ids": remaining,
    }


def _is_security_blocker(finding: Mapping[str, Any]) -> bool:
    sev = str(finding.get("severity") or "").strip().upper()
    code = str(finding.get("code") or "").strip().lower()
    return (bool(finding.get("security")) and sev == "BLOCKER") or (code in _SECURITY_BLOCKER_CODES)


def evaluate_nonblocking_gate_b_decision(
    *,
    family: str,
    repo: str,
    card_key: str,
    pr_ref: str,
    findings: list[Mapping[str, Any]],
    debt_store: DebtLedgerStore,
    p0_router: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Non-blocking Gate B: Security BLOCKER refuses main merge + routes P0 fix; other findings record DEBT without idling family."""
    sec_blockers = [f for f in (findings or []) if _is_security_blocker(f)]
    non_sec = [f for f in (findings or []) if not _is_security_blocker(f)]

    debt_recorded: list[dict[str, Any]] = []
    for f in non_sec:
        debt_recorded.append(
            debt_store.record_debt(
                family=family,
                repo=repo,
                card_key=card_key,
                gate="gate_b",
                finding=str(f.get("message") or f.get("code") or "gate_b_finding"),
                severity=str(f.get("severity") or "minor"),
                src_ref=pr_ref,
            )
        )

    p0_routed = False
    if sec_blockers:
        if p0_router is not None:
            p0_router(
                {
                    "priority": "P0",
                    "family": str(family).strip().upper(),
                    "repo": repo,
                    "card_key": card_key,
                    "pr_ref": pr_ref,
                    "security_blockers": [dict(x) for x in sec_blockers],
                }
            )
            p0_routed = True
        return {
            "allow_main_merge": False,
            "family_blocked": False,
            "p0_routed": p0_routed,
            "security_blockers": [dict(x) for x in sec_blockers],
            "debt_recorded": debt_recorded,
        }

    return {
        "allow_main_merge": True,
        "family_blocked": False,
        "p0_routed": False,
        "security_blockers": [],
        "debt_recorded": debt_recorded,
    }


_TIER_TO_BAND: dict[str, str] = {"T1": "S1", "T2": "S2", "T3": "S3", "T4": "S4"}


def resolve_recovery_band(payload: Mapping[str, Any]) -> str | None:
    """Resolve recovery band strictly from explicit band, scored routing_decision, or scored capability_tier (never default)."""
    explicit = str(payload.get("band") or "").strip().upper()
    if explicit in ("S1", "S2", "S3", "S4"):
        return explicit
    rd = payload.get("routing_decision")
    if isinstance(rd, Mapping):
        rd_band = str(rd.get("band") or "").strip().upper()
        if rd_band in ("S1", "S2", "S3", "S4"):
            return rd_band
        rd_tier = str(rd.get("tier") or "").strip().upper()
        if rd_tier in _TIER_TO_BAND:
            return _TIER_TO_BAND[rd_tier]
    cap_tier = str(payload.get("capability_tier") or payload.get("effort") or "").strip().lower()
    if cap_tier in _mr._CAPABILITY_TIER_TO_BAND:
        return _mr._CAPABILITY_TIER_TO_BAND[cap_tier]
    return None


@activity.defn(name="escalate_tier_activity")
def escalate_tier_activity(payload: dict[str, Any]) -> dict[str, Any]:
    _safe_heartbeat("escalate_tier_start")
    band = resolve_recovery_band(payload)
    if not band:
        raise ValueError(
            "missing recovery band, scored capability_tier, or routing_decision; refusing default band"
        )
    routed = _mr.compute_routing_decision(
        card_key=str(payload.get("card_key") or ""),
        family=str(payload.get("family") or "PLT"),
        role=str(payload.get("role") or "implementer"),
        band=band,
        risk_flags=list(payload.get("risk_flags") or []),
        failed_rounds=max(2, int(payload.get("failed_rounds") or 2)),
        input_spec_sound=True,
        debt_ids=list(payload.get("debt_ids") or []),
    )
    _safe_heartbeat("escalate_tier_done")
    return routed


@activity.defn(name="redraft_bad_input_activity")
def redraft_bad_input_activity(payload: dict[str, Any]) -> dict[str, Any]:
    _safe_heartbeat("redraft_start")
    redrafter = _DEBT_HOOKS.get("ba_redrafter")
    if redrafter is not None:
        out = dict(redrafter(payload))
    else:
        from . import chief_feed as _cf
        out = _cf.ba_mvp_iteration_generate({"family": str(payload.get("family") or "PLT")})
    _safe_heartbeat("redraft_done")
    return out


@workflow.defn(name="DebtEscalationChildWorkflow")
class DebtEscalationChildWorkflow:
    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            "escalate_tier_activity",
            payload,
            start_to_close_timeout=timedelta(seconds=60),
            heartbeat_timeout=timedelta(seconds=20),
            retry_policy=RECOVERY_RETRY_POLICY,
        )


@workflow.defn(name="FailureRecoveryWorkflow")
class FailureRecoveryWorkflow:
    """Temporal-native failure/timeout recovery: sound -> escalate child WF; bad/unmapped -> BA redraft; never idle."""

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if bool(cfg.get("input_sound", True)):
            routed = await workflow.execute_child_workflow(
                DebtEscalationChildWorkflow.run,
                cfg,
                id=f"{workflow.info().workflow_id}/child/escalate",
            )
            return {
                "action": "escalated_tier",
                "family": str(cfg.get("family") or "PLT"),
                "card_key": str(cfg.get("card_key") or ""),
                "routing": routed,
                "family_idle": False,
            }

        redrafted = await workflow.execute_activity(
            "redraft_bad_input_activity",
            cfg,
            start_to_close_timeout=timedelta(seconds=90),
            heartbeat_timeout=timedelta(seconds=30),
            retry_policy=RECOVERY_RETRY_POLICY,
        )
        return {
            "action": "ba_redraft",
            "family": str(cfg.get("family") or "PLT"),
            "card_key": str(cfg.get("card_key") or ""),
            "redraft": redrafted,
            "family_idle": False,
        }
