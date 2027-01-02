"""Debt lifecycle reconciliation (Temporal-native schedule, no new runtime dependency).

Applies, in order:
  (a) resolve open debt whose source PR is closed (source_pr_closed) or merged and landed
      (source_pr_merged). A merged PR whose merge is not confirmed landed stays open.
  (b) resolve a finding that a later Gate B decision on the same PR, or a later Gate A approval
      of the same card, no longer reports (no_longer_reported). Internal orchestrator debt is excluded.
  (c) deduplicate identical findings per family on repo, rule/category, file and normalized
      message; the oldest still-active finding stays canonical and the others link to it.
      Repair duplicates whose canonical is no longer open.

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


def index_gate_b_history(history: list[Mapping[str, Any]] | None) -> dict[tuple[str, int], list[Mapping[str, Any]]]:
    idx: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
    for rec in history or []:
        try:
            key = (str(rec.get("repo") or ""), int(rec.get("pr_number")))
        except (TypeError, ValueError):
            continue
        idx.setdefault(key, []).append(rec)
    return idx


def superseded_ref(
    d: Mapping[str, Any],
    *,
    gate_b_index: Mapping[tuple[str, int], list[Mapping[str, Any]]],
    gate_a_approvals: Mapping[str, Mapping[str, Any]] | None = None,
) -> str | None:
    """Evidence that a later gate decision superseded this debt, or None if it is still active."""
    gate = str(d.get("gate") or "").lower()
    created = _parse_ts(d.get("created_at"))
    if gate == "gate_b":
        # Internal orchestrator debt is closed only when its source PR ends or it is explicitly cleared.
        if not _de.is_gate_b_reported_debt(d):
            return None
        ref = _de.debt_pr_ref(d)
        if ref is None:
            return None
        later = _latest_gate_b_after(list(gate_b_index.get(ref, [])), ref[0], ref[1], created)
        if later is None:
            return None
        reasons = {str(x).strip().lower() for x in (later.get("reasons") or [])}
        if gate_b_reason_code(str(d.get("finding") or "")) not in reasons:
            return f"{ref[0]}#{ref[1]}@{later.get('timestamp_utc')}"
    elif gate == "gate_a":
        # Gate A writes the approval right after it records its findings as debt, so a later
        # approval timestamp is the same review, not a later decision that clears the findings.
        # Owner rule: Gate A findings stay debt for the family's next job until that debt is
        # cleared explicitly. They are never superseded by the approval of the reviewed card.
        return None
    return None


def plan_family(
    open_debts: list[Mapping[str, Any]],
    *,
    pr_info: Callable[[str, int], Mapping[str, Any] | None],
    gate_b_history: list[Mapping[str, Any]] | None = None,
    gate_a_approvals: Mapping[str, Mapping[str, Any]] | None = None,
    all_debts: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    actions: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    remaining: list[Mapping[str, Any]] = []
    pr_cache: dict[tuple[str, int], Mapping[str, Any] | None] = {}
    b_index = index_gate_b_history(gate_b_history)

    def info(ref: tuple[str, int]) -> Mapping[str, Any] | None:
        if ref not in pr_cache:
            try:
                pr_cache[ref] = pr_info(*ref)
            except Exception:
                pr_cache[ref] = None
        return pr_cache[ref]

    def emit(d: Mapping[str, Any], reason: str, ref: str, *, note: str = "", duplicate_of: str = "") -> None:
        act = _action(d, reason, ref, note=note, duplicate_of=duplicate_of)
        if str(d.get("status") or "open").lower() != "open":
            act["repair"] = True
            act["target_status"] = "open" if reason == "reopened" else ("duplicate" if reason == "duplicate" else "resolved")
            act["expected"] = {
                "status": str(d.get("status") or ""),
                "resolve_reason": str(d.get("resolve_reason") or ""),
                "duplicate_of": str(d.get("duplicate_of") or ""),
            }
        actions.append(act)

    def active(d: Mapping[str, Any]) -> bool:
        ref = _de.debt_pr_ref(d)
        if ref is not None:
            st = info(ref) or {}
            state = str(st.get("state") or "").strip().lower()
            if state == "closed":
                emit(d, "source_pr_closed", f"{ref[0]}#{ref[1]}")
                return False
            if state == "merged":
                if st.get("landed") is True:
                    emit(d, "source_pr_merged", f"{ref[0]}#{ref[1]}", note="accepted_and_superseded")
                    return False
                notes.append(_action(d, "merge_not_landed" if st.get("landed") is False else "merge_landing_unknown",
                                     f"{ref[0]}#{ref[1]}"))
        evidence = superseded_ref(d, gate_b_index=b_index, gate_a_approvals=gate_a_approvals)
        if evidence is not None:
            emit(d, "no_longer_reported", evidence)
            return False
        return True

    seen: set[str] = set()
    for d in open_debts:
        if str(d.get("status") or "open").lower() != "open":
            continue
        seen.add(str(d.get("debt_id") or ""))
        if active(d):
            remaining.append(d)

    for d in all_debts or []:
        did = str(d.get("debt_id") or "")
        if did in seen:
            continue
        if (d.get("status") == "resolved" and d.get("resolve_reason") == "no_longer_reported"
                and str(d.get("gate") or "").lower() == "gate_b" and not _de.is_gate_b_reported_debt(d)):
            if active(d):
                remaining.append(d)

    carried = _HOOKS.get("carried_debt_ids")
    if carried is None:
        carried = carried_debt_ids()
    for d in all_debts or []:
        did = str(d.get("debt_id") or "")
        if did in seen or carried is None:
            continue
        if (d.get("status") == "resolved" and d.get("resolve_reason") == "no_longer_reported"
                and str(d.get("gate") or "").lower() == "gate_a"
                and str(d.get("resolve_ref") or "").startswith("gate-a-approval:")):
            # Wrongly resolved by the approval of the same review. Reopen it unless a dispatch
            # already carried it as debt.
            if did not in carried:
                seen.add(did)
                remaining.append(d)

    def order_key(x: Mapping[str, Any]) -> tuple[str, str]:
        return (str(x.get("created_at") or ""), str(x.get("debt_id") or ""))

    groups: dict[tuple[str, ...], list[Mapping[str, Any]]] = {}
    for d in remaining:
        groups.setdefault(dedup_key(d), []).append(d)

    canonical_by_key: dict[tuple[str, ...], str] = {}
    open_canonical: set[str] = set()
    for key, items in groups.items():
        # Existing open debt stays canonical ahead of previously closed records.
        ordered = sorted(items, key=lambda x: (str(x.get("status") or "open").lower() != "open", order_key(x)))
        canonical = ordered[0]
        cid = str(canonical.get("debt_id") or "")
        canonical_by_key[key] = cid
        open_canonical.add(cid)
        if str(canonical.get("status") or "open").lower() != "open":
            emit(canonical, "reopened", str(canonical.get("src_ref") or "reconcile"), note="internal_debt_wrongly_resolved")
        for dup in ordered[1:]:
            emit(dup, "duplicate", cid, duplicate_of=cid)

    orphans: list[Mapping[str, Any]] = []
    for d in all_debts or []:
        if _de._is_duplicate(d) and str(d.get("duplicate_of") or "") not in open_canonical:
            orphans.append(d)
    for d in sorted(orphans, key=order_key):
        if not active(d):
            continue
        key = dedup_key(d)
        cid = canonical_by_key.get(key)
        if cid is None:
            cid = str(d.get("debt_id") or "")
            canonical_by_key[key] = cid
            open_canonical.add(cid)
            emit(d, "reopened", str(d.get("src_ref") or "reconcile"), note="orphaned_duplicate_promoted")
        elif str(d.get("duplicate_of") or "") != cid or d.get("status") != "duplicate":
            emit(d, "duplicate", cid, duplicate_of=cid, note="orphaned_duplicate_relinked")
    # Make replacement canonical records open before linking other records to them.
    actions.sort(key=lambda a: 0 if a.get("reason") == "reopened" else 1)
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
    selected = families
    if not selected:
        selected = list(store.families_with_open_debt())
        repair_families = getattr(store, "families_needing_repair", None)
        if callable(repair_families):
            selected = sorted(set(selected) | set(repair_families()))
    fams = [str(f).strip().upper() for f in selected if str(f).strip()]
    resolved = {r: 0 for r in REASONS}
    reopened = 0
    repaired_closed = 0
    before: dict[str, int] = {}
    after: dict[str, int] = {}
    audit: list[dict[str, Any]] = []
    notes_count = 0
    for fam in fams:
        rows = list(store.open_debt_for(family=fam))
        before[fam] = len(rows)
        read_all = getattr(store, "all_debt_for", None)
        all_rows = list(read_all(family=fam)) if callable(read_all) else None
        plan = plan_family(rows, pr_info=pr_info, gate_b_history=gate_b_history, gate_a_approvals=gate_a_approvals,
                           all_debts=all_rows)
        for note in plan["notes"]:
            notes_count += 1
            audit.append({**note, "mode": mode, "run_at": run_at, "applied": False})
        for act in plan["actions"]:
            changed = False
            if apply:
                if act.get("repair"):
                    out = store.apply_debt_repair(
                        act["debt_id"], expected=act["expected"], status=act["target_status"],
                        reason="" if act["target_status"] == "open" else act["reason"],
                        ref=act["ref"] or act["src_ref"] or "reconcile",
                        duplicate_of=act.get("duplicate_of") or "",
                    )
                else:
                    out = store.mark_resolved(act["debt_id"], reason=act["reason"], ref=act["ref"] or act["src_ref"] or "reconcile",
                                              duplicate_of=act.get("duplicate_of") or "")
                changed = bool(out.get("changed"))
            if (not apply) or changed:
                if act.get("repair"):
                    if act.get("target_status") == "open":
                        reopened += 1
                    else:
                        repaired_closed += 1
                else:
                    resolved[act["reason"]] = resolved.get(act["reason"], 0) + 1
                audit.append({**act, "mode": mode, "run_at": run_at, "applied": bool(apply and changed)})
        after[fam] = len(store.open_debt_for(family=fam))
    audit.append({"event": "reconcile_run", "mode": mode, "run_at": run_at, "families": fams,
                  "before": before, "after": after, "resolved": resolved, "reopened": reopened, "repaired_closed": repaired_closed,
                    "notes": notes_count})
    _append_audit(pathlib.Path(audit_path), audit)
    return {"mode": mode, "run_at": run_at, "before": before, "after": after, "resolved": resolved,
            "reopened": reopened, "repaired_closed": repaired_closed, "notes": notes_count, "families": fams}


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


def carried_debt_ids() -> set[str] | None:
    """Debt ids that a routed dispatch already carried, or None when the routing ledger is unavailable."""
    try:
        from . import agent_economics_ledger as _ael
        led = _ael.PgAgentEconomicsLedger()
        out = led._psql(  # noqa: SLF001 - read-only query on the append-only routing ledger
            f"SELECT DISTINCT jsonb_array_elements_text(debt_ids) FROM {led.schema}.routing_ledger "
            "WHERE debt_escalation AND NOT COALESCE(backfilled, false)"
        )
    except Exception:
        return None
    return {ln.strip() for ln in str(out).splitlines() if ln.strip().startswith("DEBT-")}


def active_dispatch_debt(debts: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return debt that is open and has not been superseded by a later gate decision."""
    if not debts:
        return []
    history = _HOOKS.get("gate_b_history")
    approvals = _HOOKS.get("gate_a_approvals")
    if history is None:
        history = load_gate_b_history() if any(str(d.get("gate") or "").lower() == "gate_b" for d in debts) else []
    if approvals is None:
        approvals = load_gate_a_approvals() if any(str(d.get("gate") or "").lower() == "gate_a" for d in debts) else {}
    idx = index_gate_b_history(history)
    return [
        dict(d) for d in debts
        if str(d.get("status") or "open").lower() == "open"
        and superseded_ref(d, gate_b_index=idx, gate_a_approvals=approvals) is None
    ]


