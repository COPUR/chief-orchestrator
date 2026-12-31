"""Production Gate B autonomous merge, post-merge deploy/revert, and Temporal schedule (PLT-275).

Schedule: gate-b-merge (namespace agentops, 10-15m, overlap SKIP).
WorkflowIdPattern: /plt/gate-b-merge/orchestrator/v01/{activity}
Production is the only active mode (config paused=True -> paused, never dry-run).
"""

from __future__ import annotations

import asyncio
import datetime as _dt
from datetime import datetime, timedelta, timezone
import json
import logging
import pathlib
import re
import subprocess
from typing import Any, Callable, Mapping

from temporalio import activity, workflow

with workflow.unsafe.imports_passed_through():
    from temporalio.client import (
        Schedule,
        ScheduleActionStartWorkflow,
        ScheduleIntervalSpec,
        ScheduleOverlapPolicy,
        SchedulePolicy,
        ScheduleSpec,
        ScheduleState,
    )
    from . import config as _cfg_mod
    from . import debt_escalation as _de
    from .gate_b import GateBDecisionStore
    from .gate_b_checks import (
        gh_required_check_snapshot,
        is_transient_gate_b_error,
        listed_check_fingerprint,
        normalize_listed_checks,
    )
    from .mask import mask as _mask

ORCHESTRATOR_REPO = "COPUR/chief-orchestrator"
# Reasons that still refuse a merge: CI not green on the head, or GitHub reports a conflict.
MERGE_BLOCKING_REASONS = frozenset({"ci_failed", "ci_pending", "not_mergeable"})
WORKFLOW_ID_PATTERN = "/plt/gate-b-merge/orchestrator/v01/{activity}"
_GATE_B_HOOKS: dict[str, Any] = {}
_LOGGER = logging.getLogger("orchestrator.gate_b_prod")
_DEP_MANIFEST_NAMES = frozenset({"requirements.txt", "requirements-dev.txt", "pyproject.toml", "package.json", "pom.xml", "Cargo.toml", "go.mod"})


def set_gate_b_runtime_hooks(**hooks: Any) -> dict[str, Any]:
    """Install optional Gate B runtime hooks (used by worker boot and tests)."""
    for k, v in hooks.items():
        if v is not None:
            _GATE_B_HOOKS[k] = v
    return dict(_GATE_B_HOOKS)


def get_gate_b_runtime_hooks() -> dict[str, Any]:
    """Return a copy of currently installed Gate B runtime hooks."""
    return dict(_GATE_B_HOOKS)


def clear_gate_b_runtime_hooks() -> None:
    """Clear all Gate B runtime hooks."""
    _GATE_B_HOOKS.clear()


def _default_gh_runner(cmd: list[str], *, timeout: int = 30) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, shell=False, check=False)
    except OSError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def gh_list_open_prs(
    repo: str,
    *,
    gh_app_bin: str | None = None,
    runner: Callable[..., tuple[int, str, str]] | None = None,
) -> list[dict[str, Any]]:
    """List open non-draft PRs for repo via the GitHub App helper."""
    gh_bin = gh_app_bin or _cfg_mod.gate_b_prod_env()["gh_app_bin"]
    run_fn = runner or _default_gh_runner
    cmd = [
        gh_bin, "pr", "list", "--repo", repo, "--state", "open",
        "--json", "number,headRefOid,isDraft,author,mergeable,title,body,files,statusCheckRollup,comments",
    ]
    rc, stdout, stderr = run_fn(cmd, timeout=30)
    if rc != 0:
        raise RuntimeError(_mask(f"gh_list_open_prs failed for {repo} (rc={rc}): {stderr}"))
    raw = json.loads(stdout) if stdout.strip() else []
    return filter_scannable_prs(raw if isinstance(raw, list) else [])


def gh_fetch_head_sha(
    repo: str,
    pr_number: int,
    *,
    gh_app_bin: str | None = None,
    runner: Callable[..., tuple[int, str, str]] | None = None,
) -> str:
    """Fetch live PR head SHA immediately before squash-merge."""
    gh_bin = gh_app_bin or _cfg_mod.gate_b_prod_env()["gh_app_bin"]
    run_fn = runner or _default_gh_runner
    rc, stdout, stderr = run_fn([gh_bin, "pr", "view", str(pr_number), "--repo", repo, "--json", "headRefOid"], timeout=30)
    if rc != 0:
        raise RuntimeError(_mask(f"gh_fetch_head_sha failed for {repo}#{pr_number}: {stderr}"))
    obj = json.loads(stdout) if stdout.strip() else {}
    return str(obj.get("headRefOid") or "").strip()


