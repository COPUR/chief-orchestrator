"""Production Gate B autonomous merge, post-merge deploy/revert, and Temporal schedule (PLT-275).

Schedule: gate-b-merge (namespace agentops, 10-15m, overlap SKIP).
WorkflowIdPattern: /plt/gate-b-merge/orchestrator/v01/{activity}
Production is the only active mode (config paused=True -> paused, never dry-run).
"""

from __future__ import annotations

import asyncio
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
    from .mask import mask as _mask

ORCHESTRATOR_REPO = "COPUR/chief-orchestrator"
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
        "--json", "number,headRefOid,baseRefOid,baseRefName,headRefName,isDraft,author,mergeable,title,body,files,statusCheckRollup,comments",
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
    verifier_hmac_key: bytes | None = None,
    automation_auditors: set[str] | None = None,
) -> dict[str, Any]:
    """Parse latest valid GATE-B-AUDIT comment matching exact head_sha.

    Accepts:
    1. Automation-identity comments ONLY when cryptographically signed with valid HMAC-SHA256
       over canonical payload fields and exact head_sha (prevents chief self-forgery).
    2. Trusted human auditor comments from non-author, non-chief identities.
    """
    from . import independent_verifier as _iv

    trusted_low = {a.strip().lower() for a in trusted_auditors if a.strip()}
    auto_low = {a.strip().lower() for a in (automation_auditors or set()) if a.strip()}
    author_low = str(author or "").strip().lower()
    chief_low = str(owning_chief or "").strip().lower()
    for c in reversed(comments or []):
        body = str(c.get("body") or "")
        if "[GATE-B-AUDIT]" not in body and "gate-b-audit" not in body.lower():
            continue
        raw_auth = c.get("author")
        auditor = str(raw_auth.get("login") if isinstance(raw_auth, Mapping) else raw_auth or "").strip().lower()
        if not auditor:
            continue
        is_automation = auditor in auto_low
        is_trusted_human = (not trusted_low or auditor in trusted_low) and auditor != author_low and not (
            chief_low and auditor in (chief_low, f"chief-{chief_low}")
        )
        if not is_automation and not is_trusted_human:
            continue
        m = re.search(r"(\{.*\})", body, flags=re.DOTALL)
        if not m:
            continue
        try:
            payload = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, Mapping):
            continue
        if str(payload.get("sha") or "").strip() != head_sha:
            continue
        sig_valid = _iv.verify_verdict_signature(payload, key=verifier_hmac_key)
        if is_automation and not sig_valid:
            continue
        b_cov = float(payload.get("bundle_cov") or 0.0)
        m_cov = float(payload.get("min_module_cov") or 0.0)
        return {
            "marker": True,
            "sha": head_sha,
            "verdict": str(payload.get("verdict") or "").strip().upper(),
            "auditor": auditor,
            "signature_valid": sig_valid,
            "coverage_ok": b_cov >= 85.0 and m_cov >= 85.0,
            "bundle_cov": b_cov,
            "min_module_cov": m_cov,
            "integrity_ok": bool(payload.get("integrity_ok")),
            "open_blockers": int(payload.get("open_blockers") or 0),
        }
    return {
        "marker": False,
        "sha": "",
        "verdict": "",
        "auditor": "",
        "signature_valid": False,
        "coverage_ok": False,
        "integrity_ok": False,
    }


def collect_pr_gate_inputs(
    repo: str,
    raw_pr: Mapping[str, Any],
    *,
    owning_chief: str,
    repo_language: str = "python",
    trusted_auditors: set[str] | None = None,
    verifier_hmac_key: bytes | None = None,
    automation_auditors: set[str] | None = None,
) -> dict[str, Any]:
    """Derive exact-SHA Gate B inputs from raw GitHub App PR payload (missing inputs fail closed)."""
    from . import independent_verifier as _iv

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

    gb_env = _cfg_mod.gate_b_prod_env()
    trusted = trusted_auditors if trusted_auditors is not None else gb_env["trusted_auditors"]
    auto_aud = automation_auditors if automation_auditors is not None else gb_env["automation_auditors"]
    eff_key = verifier_hmac_key if verifier_hmac_key is not None else _iv.load_verifier_hmac_key(gb_env)
    audit = parse_gate_b_audit_comment(
        list(raw_pr.get("comments") or []),
        head_sha=head_sha,
        author=author,
        owning_chief=owning_chief,
        trusted_auditors=trusted,
        verifier_hmac_key=eff_key,
        automation_auditors=auto_aud,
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
    sig_valid = bool(audit.get("signature_valid"))
    if not sig_valid:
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
) -> dict[str, Any]:
    """Evaluate a single PR in production mode, merge via GitHub App iff all gates pass, log everywhere."""
    repo = str(pr.get("repo") or "").strip()
    pr_num = int(pr.get("pr_number") or 0)
    head_sha = str(pr.get("head_sha") or "").strip()
    card_key = str(pr.get("card_key") or "").strip()
    owning_chief = str(pr.get("owning_chief") or "PLT").strip().upper()
    pr_ref = f"{repo}#{pr_num}"

    existing = store.get(repo, pr_num, head_sha)
    if existing is not None and existing.get("status") in ("merged", "held", "not_mergeable_skipped"):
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
        if reasons:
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
    except RuntimeError as exc:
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
) -> dict[str, Any]:
    """Run one non-blocking production Gate B sweep; paused=True exits with mode='paused' (never dry-run)."""
    if paused:
        return {"mode": "paused", "results": []}
    holds = held_prs if held_prs is not None else _cfg_mod.gate_b_prod_env()["held_prs"]
    eff_debt = debt_store if debt_store is not None else _GATE_B_HOOKS.get("debt_store")
    results = [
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
        )
        for pr in filter_scannable_prs(prs)
    ]
    return {"mode": "production", "results": results}


def _collect_live_open_prs(
    orch_cfg: Mapping[str, Any],
    *,
    gh_app_bin: str,
    env_cfg: Mapping[str, Any],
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
    collected: list[dict[str, Any]] = []
    for repo in configured_scan_repos(orch_cfg):
        raw_prs = lister(repo) if lister is not None else gh_list_open_prs(repo, gh_app_bin=gh_app_bin)
        chief, lang = repo_meta.get(repo, ("PLT", "python"))
        for raw_pr in filter_scannable_prs(raw_prs):
            if "ci_status" in raw_pr and "audit" in raw_pr:
                collected.append(dict(raw_pr))
            else:
                collected.append(
                    collect_pr_gate_inputs(
                        repo,
                        raw_pr,
                        owning_chief=chief,
                        repo_language=lang,
                        trusted_auditors=env_cfg["trusted_auditors"],
                        automation_auditors=env_cfg.get("automation_auditors"),
                    )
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
    if "prs" in payload:
        prs = list(payload.get("prs") or [])
    else:
        prs = _collect_live_open_prs(orch_cfg, gh_app_bin=gh_bin, env_cfg=env_cfg)
    return run_gate_b_production_sweep(
        prs=prs,
        paused=False,
        store=store,
        ledger=ledger,
        head_sha_fetcher=fetcher,
        merger=merger,
        held_prs=env_cfg["held_prs"],
        debt_store=debt_store,
        p0_router=p0_router,
    )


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