def recheck_routing_debt(payload: Mapping[str, Any], decision: Mapping[str, Any]) -> dict[str, Any]:
    """Final routing check: only debt still active at dispatch routing may raise the tier."""
    from . import chief_feed as CF
    from . import model_routing as MR

    out = dict(decision)
    store = CF._RUNTIME_HOOKS.get("debt_store")
    ids: list[str] = []
    for raw in list(out.get("debt_ids") or []) + list(payload.get("debt_ids") or []):
        did = str(raw).strip()
        if did and did not in ids:
            ids.append(did)
    if store is None or not ids:
        return out

    families: list[str] = []
    fam = str(payload.get("family") or out.get("family") or "").strip().upper()
    if fam:
        families.append(fam)
    for did in ids:
        m = re.match(r"^DEBT-([A-Z][A-Z0-9]*)-", did)
        if m and m.group(1) not in families:
            families.append(m.group(1))

    rows: list[dict[str, Any]] = []
    for f in families:
        rows.extend(store.open_debt_for(family=f))
    by_id = {str(d.get("debt_id") or ""): d for d in rows}

    from .debt_scope import DebtScope
    repo = str(payload.get("repo") or "").strip()
    scope = DebtScope(repo=repo, card=str(payload.get("card_key") or out.get("card_key") or ""), order=payload)
    attached = scope.filter(by_id[i] for i in ids if i in by_id)
    relevant = list(attached)
    alternatives = scope.filter([
        d for d in rows
        if str(d.get("family") or "").upper() == fam
        and (not repo or str(d.get("repo") or "") == repo)
        and str(d.get("debt_id") or "") not in ids
    ])
    current = {str(d["debt_id"]): d for d in active_dispatch_debt(relevant + alternatives)}
    lookup = CF._RUNTIME_HOOKS.get("pr_state_lookup") or CF._pr_state_lookup

    def eligible(items: list[dict[str, Any]], limit: int) -> list[str]:
        selected = _de.select_debt_for_dispatch(items, limit=limit, pr_state=lookup)
        chosen = set(selected["escalating_ids"])
        return [str(d["debt_id"]) for d in items if str(d["debt_id"]) in chosen]

    kept = eligible([current[i] for i in ids if i in current], max(1, len(ids)))
    dropped = [i for i in ids if i not in kept]
    original = [str(i) for i in (out.get("debt_ids") or [])]
    if not dropped and kept == original:
        return out

    try:
        limit = _de.debt_attach_limit()
    except Exception:
        limit = _de.DEFAULT_DEBT_ATTACH_LIMIT
    limit = min(limit, _de.DEFAULT_DEBT_ATTACH_LIMIT)

    # If every carried debt ended, other real open debt for the same family/repo still raises the tier.
    replacements: list[str] = []
    if dropped and not kept:
        candidates = [current[str(d["debt_id"])] for d in alternatives if str(d["debt_id"]) in current]
        selected = _de.select_debt_for_dispatch(candidates, limit=limit, pr_state=lookup)
        replacements = list(selected["escalating_ids"])
    final_ids = (kept + replacements)[:limit]

    note = ""
    if dropped:
        note += " dispatch_recheck_removed=" + ",".join(dropped)
    if replacements:
        note += " dispatch_recheck_added=" + ",".join(replacements)

    if kept and kept == original[:len(kept)] and len(kept) == len(original) and kept == final_ids:
        return out
    if kept and out.get("debt_escalation") is True:
        # Remaining real debt still escalates; preserve the already scored decision.
        rationale = re.sub(r" debt_escalation=true debt_ids=\S+(?: uplift=\+\d+)?", "", str(out.get("rationale") or ""))
        uplift = int(out.get("tier_uplift") or 0)
        out["debt_ids"] = final_ids
        out["rationale"] = rationale + f" debt_escalation=true debt_ids={','.join(final_ids)} uplift=+{uplift}" + note
        return out

    band = _de.resolve_recovery_band({"band": out.get("band"), "routing_decision": out,
                                      "capability_tier": payload.get("capability_tier")})
    if not band:
        band = _de.resolve_recovery_band(payload)
    if not band:
        raise MR.MissingRoutingDecisionError("refusing dispatch recheck: no scored band")

    if not final_ids and payload.get("order_path"):
        op = pathlib.Path(os.path.expanduser(str(payload["order_path"])))
        if op.is_file():
            header = op.read_text(encoding="utf-8", errors="replace").split("\n\n", 1)[0]
            target = re.search(r"(?im)^RoutingTier:[ \t]*(T[1-4])[ \t]*$", header)
            rework = re.search(r"(?im)^ReworkPr:[ \t]*\d+[ \t]*$", header)
            if target and rework:
                # Cap rework stores a reduced band to compensate for debt uplift; keep its per-PR budget tier.
                target_band = "S" + target.group(1).upper()[1:]
                if target_band > band:
                    band = target_band

    rounds = int(out.get("rework_round") or 0)
    fresh = dict(MR.compute_routing_decision(
        card_key=str(out.get("card_key") or payload.get("card_key") or fam),
        family=fam,
        role=str(out.get("role") or payload.get("role") or "implementer"),
        band=band,
        risk_flags=list(out.get("flags") or []),
        failed_rounds=rounds,
        debt_ids=final_ids,
    ))
    if out.get("prompt_sha256"):
        fresh["prompt_sha256"] = out["prompt_sha256"]
    fresh["rationale"] = str(fresh.get("rationale") or "") + note
    return fresh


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