def gh_squash_merge(
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    gh_app_bin: str | None = None,
    runner: Callable[..., tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Squash-merge PR via GitHub App helper pinned to exact head_sha (--match-head-commit)."""
    gh_bin = gh_app_bin or _cfg_mod.gate_b_prod_env()["gh_app_bin"]
    run_fn = runner or _default_gh_runner
    cmd = [gh_bin, "pr", "merge", str(pr_number), "--repo", repo, "--squash", "--match-head-commit", head_sha]
    rc, stdout, stderr = run_fn(cmd, timeout=60)
    if rc != 0:
        raise RuntimeError(_mask(f"gh_squash_merge failed for {repo}#{pr_number}: {stderr}"))
    return {"merge_sha": head_sha, "output": _mask(stdout.strip())}


def parse_gate_b_audit_comment(
    comments: list[Mapping[str, Any]],
    *,
    head_sha: str,
    author: str,
    owning_chief: str,
    trusted_auditors: set[str],
) -> dict[str, Any]:
    """Parse latest trusted non-author/non-chief GATE-B-AUDIT comment matching exact head_sha."""
    trusted_low = {a.strip().lower() for a in trusted_auditors if a.strip()}
    author_low = str(author or "").strip().lower()
    chief_low = str(owning_chief or "").strip().lower()
    for c in reversed(comments or []):
        body = str(c.get("body") or "")
        if "[GATE-B-AUDIT]" not in body and "gate-b-audit" not in body.lower():
            continue
        raw_auth = c.get("author")
        auditor = str(raw_auth.get("login") if isinstance(raw_auth, Mapping) else raw_auth or "").strip().lower()
        if not auditor or (trusted_low and auditor not in trusted_low):
            continue
        if auditor == author_low or (chief_low and auditor in (chief_low, f"chief-{chief_low}")):
            continue
        m = re.search(r"(\{.*\})", body, flags=re.DOTALL)
        if not m:
            continue
        try:
            payload = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if str(payload.get("sha") or "").strip() != head_sha:
            continue
        b_cov = float(payload.get("bundle_cov") or 0.0)
        m_cov = float(payload.get("min_module_cov") or 0.0)
        return {
            "marker": True,
            "sha": head_sha,
            "verdict": str(payload.get("verdict") or "").strip().upper(),
            "auditor": auditor,
            "coverage_ok": b_cov >= 85.0 and m_cov >= 85.0,
            "bundle_cov": b_cov,
            "min_module_cov": m_cov,
            "integrity_ok": bool(payload.get("integrity_ok")),
            "open_blockers": int(payload.get("open_blockers") or 0),
        }
    return {"marker": False, "sha": "", "verdict": "", "auditor": "", "coverage_ok": False, "integrity_ok": False}


def collect_pr_gate_inputs(
    repo: str,
    raw_pr: Mapping[str, Any],
    *,
    owning_chief: str,
    repo_language: str = "python",
    trusted_auditors: set[str] | None = None,
) -> dict[str, Any]:
    """Derive exact-SHA Gate B inputs from raw GitHub App PR payload (missing inputs fail closed)."""
    head_sha = str(raw_pr.get("headRefOid") or raw_pr.get("head_sha") or "").strip()
    raw_auth = raw_pr.get("author")
    author = str(raw_auth.get("login") if isinstance(raw_auth, Mapping) else raw_auth or "").strip()
    checks = list(raw_pr.get("statusCheckRollup") or [])
    if not checks:
        ci_status = "pending"
    elif any(str(ch.get("status") or "").upper() in ("QUEUED", "IN_PROGRESS", "PENDING") for ch in checks):
        ci_status = "pending"
    elif all(str(ch.get("conclusion") or "").upper() in ("SUCCESS", "NEUTRAL", "SKIPPED") for ch in checks):
        ci_status = "green"
    else:
        ci_status = "failed"

    files = [str(f.get("path") if isinstance(f, Mapping) else f) for f in (raw_pr.get("files") or [])]
    gherkin_ok = any(fp.endswith(".feature") for fp in files)
    dep_changed = any(pathlib.Path(fp).name in _DEP_MANIFEST_NAMES for fp in files)
    dep_adoption_ok = (not dep_changed) or any("docs/adoption/" in fp for fp in files)

    trusted = trusted_auditors if trusted_auditors is not None else _cfg_mod.gate_b_prod_env()["trusted_auditors"]
    audit = parse_gate_b_audit_comment(
        list(raw_pr.get("comments") or []),
        head_sha=head_sha,
        author=author,
        owning_chief=owning_chief,
        trusted_auditors=trusted,
    )
    return {
        "repo": repo,
        "repo_language": repo_language,
        "pr_number": int(raw_pr.get("number") or 0),
        "head_sha": head_sha,
        "card_key": str(raw_pr.get("card_key") or ""),
        "owning_chief": owning_chief,
        "author": author,
        "ci_status": ci_status,
        "audit": audit,
        "coverage_bundle_pct": float(audit.get("bundle_cov") or 0.0),
        "coverage_modules": {"min_module": float(audit.get("min_module_cov") or 0.0)},
        "manifest_intact": bool(audit.get("integrity_ok")),
        "gherkin_ok": gherkin_ok,
        "java_25_ok": True if repo_language != "java" else bool(audit.get("integrity_ok")),
        "dep_adoption_ok": dep_adoption_ok,
        "open_blockers": int(audit.get("open_blockers", 1) if audit.get("marker") else 1),
        "mergeable": str(raw_pr.get("mergeable") or "").upper() == "MERGEABLE",
        "check_state": normalize_listed_checks(checks),
    }


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class GateBProductionLedger:
    """Append-only JSONL ledger for Gate B production decisions (merged/blocked/held/error)."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)

    def append(self, record: Mapping[str, Any]) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safe = dict(record)
        safe.setdefault("timestamp_utc", _now_utc())
        line = _mask(json.dumps(safe, sort_keys=True))
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return safe

    def read_all(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        for ln in self.path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                try:
                    out.append(json.loads(ln))
                except json.JSONDecodeError:
                    continue
        return out


def configured_scan_repos(cfg_data: Mapping[str, Any]) -> list[str]:
    """Return all enabled family repos from config plus COPUR/chief-orchestrator."""
    repos: list[str] = [ORCHESTRATOR_REPO]
    for entry in cfg_data.get("repos") or []:
        if isinstance(entry, Mapping) and entry.get("enabled", True):
            r = str(entry.get("repo") or "").strip()
            if r and r not in repos:
                repos.append(r)
    return repos


def filter_scannable_prs(prs: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Exclude draft PRs from Gate B scanning."""
    return [dict(p) for p in prs if not bool(p.get("isDraft") or p.get("draft"))]


async def ensure_gate_b_merge_schedule(client: Any, *, env_cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Idempotently ensure Temporal Schedule 'gate-b-merge' (agentops, 10-15m, SKIP)."""
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.gate_b_prod_env()
    sid = str(cfg["schedule_id"])
    iv = int(cfg["interval_s"])
    paused = bool(cfg.get("paused", False))
    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            GateBProductionMergeWorkflow.run,
            {"paused": paused},
            id=WORKFLOW_ID_PATTERN.format(activity=sid),
            task_queue="chief-plt",
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=iv))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=paused),
    )
    try:
        await client.create_schedule(sid, sched)
        return {"schedule_id": sid, "interval_s": iv, "overlap_policy": "SKIP", "already_exists": False}
    except Exception as exc:
        if "already exists" in str(exc).lower():
            return {"schedule_id": sid, "interval_s": iv, "overlap_policy": "SKIP", "already_exists": True}
        raise


