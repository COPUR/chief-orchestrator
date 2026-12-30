"""Debt lifecycle reconciliation (Temporal-native schedule, no new runtime dependency).

Applies, in order:
  (a) resolve open debt whose source PR is closed (source_pr_closed) or merged and landed
      (source_pr_merged). A merged PR whose merge is not confirmed landed stays open.
  (b) deduplicate identical findings per family on repo, rule/category, file and normalized
      message; the oldest stays canonical and the others become duplicates linked to it.
  (c) resolve a finding that a later Gate B decision on the same PR, or a later Gate A approval
      of the same card, no longer reports (no_longer_reported).

Dry-run plans and audits without changing debt. Apply is idempotent: only open rows change.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.client import (
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleState,
)

with workflow.unsafe.imports_passed_through():
    from . import config as _cfg_mod
    from . import debt_escalation as _de
    from .mask import mask as _mask

REASONS = ("source_pr_merged", "source_pr_closed", "duplicate", "no_longer_reported")
DEFAULT_FAMILIES = ("PLT", "DEN", "OPF", "LEND", "MSF", "CON", "CBDC")
SCHEDULE_ID = "debt-reconcile"
_FILE_RE = re.compile(r"(?:[\w.-]+/)*[\w.-]+\.(?:py|md|feature|ya?ml|json|java|ts|tsx|js|toml|txt|sh)")
_SHA_RE = re.compile(r"\b[0-9a-f]{7,64}\b")
_HOOKS: dict[str, Any] = {}


def set_debt_reconcile_hooks(**hooks: Any) -> None:
    _HOOKS.update(hooks)


def clear_debt_reconcile_hooks() -> None:
    _HOOKS.clear()


def _parse_ts(value: Any) -> datetime | None:
    s = str(value or "").strip()
    if not s:
        return None
    s = s.replace(" ", "T", 1)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def normalize_message(finding: str) -> str:
    s = str(finding or "").strip().lower()
    s = _SHA_RE.sub("<sha>", s)
    return re.sub(r"\s+", " ", s).strip()


def finding_rule(debt: Mapping[str, Any]) -> str:
    finding = str(debt.get("finding") or "").strip().lower()
    gate = str(debt.get("gate") or "").strip().lower()
    body = finding.split(":", 1)[1] if ":" in finding else finding
    head = body.split(";", 1)[0].strip()
    if gate == "gate_b":
        return "gate_b:" + head.split(":", 1)[0].strip()
    m = re.match(r"([a-z0-9_]+)", head)
    if m and ("_" in m.group(1) or head == m.group(1)):
        return "gate_a:" + m.group(1)
    return "gate_a:" + normalize_message(head)[:80]


def finding_file(finding: str) -> str:
    m = _FILE_RE.search(str(finding or ""))
    return m.group(0).lower() if m else ""


def dedup_key(debt: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    finding = str(debt.get("finding") or "")
    return (
        str(debt.get("family") or "").strip().upper(),
        str(debt.get("repo") or "").strip(),
        finding_rule(debt),
        finding_file(finding),
        normalize_message(finding),
    )


def gate_b_reason_code(finding: str) -> str:
    f = str(finding or "").strip().lower()
    if f.startswith("gate_b:"):
        f = f[len("gate_b:"):]
    return f.split(":", 1)[0].strip()


def _latest_gate_b_after(history: list[Mapping[str, Any]], repo: str, number: int, after: datetime | None) -> Mapping[str, Any] | None:
    best = None
    best_ts = None
    for rec in history or []:
        if str(rec.get("repo") or "") != repo:
            continue
        try:
            if int(rec.get("pr_number")) != int(number):
                continue
        except (TypeError, ValueError):
            continue
        if str(rec.get("status") or "").strip().lower() in ("held", "idempotent_replay"):
            continue
        ts = _parse_ts(rec.get("timestamp_utc"))
        if ts is None or (after is not None and ts <= after):
            continue
        if best_ts is None or ts > best_ts:
            best, best_ts = rec, ts
    return best


def plan_family(
    open_debts: list[Mapping[str, Any]],
    *,
    pr_info: Callable[[str, int], Mapping[str, Any] | None],
    gate_b_history: list[Mapping[str, Any]] | None = None,
    gate_a_approvals: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    actions: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    remaining: list[Mapping[str, Any]] = []
    pr_cache: dict[tuple[str, int], Mapping[str, Any] | None] = {}

    def info(ref: tuple[str, int]) -> Mapping[str, Any] | None:
        if ref not in pr_cache:
            try:
                pr_cache[ref] = pr_info(*ref)
            except Exception:
                pr_cache[ref] = None
        return pr_cache[ref]

    for d in open_debts:
        if str(d.get("status") or "open").lower() != "open":
            continue
        ref = _de.debt_pr_ref(d)
        if ref is not None:
            st = info(ref) or {}
            state = str(st.get("state") or "").strip().lower()
            if state == "closed":
                actions.append(_action(d, "source_pr_closed", f"{ref[0]}#{ref[1]}"))
                continue
            if state == "merged":
                if st.get("landed") is True:
                    actions.append(_action(d, "source_pr_merged", f"{ref[0]}#{ref[1]}", note="accepted_and_superseded"))
                    continue
                notes.append(_action(d, "merge_not_landed" if st.get("landed") is False else "merge_landing_unknown",
                                     f"{ref[0]}#{ref[1]}"))
        remaining.append(d)

    groups: dict[tuple[str, ...], list[Mapping[str, Any]]] = {}
    for d in remaining:
        groups.setdefault(dedup_key(d), []).append(d)
    survivors: list[Mapping[str, Any]] = []
    for items in groups.values():
        ordered = sorted(items, key=lambda x: (str(x.get("created_at") or ""), str(x.get("debt_id") or "")))
        canonical = ordered[0]
        survivors.append(canonical)
        for dup in ordered[1:]:
            actions.append(_action(dup, "duplicate", str(canonical.get("debt_id") or ""),
                                   duplicate_of=str(canonical.get("debt_id") or "")))

    approvals = gate_a_approvals or {}
    for d in survivors:
        gate = str(d.get("gate") or "").lower()
        created = _parse_ts(d.get("created_at"))
        if gate == "gate_b":
            ref = _de.debt_pr_ref(d)
            if ref is None:
                continue
            later = _latest_gate_b_after(gate_b_history or [], ref[0], ref[1], created)
            if later is None:
                continue
            reasons = {str(x).strip().lower() for x in (later.get("reasons") or [])}
            if gate_b_reason_code(str(d.get("finding") or "")) not in reasons:
                actions.append(_action(d, "no_longer_reported", f"{ref[0]}#{ref[1]}@{later.get('timestamp_utc')}"))
        elif gate == "gate_a":
            ap = approvals.get(str(d.get("card_key") or "").strip())
            if not isinstance(ap, Mapping):
                continue
            at = _parse_ts(ap.get("approved_at"))
            if at is not None and created is not None and at > created:
                actions.append(_action(d, "no_longer_reported", f"gate-a-approval:{d.get('card_key')}"))
    return {"actions": actions, "notes": notes}


def _action(d: Mapping[str, Any], reason: str, ref: str, *, note: str = "", duplicate_of: str = "") -> dict[str, Any]:
    return {
        "debt_id": str(d.get("debt_id") or ""),
        "family": str(d.get("family") or ""),
        "repo": str(d.get("repo") or ""),
        "gate": str(d.get("gate") or ""),
        "src_ref": str(d.get("src_ref") or ""),
        "reason": reason,
        "ref": ref,
        "note": note,
        "duplicate_of": duplicate_of,
    }


def _append_audit(path: pathlib.Path, records: list[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(_mask(json.dumps(dict(rec), sort_keys=True)) + "\n")


def reconcile_debt(
    store: Any,
    *,
    families: list[str] | tuple[str, ...] | None = None,
    apply: bool = False,
    audit_path: str | pathlib.Path,
    pr_info: Callable[[str, int], Mapping[str, Any] | None],
    gate_b_history: list[Mapping[str, Any]] | None = None,
    gate_a_approvals: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    mode = "apply" if apply else "dry_run"
    run_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    fams = [str(f).strip().upper() for f in (families or store.families_with_open_debt()) if str(f).strip()]
    resolved = {r: 0 for r in REASONS}
    before: dict[str, int] = {}
    after: dict[str, int] = {}
    audit: list[dict[str, Any]] = []
    notes_count = 0
    for fam in fams:
        rows = list(store.open_debt_for(family=fam))
        before[fam] = len(rows)
        plan = plan_family(rows, pr_info=pr_info, gate_b_history=gate_b_history, gate_a_approvals=gate_a_approvals)
        for note in plan["notes"]:
            notes_count += 1
            audit.append({**note, "mode": mode, "run_at": run_at, "applied": False})
        for act in plan["actions"]:
            changed = False
            if apply:
                out = store.mark_resolved(act["debt_id"], reason=act["reason"], ref=act["ref"] or act["src_ref"] or "reconcile",
                                          duplicate_of=act.get("duplicate_of") or "")
                changed = bool(out.get("changed"))
            if (not apply) or changed:
                resolved[act["reason"]] = resolved.get(act["reason"], 0) + 1
                audit.append({**act, "mode": mode, "run_at": run_at, "applied": bool(apply and changed)})
        after[fam] = len(store.open_debt_for(family=fam))
    audit.append({"event": "reconcile_run", "mode": mode, "run_at": run_at, "families": fams,
                  "before": before, "after": after, "resolved": resolved, "notes": notes_count})
    _append_audit(pathlib.Path(audit_path), audit)
    return {"mode": mode, "run_at": run_at, "before": before, "after": after, "resolved": resolved,
            "notes": notes_count, "families": fams}


def _gh_env() -> dict[str, str]:
    env = dict(os.environ)
    if not env.get("GH_TOKEN"):
        tok_script = pathlib.Path("/opt/agent-host/bin/gh-app-token.sh")
        if tok_script.is_file():
            proc = subprocess.run([str(tok_script)], capture_output=True, text=True, timeout=15, shell=False, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                env["GH_TOKEN"] = proc.stdout.strip()
    return env


class GhPrInfo:
    """PR state plus merge-landed check, one cached listing per repository."""

    def __init__(self) -> None:
        self.env = _gh_env()
        self.cache: dict[str, dict[int, dict[str, Any]]] = {}
        self.defaults: dict[str, str] = {}
        self.landed: dict[tuple[str, str], bool | None] = {}

    def _run(self, args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(args, capture_output=True, text=True, timeout=60, shell=False, check=False, env=self.env)

    def _load(self, repo: str) -> dict[int, dict[str, Any]]:
        if repo in self.cache:
            return self.cache[repo]
        out: dict[int, dict[str, Any]] = {}
        proc = self._run(["gh", "pr", "list", "-R", repo, "--state", "all", "--limit", "1000",
                          "--json", "number,state,mergeCommit,baseRefName"])
        if proc.returncode == 0:
            for item in json.loads(proc.stdout or "[]"):
                if isinstance(item, dict) and item.get("number") is not None:
                    mc = item.get("mergeCommit") or {}
                    out[int(item["number"])] = {
                        "state": str(item.get("state") or "").strip().lower(),
                        "merge_sha": str((mc or {}).get("oid") or ""),
                        "base": str(item.get("baseRefName") or ""),
                    }
        self.cache[repo] = out
        return out

    def _default_branch(self, repo: str) -> str:
        if repo not in self.defaults:
            proc = self._run(["gh", "api", f"repos/{repo}", "--jq", ".default_branch"])
            self.defaults[repo] = proc.stdout.strip() if proc.returncode == 0 else ""
        return self.defaults[repo]

    def _landed(self, repo: str, sha: str, base: str) -> bool | None:
        if not sha:
            return None
        key = (repo, sha)
        if key in self.landed:
            return self.landed[key]
        branch = base or self._default_branch(repo)
        default = self._default_branch(repo) or branch
        result: bool | None = None
        if default:
            proc = self._run(["gh", "api", f"repos/{repo}/compare/{sha}...{default}", "--jq", ".status"])
            if proc.returncode == 0:
                status = proc.stdout.strip()
                result = status in ("ahead", "identical")
            elif "404" in (proc.stderr or ""):
                result = False
        self.landed[key] = result
        return result

    def __call__(self, repo: str, number: int) -> dict[str, Any] | None:
        item = self._load(str(repo)).get(int(number))
        if item is None:
            return None
        landed = None
        if item["state"] == "merged":
            landed = self._landed(str(repo), item["merge_sha"], item["base"])
        return {"state": item["state"], "landed": landed, "merge_sha": item["merge_sha"]}


def load_gate_b_history(path: str | pathlib.Path | None = None) -> list[dict[str, Any]]:
    p = pathlib.Path(path) if path else pathlib.Path(_cfg_mod.gate_b_prod_env()["ledger_path"])
    if not p.is_file():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def load_gate_a_approvals(path: str | pathlib.Path | None = None) -> dict[str, Any]:
    if path is None:
        path = _cfg_mod.chief_feed_env().get("approvals_path")
    p = pathlib.Path(str(path))
    if not p.is_file():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def default_audit_path() -> pathlib.Path:
    return pathlib.Path(_cfg_mod.gate_b_prod_env()["ledger_path"]).parent.parent / "debt" / "reconcile-audit.jsonl"


def run_configured_reconcile(*, apply: bool, families: list[str] | None = None) -> dict[str, Any]:
    store = _HOOKS.get("debt_store") or _de.open_debt_store(_cfg_mod.load())
    pr_info = _HOOKS.get("pr_info") or GhPrInfo()
    history = _HOOKS.get("gate_b_history")
    if history is None:
        history = load_gate_b_history()
    approvals = _HOOKS.get("gate_a_approvals")
    if approvals is None:
        approvals = load_gate_a_approvals()
    audit = _HOOKS.get("audit_path") or default_audit_path()
    return reconcile_debt(store, families=families, apply=apply, audit_path=audit, pr_info=pr_info,
                          gate_b_history=history, gate_a_approvals=approvals)


@activity.defn(name="debt_reconcile_activity")
def debt_reconcile_activity(payload: dict[str, Any]) -> dict[str, Any]:
    apply = bool(payload.get("apply", True))
    fams = payload.get("families")
    return run_configured_reconcile(apply=apply, families=list(fams) if fams else None)


@workflow.defn(name="DebtReconcileWorkflow")
class DebtReconcileWorkflow:
    """Scheduled debt lifecycle reconciliation."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            "debt_reconcile_activity",
            payload or {"apply": True},
            start_to_close_timeout=timedelta(minutes=15),
        )


async def ensure_debt_reconcile_schedule(client: Any, *, interval_s: int = 900, apply: bool = True) -> dict[str, Any]:
    """Idempotently ensure Temporal Schedule 'debt-reconcile' (SKIP overlap)."""
    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            DebtReconcileWorkflow.run,
            {"apply": bool(apply)},
            id="/plt/orchestrator/debt-reconcile/v01",
            task_queue="chief-plt",
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=int(interval_s)))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=False),
    )
    try:
        await client.create_schedule(SCHEDULE_ID, sched)
        return {"schedule_id": SCHEDULE_ID, "already_exists": False}
    except Exception as exc:
        if "already exists" in str(exc).lower():
            return {"schedule_id": SCHEDULE_ID, "already_exists": True}
        raise