async def ensure_gate_b_merge_schedule_with_retry(
    client: Any,
    *,
    env_cfg: Mapping[str, Any] | None = None,
    max_attempts: int = 3,
    backoff_s: float = 0.25,
) -> dict[str, Any]:
    """Ensure gate-b-merge schedule at boot with bounded retry and redacted logging."""
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            res = await ensure_gate_b_merge_schedule(client, env_cfg=env_cfg)
            _LOGGER.info("gate-b-merge schedule ensured: %s", res)
            return res
        except Exception as exc:
            last_exc = exc
            _LOGGER.warning("gate-b-merge schedule ensure attempt %d failed: %s", attempt + 1, _mask(str(exc)))
            if attempt < max_attempts - 1 and backoff_s > 0:
                await asyncio.sleep(backoff_s * (attempt + 1))
    raise RuntimeError(_mask(f"gate-b-merge schedule ensure failed after {max_attempts} attempts: {last_exc}"))


def _check_independent_audit(pr: Mapping[str, Any]) -> tuple[bool, str]:
    audit = pr.get("audit")
    if not isinstance(audit, Mapping) or not bool(audit.get("marker")):
        return False, "independent_audit_missing"
    head_sha = str(pr.get("head_sha") or "").strip()
    if str(audit.get("sha") or "").strip() != head_sha:
        return False, "independent_audit_missing"
    auditor = str(audit.get("auditor") or "").strip().lower()
    author = str(pr.get("author") or "").strip().lower()
    chief = str(pr.get("owning_chief") or "").strip().lower()
    if not auditor or auditor == author or (chief and auditor in (chief, f"chief-{chief}")):
        return False, "independent_audit_self_review"
    verdict = str(audit.get("verdict") or "").strip().upper()
    if verdict not in ("PASS", "APPROVED") or not bool(audit.get("coverage_ok")) or not bool(audit.get("integrity_ok")):
        return False, "independent_audit_failed"
    return True, "ok"


def evaluate_pr_gates(pr: Mapping[str, Any]) -> tuple[dict[str, bool], list[str]]:
    """Evaluate all mandatory Gate B production checks on the exact head SHA."""
    reasons: list[str] = []
    ci_st = str(pr.get("ci_status") or "").strip().lower()
    ci_ok = ci_st == "green"
    if not ci_ok:
        reasons.append("ci_pending" if ci_st in ("pending", "in_progress", "queued", "") else "ci_failed")

    audit_ok, audit_reason = _check_independent_audit(pr)
    if not audit_ok:
        reasons.append(audit_reason)

    bundle_cov = float(pr.get("coverage_bundle_pct") or 0.0)
    mod_covs = pr.get("coverage_modules") or {}
    cov_ok = bundle_cov >= 85.0 and all(float(v) >= 85.0 for v in mod_covs.values())
    if not cov_ok:
        reasons.append("coverage_below_85")

    manifest_ok = bool(pr.get("manifest_intact"))
    if not manifest_ok:
        reasons.append("manifest_broken")

    gherkin_ok = bool(pr.get("gherkin_ok"))
    if not gherkin_ok:
        reasons.append("gherkin_missing")

    repo_lang = str(pr.get("repo_language") or "python").strip().lower()
    java_ok = True if repo_lang != "java" else bool(pr.get("java_25_ok"))
    if not java_ok:
        reasons.append("java_25_required")

    dep_ok = bool(pr.get("dep_adoption_ok"))
    if not dep_ok:
        reasons.append("dep_adoption_missing")

    blockers_ok = int(pr.get("open_blockers") or 0) == 0
    if not blockers_ok:
        reasons.append("open_blockers")

    mergeable_ok = bool(pr.get("mergeable"))
    if not mergeable_ok:
        reasons.append("not_mergeable")

    gates = {
        "ci_green": ci_ok,
        "independent_audit": audit_ok,
        "coverage_85": cov_ok,
        "manifest_intact": manifest_ok,
        "gherkin": gherkin_ok,
        "java_25": java_ok,
        "dep_adoption": dep_ok,
        "zero_blockers": blockers_ok,
        "mergeable": mergeable_ok,
    }
    return gates, reasons


def _record_pr_skip(
    *,
    pr: Mapping[str, Any],
    store: GateBDecisionStore,
    ledger: GateBProductionLedger,
    debt_store: Any,
    code: str,
    detail: str,
    check_fp: str,
    fallback_fp: bool = False,
    gates: Mapping[str, Any] | None = None,
    previous_debt: list[dict[str, Any]] | None = None,
    record_store: bool = True,
) -> dict[str, Any]:
    repo = str(pr.get("repo") or "").strip()
    pr_num = int(pr.get("pr_number") or 0)
    head_sha = str(pr.get("head_sha") or "").strip()
    family = str(pr.get("owning_chief") or "PLT").strip().upper()
    pr_ref = f"{repo}#{pr_num}"
    reason = _mask(detail)[:1000]
    ds = debt_store if debt_store is not None else _de.open_debt_store()
    previous = store.get(repo, pr_num, head_sha) if record_store else None
    if (
        previous is not None
        and previous.get("merge_backoff")
        and previous.get("detail") == reason
        and list(previous.get("reasons") or []) == [code]
    ):
        debts = list(previous.get("merge_debt") or [])
    else:
        debts = [
            ds.record_debt(
                family=family,
                repo=repo,
                card_key=str(pr.get("card_key") or "").strip(),
                gate="gate_b",
                finding=_mask(f"gate_b:{code}:{reason}")[:240],
                severity="major",
                src_ref=pr_ref,
            )
        ]
    rec = {
        "status": "debt_recorded",
        "mode": "production",
        "repo": repo,
        "pr_number": pr_num,
        "card_key": str(pr.get("card_key") or "").strip(),
        "head_sha": head_sha,
        "gates": dict(gates or {}),
        "reasons": [code],
        "detail": reason,
        "allow_main_merge": False,
        "family_blocked": False,
        "debt_recorded": list(previous_debt or []) + debts,
        "merge_debt": debts,
        "merge_backoff": True,
        "check_fingerprint": check_fp,
        "fallback_fingerprint": fallback_fp,
    }
    if record_store:
        store.put(repo, pr_num, head_sha, rec)
    ledger.append(rec)
    _LOGGER.warning("Gate B skipped %s: %s: %s", pr_ref, code, reason)
    return rec


def evaluate_and_merge_pr_prod(
    *,
    pr: Mapping[str, Any],
    held_prs: set[str],
    store: GateBDecisionStore,
    ledger: GateBProductionLedger,
    head_sha_fetcher: Callable[[str, int], str],
    merger: Callable[[str, int, str], dict[str, Any]],
    pr_commenter: Callable[[str, int, str], Any] | None = None,
    kaneo_commenter: Callable[[str, str], Any] | None = None,
    rework_escalator: Callable[[str, dict[str, Any]], Any] | None = None,
    deploy_main: Callable[[str], Any] | None = None,
    restart_workers: Callable[[], Any] | None = None,
    health_check: Callable[[], bool] | None = None,
    revert_pr_creator: Callable[[str, str, str], dict[str, Any]] | None = None,
    alert_sender: Callable[[str], Any] | None = None,
    debt_store: Any = None,
    p0_router: Callable[[dict[str, Any]], Any] | None = None,
    nonblocking_gates: bool | None = None,
    required_checks_fetcher: Callable[[str, int, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate a single PR in production mode, merge via GitHub App iff all gates pass, log everywhere."""
    repo = str(pr.get("repo") or "").strip()
    pr_num = int(pr.get("pr_number") or 0)
    head_sha = str(pr.get("head_sha") or "").strip()
    card_key = str(pr.get("card_key") or "").strip()
    owning_chief = str(pr.get("owning_chief") or "PLT").strip().upper()
    pr_ref = f"{repo}#{pr_num}"

    existing = store.get(repo, pr_num, head_sha)
    snapshot: dict[str, Any] | None = None

    def skip(code: str, detail: str, *, gates_now: Mapping[str, Any] | None = None,
             prior: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return _record_pr_skip(
            pr=pr, store=store, ledger=ledger, debt_store=debt_store,
            code=code, detail=detail,
            check_fp=str(snapshot["fingerprint"]) if snapshot is not None else listed_check_fingerprint(pr),
            fallback_fp=snapshot is None,
            gates=gates_now, previous_debt=prior,
        )

    if existing is not None:
        if existing.get("status") in ("merged", "held"):
            return {**existing, "status": "idempotent_replay"}
        if existing.get("status") == "not_mergeable_skipped":
            # Older sweeps made every non-mergeable decision permanent for the head.
            # Reconsider only candidates that GitHub now reports mergeable with green CI.
            reconsider = (
                required_checks_fetcher is not None
                and bool(pr.get("mergeable"))
                and str(pr.get("ci_status") or "").lower() == "green"
            )
            if not reconsider:
                return {**existing, "status": "idempotent_replay"}
        if (
            required_checks_fetcher is not None
            and existing.get("merge_backoff")
            and pr_ref not in held_prs
            and not pr.get("security_blockers")
        ):
            try:
                snapshot = required_checks_fetcher(repo, pr_num, head_sha)
            except Exception as exc:
                if is_transient_gate_b_error(exc):
                    raise
                same = (
                    existing.get("fallback_fingerprint")
                    and existing.get("check_fingerprint") == listed_check_fingerprint(pr)
                    and existing.get("detail") == _mask(str(exc))[:1000]
                )
                if same:
                    return {**existing, "status": "idempotent_replay"}
                return skip("github_pr_error", str(exc))
            if not existing.get("fallback_fingerprint") and existing.get("check_fingerprint") == snapshot.get("fingerprint"):
                return {**existing, "status": "idempotent_replay"}

    if pr_ref in held_prs:
        rec = {
            "status": "held",
            "mode": "production",
            "repo": repo,
            "pr_number": pr_num,
            "card_key": card_key,
            "head_sha": head_sha,
            "gates": {},
            "reasons": ["held_pr"],
        }
        store.put(repo, pr_num, head_sha, rec)
        ledger.append(rec)
        msg = _mask(f"[GATE-B HELD] repo={repo} pr=#{pr_num} sha={head_sha} reasons=['held_pr']")
        if pr_commenter is not None:
            pr_commenter(repo, pr_num, msg)
        if kaneo_commenter is not None and card_key:
            kaneo_commenter(card_key, msg)
        return rec

    gates, reasons = evaluate_pr_gates(pr)
    use_nonblocking = bool(nonblocking_gates) or (debt_store is not None)
    debt_recorded: list[dict[str, Any]] = []
    if use_nonblocking:
        eff_debt_store = debt_store if debt_store is not None else _de.open_debt_store()
        sec_findings = [dict(x) for x in (pr.get("security_blockers") or [])]
        non_sec_findings = [
            {"code": r, "severity": "major", "security": r in ("secrets_detected", "critical_cve"), "message": f"gate_b:{r}"}
            for r in reasons
        ]
        nb = _de.evaluate_nonblocking_gate_b_decision(
            family=owning_chief,
            repo=repo,
            card_key=card_key,
            pr_ref=pr_ref,
            findings=sec_findings + non_sec_findings,
            debt_store=eff_debt_store,
            p0_router=p0_router,
        )
        debt_recorded = list(nb.get("debt_recorded") or [])
        if not nb["allow_main_merge"]:
            rec = {
                "status": "security_blocked",
                "mode": "production",
                "repo": repo,
                "pr_number": pr_num,
                "card_key": card_key,
                "head_sha": head_sha,
                "gates": gates,
                "reasons": [str(x.get("code") or "security_blocker") for x in nb["security_blockers"]],
                "allow_main_merge": False,
                "family_blocked": False,
                "p0_routed": bool(nb["p0_routed"]),
                "debt_recorded": debt_recorded,
            }
            store.put(repo, pr_num, head_sha, rec)
            ledger.append(rec)
            msg = _mask(f"[GATE-B SECURITY_BLOCKED] repo={repo} pr=#{pr_num} sha={head_sha} reasons={rec['reasons']} p0_routed={rec['p0_routed']}")
            if pr_commenter is not None:
                pr_commenter(repo, pr_num, msg)
            if kaneo_commenter is not None and card_key:
                kaneo_commenter(card_key, msg)
            return rec
        # EL-203: Gate B findings other than CI and mergeability are debt, not merge stoppers
        # (owner rules 28-29 Dec 2026). A PR whose CI is green on its head and that GitHub reports
        # mergeable is merged; its findings stay recorded as debt for the family's next work item.
        hard_block = [r for r in reasons if r in MERGE_BLOCKING_REASONS]
        if reasons and hard_block:
            status_val = "not_mergeable_skipped" if "not_mergeable" in reasons else "debt_recorded"
            same_prev = (
                existing is not None
                and existing.get("status") == status_val
                and list(existing.get("reasons") or []) == list(reasons)
            )
            rec = {
                "status": status_val,
                "mode": "production",
                "repo": repo,
                "pr_number": pr_num,
                "card_key": card_key,
                "head_sha": head_sha,
                "gates": gates,
                "reasons": reasons,
                "allow_main_merge": False,
                "family_blocked": False,
                "debt_recorded": debt_recorded,
            }
            store.put(repo, pr_num, head_sha, rec)
            ledger.append(rec)
            if not same_prev:
                msg = _mask(f"[GATE-B {status_val.upper()}] repo={repo} pr=#{pr_num} sha={head_sha} reasons={reasons}")
                if pr_commenter is not None:
                    pr_commenter(repo, pr_num, msg)
                if kaneo_commenter is not None and card_key:
                    kaneo_commenter(card_key, msg)
            if rework_escalator is not None:
                rework_escalator(owning_chief, rec)
            return rec
        cleared_ids = list(pr.get("cleared_debt_ids") or [])
        if cleared_ids:
            _de.verify_and_clear_debt(store=eff_debt_store, family=owning_chief, repo=repo, cleared_ids=cleared_ids, pr_ref=pr_ref)
    elif reasons:
        same_blocked = (
            existing is not None
            and existing.get("status") == "blocked"
            and list(existing.get("reasons") or []) == list(reasons)
        )
        rec = {
            "status": "blocked",
            "mode": "production",
            "repo": repo,
            "pr_number": pr_num,
            "card_key": card_key,
            "head_sha": head_sha,
            "gates": gates,
            "reasons": reasons,
        }
        store.put(repo, pr_num, head_sha, rec)
        ledger.append(rec)
        if not same_blocked:
            msg = _mask(f"[GATE-B BLOCKED] repo={repo} pr=#{pr_num} sha={head_sha} reasons={reasons}")
            if pr_commenter is not None:
                pr_commenter(repo, pr_num, msg)
            if kaneo_commenter is not None and card_key:
                kaneo_commenter(card_key, msg)
        if rework_escalator is not None:
            rework_escalator(owning_chief, rec)
        return rec

    if required_checks_fetcher is not None:
        if snapshot is None:
            try:
                snapshot = required_checks_fetcher(repo, pr_num, head_sha)
            except Exception as exc:
                if is_transient_gate_b_error(exc):
                    raise
                return skip("github_pr_error", str(exc), gates_now=gates, prior=debt_recorded)
        problems = list(snapshot.get("problems") or [])
        if problems or str(snapshot.get("head_sha") or "") != head_sha:
            code = str(snapshot.get("code") or "required_checks_not_green")
            if str(snapshot.get("head_sha") or "") != head_sha:
                code = "head_sha_drifted"
                problems = problems or [f"expected {head_sha}, live {snapshot.get('head_sha') or ''}"]
            gates = dict(gates)
            if code == "required_checks_not_green" or code == "branch_behind":
                gates["ci_green"] = False
            return skip(code, "; ".join(problems), gates_now=gates, prior=debt_recorded)
        live_sha = str(snapshot["head_sha"])
    else:
        live_sha = head_sha_fetcher(repo, pr_num)
    if live_sha != head_sha:
        rec = {
            "status": "blocked",
            "mode": "production",
            "repo": repo,
            "pr_number": pr_num,
            "card_key": card_key,
            "head_sha": head_sha,
            "live_sha": live_sha,
            "gates": gates,
            "reasons": ["head_sha_drifted"],
        }
        ledger.append(rec)
        return rec

    try:
        merge_res = merger(repo, pr_num, head_sha)
    except Exception as exc:
        if is_transient_gate_b_error(exc):
            raise
        if required_checks_fetcher is not None:
            err_low = str(exc).lower()
            conflict = any(tok in err_low for tok in ("not mergeable", "cannot be cleanly created", "merge conflict", "conflict"))
            rec = skip("not_mergeable" if conflict else "merge_rejected", str(exc), gates_now=gates, prior=debt_recorded)
            if rework_escalator is not None:
                rework_escalator(owning_chief, rec)
            return rec
        if not isinstance(exc, RuntimeError):
            raise
        err_low = str(exc).lower()
        if any(tok in err_low for tok in ("not mergeable", "cannot be cleanly created", "merge conflict", "conflict")):
            eff_ds = debt_store if debt_store is not None else _de.open_debt_store()
            d_rec = eff_ds.record_debt(
                family=owning_chief,
                repo=repo,
                card_key=card_key,
                gate="gate_b",
                finding=_mask(f"gate_b:not_mergeable:{exc}")[:240],
                severity="major",
                src_ref=pr_ref,
            )
            rec = {
                "status": "not_mergeable_skipped",
                "mode": "production",
                "repo": repo,
                "pr_number": pr_num,
                "card_key": card_key,
                "head_sha": head_sha,
                "gates": gates,
                "reasons": ["not_mergeable"],
                "allow_main_merge": False,
                "family_blocked": False,
                "debt_recorded": [d_rec],
            }
            store.put(repo, pr_num, head_sha, rec)
            ledger.append(rec)
            if rework_escalator is not None:
                rework_escalator(owning_chief, rec)
            return rec
        raise
    merge_sha = str((merge_res or {}).get("merge_sha") or "").strip()
    if not merge_sha:
        raise RuntimeError(_mask(f"merge failed closed: empty merge_sha for {repo}#{pr_num}"))
    rec: dict[str, Any] = {
        "status": "merged",
        "mode": "production",
        "repo": repo,
        "pr_number": pr_num,
        "card_key": card_key,
        "head_sha": head_sha,
        "merge_sha": merge_sha,
        "gates": gates,
        "reasons": [],
        "family_blocked": False,
        "debt_recorded": debt_recorded,
    }
    if repo == ORCHESTRATOR_REPO:
        if deploy_main is not None:
            deploy_main(merge_sha)
        if restart_workers is not None:
            restart_workers()
        if health_check is not None:
            healthy = bool(health_check())
            rec["health_ok"] = healthy
            if not healthy:
                reason = f"post_merge_health_failed:{merge_sha}"
                if revert_pr_creator is not None:
                    rev = revert_pr_creator(repo, merge_sha, reason)
                    rec["revert_pr"] = (rev or {}).get("revert_pr")
                if alert_sender is not None:
                    alert_sender(_mask(f"[GATE-B REVERT] {repo} merge_sha={merge_sha} reason={reason}"))

    store.put(repo, pr_num, head_sha, rec)
    ledger.append(rec)
    msg = _mask(f"[GATE-B MERGED] repo={repo} pr=#{pr_num} sha={head_sha} merge_sha={merge_sha}")
    if pr_commenter is not None:
        pr_commenter(repo, pr_num, msg)
    if kaneo_commenter is not None and card_key:
        kaneo_commenter(card_key, msg)
    return rec


def run_gate_b_production_sweep(
    *,
    prs: list[Mapping[str, Any]],
    paused: bool,
    store: GateBDecisionStore,
    ledger: GateBProductionLedger,
    head_sha_fetcher: Callable[[str, int], str],
    merger: Callable[[str, int, str], dict[str, Any]],
    held_prs: set[str] | None = None,
    debt_store: Any = None,
    p0_router: Callable[[dict[str, Any]], Any] | None = None,
    required_checks_fetcher: Callable[[str, int, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run one non-blocking production Gate B sweep; paused=True exits with mode='paused' (never dry-run)."""
    if paused:
        return {"mode": "paused", "results": []}
    holds = held_prs if held_prs is not None else _cfg_mod.gate_b_prod_env()["held_prs"]
    eff_debt = debt_store if debt_store is not None else _GATE_B_HOOKS.get("debt_store")
    results: list[dict[str, Any]] = []
    transient: list[Exception] = []
    for pr in filter_scannable_prs(prs):
        kwargs: dict[str, Any] = {}
        if required_checks_fetcher is not None:
            kwargs["required_checks_fetcher"] = required_checks_fetcher
        try:
            results.append(
                evaluate_and_merge_pr_prod(
                    pr=pr,
                    held_prs=holds,
                    store=store,
                    ledger=ledger,
                    head_sha_fetcher=head_sha_fetcher,
                    merger=merger,
                    debt_store=eff_debt,
                    p0_router=p0_router,
                    nonblocking_gates=True,
                    **kwargs,
                )
            )
        except Exception as exc:
            if is_transient_gate_b_error(exc):
                _LOGGER.warning("Gate B transient error for %s#%s: %s", pr.get("repo"), pr.get("pr_number"), _mask(str(exc)))
                transient.append(exc)
                continue
            if required_checks_fetcher is None:
                # Preserve the standalone evaluator contract used by existing callers unless
                # the caller opted into the isolated production sweep.
                raise
            try:
                repo = str(pr.get("repo") or "")
                num = int(pr.get("pr_number") or 0)
                saved = store.get(repo, num, str(pr.get("head_sha") or ""))
                if saved is not None and saved.get("status") == "merged":
                    # The merge already happened; never turn it into an unmerged decision.
                    rec = {
                        "status": "error", "mode": "production", "repo": repo,
                        "pr_number": num, "head_sha": str(pr.get("head_sha") or ""),
                        "reasons": ["post_merge_error"], "detail": _mask(str(exc))[:1000],
                    }
                    ledger.append(rec)
                else:
                    rec = _record_pr_skip(
                        pr=pr, store=store, ledger=ledger, debt_store=eff_debt,
                        code="github_pr_error", detail=str(exc),
                        check_fp=listed_check_fingerprint(pr), fallback_fp=True,
                    )
                results.append(rec)
            except Exception as record_exc:
                if is_transient_gate_b_error(record_exc):
                    transient.append(record_exc)
                else:
                    _LOGGER.exception("Gate B could not record failure for %s#%s", pr.get("repo"), pr.get("pr_number"))
                    results.append({
                        "status": "error", "mode": "production",
                        "repo": str(pr.get("repo") or ""),
                        "pr_number": pr.get("pr_number"),
                        "reasons": ["github_pr_error"],
                        "detail": _mask(str(exc))[:1000],
                    })
    if transient:
        raise transient[0]
    return {"mode": "production", "results": results}


def _collect_live_open_prs(
    orch_cfg: Mapping[str, Any],
    *,
    gh_app_bin: str,
    env_cfg: Mapping[str, Any],
    on_error: Callable[[dict[str, Any], Exception], None] | None = None,
) -> list[dict[str, Any]]:
    lister = _GATE_B_HOOKS.get("pr_lister")
    repo_meta: dict[str, tuple[str, str]] = {ORCHESTRATOR_REPO: ("PLT", "python")}
    for entry in orch_cfg.get("repos") or []:
        if isinstance(entry, Mapping) and entry.get("enabled", True):
            r = str(entry.get("repo") or "").strip()
            if r:
                chief = str(entry.get("chief") or entry.get("slug") or "PLT").strip().upper()
                lang = str(entry.get("language") or ("java" if chief in ("CON", "OPF", "MSF", "LEND", "CBDC") else "python")).strip().lower()
                repo_meta[r] = (chief, lang)
    from .debt_scope import infer_card, projects_of
    link_projects = projects_of(orch_cfg)
    collected: list[dict[str, Any]] = []
    for repo in configured_scan_repos(orch_cfg):
        chief, lang = repo_meta.get(repo, ("PLT", "python"))
        try:
            raw_prs = lister(repo) if lister is not None else gh_list_open_prs(repo, gh_app_bin=gh_app_bin)
        except Exception as exc:
            if on_error is None:
                raise
            on_error({"repo": repo, "pr_number": 0, "head_sha": "", "owning_chief": chief}, exc)
            continue
        for candidate in raw_prs:
            try:
                for raw_pr in filter_scannable_prs([candidate]):
                    if "ci_status" in raw_pr and "audit" in raw_pr:
                        item = dict(raw_pr)
                    else:
                        item = collect_pr_gate_inputs(
                            repo,
                            raw_pr,
                            owning_chief=chief,
                            repo_language=lang,
                            trusted_auditors=env_cfg["trusted_auditors"],
                        )
                    linked_card = infer_card(raw_pr, link_projects)
                    if linked_card:
                        item["linked_card"] = linked_card
                    collected.append(item)
            except Exception as exc:
                if on_error is None:
                    raise
                raw = candidate if isinstance(candidate, Mapping) else {}
                try:
                    number = int(raw.get("number") or raw.get("pr_number") or 0)
                except (TypeError, ValueError):
                    number = 0
                on_error(
                    {
                        "repo": repo,
                        "pr_number": number,
                        "head_sha": str(raw.get("headRefOid") or raw.get("head_sha") or ""),
                        "owning_chief": chief,
                        "ci_status": raw.get("ci_status"),
                    },
                    exc,
                )
    return collected


@activity.defn(name="gate_b_production_sweep_activity")
def gate_b_production_sweep_activity(payload: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.gate_b_prod_env()
    paused = bool(payload.get("paused", env_cfg["paused"]))
    if paused:
        return {"mode": "paused", "results": []}
    orch_cfg = _cfg_mod.load()
    store = GateBDecisionStore(env_cfg["decision_store_path"])
    ledger = GateBProductionLedger(env_cfg["ledger_path"])
    debt_store = _GATE_B_HOOKS.get("debt_store")
    if debt_store is None:
        debt_store = _de.open_debt_store(orch_cfg)
    p0_router = _GATE_B_HOOKS.get("p0_router")
    gh_bin = env_cfg["gh_app_bin"]
    fetcher = _GATE_B_HOOKS.get("head_sha_fetcher") or (lambda r, n: gh_fetch_head_sha(r, n, gh_app_bin=gh_bin))
    merger = _GATE_B_HOOKS.get("merger") or (lambda r, n, s: gh_squash_merge(r, n, s, gh_app_bin=gh_bin))
    checks_fetcher = _GATE_B_HOOKS.get("required_checks_fetcher") or (
        lambda r, n, sha: gh_required_check_snapshot(r, n, sha, gh_app_bin=gh_bin, runner=_default_gh_runner)
    )
    collection_transient: list[Exception] = []
    collection_results: list[dict[str, Any]] = []

    def collect_error(item: dict[str, Any], exc: Exception) -> None:
        if is_transient_gate_b_error(exc):
            collection_transient.append(exc)
            return
        repo = str(item.get("repo") or "")
        num = int(item.get("pr_number") or 0)
        sha = str(item.get("head_sha") or "")
        if num:
            existing = store.get(repo, num, sha)
            if existing is not None and existing.get("status") in ("merged", "held"):
                collection_results.append({**existing, "status": "idempotent_replay"})
                return
            if (
                existing is not None
                and existing.get("merge_backoff")
                and existing.get("fallback_fingerprint")
                and existing.get("check_fingerprint") == listed_check_fingerprint(item)
                and existing.get("detail") == _mask(str(exc))[:1000]
            ):
                collection_results.append({**existing, "status": "idempotent_replay"})
                return
            collection_results.append(
                _record_pr_skip(
                    pr=item, store=store, ledger=ledger, debt_store=debt_store,
                    code="github_pr_error", detail=str(exc),
                    check_fp=listed_check_fingerprint(item), fallback_fp=True,
                )
            )
        else:
            detail = _mask(str(exc))[:1000]
            debt = debt_store.record_debt(
                family=str(item.get("owning_chief") or "PLT"),
                repo=repo, card_key="", gate="gate_b",
                finding=_mask(f"gate_b:repo_scan_error:{detail}")[:240],
                severity="major", src_ref=repo,
            )
            rec = {
                "status": "debt_recorded", "mode": "production", "repo": repo,
                "pr_number": 0, "head_sha": "", "reasons": ["repo_scan_error"],
                "detail": detail, "allow_main_merge": False, "family_blocked": False,
                "debt_recorded": [debt],
            }
            ledger.append(rec)
            collection_results.append(rec)

    if "prs" in payload:
        prs = list(payload.get("prs") or [])
    else:
        prs = _collect_live_open_prs(orch_cfg, gh_app_bin=gh_bin, env_cfg=env_cfg, on_error=collect_error)
    out = run_gate_b_production_sweep(
        prs=prs,
        paused=False,
        store=store,
        ledger=ledger,
        head_sha_fetcher=fetcher,
        merger=merger,
        held_prs=env_cfg["held_prs"],
        debt_store=debt_store,
        p0_router=p0_router,
        required_checks_fetcher=checks_fetcher,
    )
    from . import test_isolation
    sync_hook = _GATE_B_HOOKS.get("kaneo_merge_sync")
    if "prs" not in payload and (sync_hook is not None or not test_isolation.under_test()):
        try:
            from . import debt_scope as _ds
            from . import kaneo_merge_sync as _ks
            linked = {
                f"{str(item.get('repo') or '').lower()}#{int(item.get('pr_number') or 0)}": str(item["linked_card"])
                for item in prs
                if isinstance(item, Mapping) and item.get("linked_card") and item.get("repo")
            }
            if linked and sync_hook is None:
                _ds.save_links(linked)
            budget = 60.0
            try:
                info = activity.info()
                if info.start_to_close_timeout is not None:
                    elapsed = (_dt.datetime.now(_dt.timezone.utc) - info.started_time).total_seconds()
                    budget = min(budget, info.start_to_close_timeout.total_seconds() - elapsed - 45.0)
            except RuntimeError:
                pass  # direct invocation outside a Temporal activity
            if budget > 0:
                fn = sync_hook or _ks.run_live_sync
                out["kaneo_sync"] = fn(orch_cfg, ledger=ledger, gh_bin=gh_bin, time_budget_s=budget)
        except Exception as exc:  # noqa: BLE001 - card sync must not undo or fail a merge sweep
            _LOGGER.warning("Kaneo merge sync failed: %s", _mask(str(exc)))
            out["kaneo_sync"] = {"moved": [], "errors": [_mask(f"{type(exc).__name__}: {exc}")[:300]]}

    if collection_transient:
        raise collection_transient[0]
    if collection_results:
        out["results"] = collection_results + list(out["results"])
    return out


@workflow.defn(name="GateBProductionMergeWorkflow")
class GateBProductionMergeWorkflow:
    """Native Temporal production Gate B merge workflow on /plt/gate-b-merge/orchestrator/v01/{activity}."""

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        timeout_s = max(180, int(cfg.get("activity_timeout_s") or 300))
        return await workflow.execute_activity(
            "gate_b_production_sweep_activity",
            cfg,
            start_to_close_timeout=timedelta(seconds=timeout_s),
        )
