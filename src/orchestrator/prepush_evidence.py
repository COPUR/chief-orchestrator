"""UC-PLT-73 / PLT-FS-24 / PLT-F118: Advisory pre-push evidence hook for chief worktrees.

Advisory only: Card A's independent verification gate is authoritative and must
never accept this pre-push evidence file as merge-gate proof.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib
import re
import subprocess
from typing import Any, Callable

from .mask import mask

HOOK_MARKER = "# chief-orchestrator:prepush-evidence-hook:v1"
EVIDENCE_SCHEMA = "chief-prepush-evidence/v1"

_HOOK_SCRIPT = (
    "#!/usr/bin/env bash\n"
    f"{HOOK_MARKER}\n"
    "set -euo pipefail\n"
    'exec python3 -m orchestrator.prepush_evidence "$@"\n'
)

_SECRET_RE = re.compile(
    r"(?i)(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|Bearer\s+[A-Za-z0-9._~+/=-]{8,}|"
    r"(?:password|passwd|secret|token|api_key)\s*=\s*[^\s,;\"']+)"
)


def _mask_token(val: str) -> str:
    return mask(_SECRET_RE.sub("[REDACTED]", str(val)))


def _git(cwd: pathlib.Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True, capture_output=True)
    return res.stdout.strip()


def _canonical_sha256(payload: dict[str, Any]) -> str:
    clean = {k: v for k, v in payload.items() if k != "content_sha256"}
    raw = json.dumps(clean, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def install_prepush_hook(
    worktree: pathlib.Path | str,
    cfg: dict[str, Any] | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Idempotently install the advisory pre-push hook into a git worktree."""
    wt = pathlib.Path(str(worktree))
    hooks_rel = _git(wt, "rev-parse", "--git-path", "hooks")
    hooks_dir = pathlib.Path(hooks_rel)
    if not hooks_dir.is_absolute():
        hooks_dir = (wt / hooks_dir).resolve()
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-push"

    if hook_path.exists():
        existing = hook_path.read_text(encoding="utf-8", errors="replace")
        if HOOK_MARKER in existing:
            if existing == _HOOK_SCRIPT:
                hook_path.chmod(0o755)
                return {
                    "ok": True,
                    "status": "green",
                    "changed": False,
                    "hook_path": str(hook_path),
                    "reason": "ok",
                    "findings": [],
                }
        elif not force:
            return {
                "ok": False,
                "status": "red",
                "changed": False,
                "hook_path": str(hook_path),
                "reason": "unmanaged_hook_exists",
                "findings": ["[BLOCKER][RULE-GOV-03] pre-push:1 existing unmanaged hook refused without force=True"],
            }

    hook_path.write_text(_HOOK_SCRIPT, encoding="utf-8")
    hook_path.chmod(0o755)
    return {
        "ok": True,
        "status": "green",
        "changed": True,
        "hook_path": str(hook_path),
        "reason": "ok",
        "findings": [],
    }


def _default_command_runner(argv: list[str], cwd: pathlib.Path, timeout: float) -> dict[str, Any]:
    res = subprocess.run(argv, cwd=str(cwd), text=True, capture_output=True, timeout=timeout)
    return {
        "exit_code": res.returncode,
        "stdout": res.stdout,
        "stderr": res.stderr,
        "duration_s": 0.0,
        "results": {"passed": 1 if res.returncode == 0 else 0, "failed": 0 if res.returncode == 0 else 1, "skipped": 0},
        "coverage": {"bundle_pct": 0.0, "modules": {}},
    }


def _fail_run(head_sha: str, reason: str, findings: list[str]) -> dict[str, Any]:
    return {
        "ok": False,
        "status": "red",
        "allow_push": False,
        "head_sha": head_sha,
        "evidence_path": None,
        "evidence": None,
        "pr_reference": "",
        "reason": reason,
        "findings": findings,
    }


def run_prepush_check(
    worktree: pathlib.Path | str,
    cfg: dict[str, Any],
    *,
    repo_slug: str = "COPUR/chief-orchestrator",
    remote_refs: Any = None,
    evidence_path: pathlib.Path | str | None = None,
    exception: Any = None,
    command_runner: Callable[[list[str], pathlib.Path, float], dict[str, Any]] | None = None,
    clock: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Run local pre-push tests + coverage and write advisory-only JSON evidence."""
    wt = pathlib.Path(str(worktree))
    head_sha = _git(wt, "rev-parse", "HEAD")
    branch = _git(wt, "rev-parse", "--abbrev-ref", "HEAD")

    pe_cfg = (cfg or {}).get("prepush_evidence") or {}
    protected = {str(b).strip() for b in (pe_cfg.get("protected_branches") or ["main", "master"])}
    min_cov = float(pe_cfg.get("min_coverage_pct") or 85.0)
    timeout_s = max(1.0, float(pe_cfg.get("timeout_s") or 600.0))
    commands = list(pe_cfg.get("commands") or [["pytest", "-q"]])

    # 1. Self-approved / forbidden exception
    if exception:
        return _fail_run(
            head_sha,
            "self_approved_or_forbidden_exception",
            ["[BLOCKER][RULE-GOV-04] prepush:1 self-approved or forbidden exception rejected"],
        )

    # 2. Protected branch check
    target_branches = {branch}
    for ref_row in remote_refs or []:
        if len(ref_row) >= 3:
            rref = str(ref_row[2] or "")
            if rref.startswith("refs/heads/"):
                target_branches.add(rref[len("refs/heads/"):])
            elif rref:
                target_branches.add(rref)
    if target_branches & protected:
        return _fail_run(
            head_sha,
            "protected_branch_push_denied",
            ["[BLOCKER][RULE-GOV-03] prepush:1 direct push to protected branch denied"],
        )

    # 3. Dirty worktree check (uncommitted tracked modifications)
    status_out = _git(wt, "status", "--porcelain", "--untracked-files=no")
    if status_out.strip():
        return _fail_run(
            head_sha,
            "dirty_worktree",
            ["[BLOCKER][RULE-GOV-03] prepush:1 uncommitted tracked modifications present"],
        )

    # 4. Run commands
    runner = command_runner if command_runner is not None else _default_command_runner
    masked_cmds: list[dict[str, Any]] = []
    total_passed = 0
    total_failed = 0
    total_skipped = 0
    bundle_pcts: list[float] = []
    all_modules: dict[str, float] = {}

    for argv in commands:
        cmd_list = [str(a) for a in argv]
        out = runner(cmd_list, wt, timeout_s)
        ec = int(out.get("exit_code", 1))
        res = out.get("results") or {}
        p_cnt = int(res.get("passed") or 0)
        f_cnt = int(res.get("failed") or 0)
        s_cnt = int(res.get("skipped") or 0)
        total_passed += p_cnt
        total_failed += f_cnt
        total_skipped += s_cnt

        masked_cmds.append({
            "argv": [_mask_token(a) for a in cmd_list],
            "exit_code": ec,
            "duration_s": float(out.get("duration_s") or 0.0),
        })

        if ec != 0 or f_cnt > 0 or p_cnt <= 0:
            return _fail_run(
                head_sha,
                "test_failure",
                ["[BLOCKER][RULE-GATE-03] prepush:1 test suite failed or ran zero tests"],
            )
        if s_cnt > 0:
            return _fail_run(
                head_sha,
                "test_failure",
                ["[BLOCKER][RULE-GATE-02] prepush:1 skipped tests are forbidden"],
            )

        cov = out.get("coverage") or {}
        if cov.get("bundle_pct") is not None:
            bundle_pcts.append(float(cov["bundle_pct"]))
        for mname, mpct in (cov.get("modules") or {}).items():
            all_modules[str(mname)] = float(mpct)

    # 5. Coverage check
    bundle_pct = min(bundle_pcts) if bundle_pcts else 0.0
    if not all_modules or bundle_pct < min_cov:
        return _fail_run(
            head_sha,
            "coverage_below_threshold",
            [f"[BLOCKER][RULE-GATE-01] prepush:1 bundle coverage {bundle_pct}% below {min_cov}% or empty modules"],
        )
    min_mod_pct = min(all_modules.values())
    if min_mod_pct < min_cov:
        low_mods = [m for m, v in sorted(all_modules.items()) if v < min_cov]
        return _fail_run(
            head_sha,
            "coverage_below_threshold",
            [f"[BLOCKER][RULE-GATE-01] prepush:1 module coverage below {min_cov}%: {', '.join(low_mods)}"],
        )

    generated_at = clock() if clock is not None else dt.datetime.now(dt.timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "schema": EVIDENCE_SCHEMA,
        "authority": "advisory",
        "advisory_only": True,
        "accepted_as_merge_proof": False,
        "repo": repo_slug,
        "branch": branch,
        "head_sha": head_sha,
        "generated_at": generated_at,
        "commands": masked_cmds,
        "results": {"passed": total_passed, "failed": total_failed, "skipped": total_skipped},
        "coverage": {
            "bundle_pct": bundle_pct,
            "min_module_pct": min_mod_pct,
            "modules": all_modules,
        },
    }
    content_sha = _canonical_sha256(payload)
    evidence = {**payload, "content_sha256": content_sha}

    if evidence_path is not None:
        ev_path = pathlib.Path(str(evidence_path))
    else:
        ev_dir = pathlib.Path(str(pe_cfg.get("evidence_dir") or (wt / ".git" / "prepush-evidence")))
        ev_path = ev_dir / f"prepush-{head_sha[:12]}.json"
    ev_path.parent.mkdir(parents=True, exist_ok=True)
    ev_path.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    pr_reference = (
        f"ADVISORY ONLY: local pre-push evidence `{ev_path.name}` "
        f"head={head_sha} sha256={content_sha} "
        f"coverage=bundle:{bundle_pct:.1f}%/min_module:{min_mod_pct:.1f}%"
    )

    return {
        "ok": True,
        "status": "green",
        "allow_push": True,
        "head_sha": head_sha,
        "evidence_path": str(ev_path),
        "evidence": evidence,
        "pr_reference": pr_reference,
        "reason": "ok",
        "findings": [],
    }


def validate_prepush_evidence(
    evidence_path: pathlib.Path | str,
    *,
    expected_head_sha: str,
    purpose: str = "advisory_pr_reference",
    min_coverage_pct: float = 85.0,
) -> dict[str, Any]:
    """Validate an advisory pre-push evidence file; NEVER authoritative for merge gates."""
    if purpose != "advisory_pr_reference":
        return {
            "ok": False,
            "status": "red",
            "advisory_only": True,
            "authoritative": False,
            "head_sha": None,
            "reason": "advisory_evidence_not_authoritative",
            "findings": ["[BLOCKER][RULE-GOV-03] prepush:1 advisory pre-push evidence is never authoritative for merge gates"],
        }

    p = pathlib.Path(str(evidence_path))
    if not p.is_file():
        return {
            "ok": False,
            "status": "red",
            "advisory_only": True,
            "authoritative": False,
            "head_sha": None,
            "reason": "missing_evidence",
            "findings": ["[BLOCKER][RULE-GATE-03] prepush:1 evidence file missing"],
        }

    try:
        ev = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {
            "ok": False,
            "status": "red",
            "advisory_only": True,
            "authoritative": False,
            "head_sha": None,
            "reason": "missing_evidence",
            "findings": ["[BLOCKER][RULE-GATE-03] prepush:1 invalid evidence JSON"],
        }

    if not isinstance(ev, dict):
        return {
            "ok": False,
            "status": "red",
            "advisory_only": True,
            "authoritative": False,
            "head_sha": None,
            "reason": "forged_evidence",
            "findings": ["[BLOCKER][RULE-GOV-03] prepush:1 malformed evidence object"],
        }

    head_sha = ev.get("head_sha")
    if (
        ev.get("schema") != EVIDENCE_SCHEMA
        or ev.get("authority") != "advisory"
        or ev.get("advisory_only") is not True
        or ev.get("accepted_as_merge_proof") is not False
        or "signature" in ev
    ):
        return {
            "ok": False,
            "status": "red",
            "advisory_only": True,
            "authoritative": False,
            "head_sha": str(head_sha) if head_sha else None,
            "reason": "forged_evidence",
            "findings": ["[BLOCKER][RULE-GOV-03] prepush:1 forged advisory authority or signature field"],
        }

    expected_hash = _canonical_sha256(ev)
    if str(ev.get("content_sha256") or "") != expected_hash:
        return {
            "ok": False,
            "status": "red",
            "advisory_only": True,
            "authoritative": False,
            "head_sha": str(head_sha) if head_sha else None,
            "reason": "forged_evidence",
            "findings": ["[BLOCKER][RULE-GOV-03] prepush:1 evidence content_sha256 mismatch"],
        }

    if head_sha != expected_head_sha:
        return {
            "ok": False,
            "status": "red",
            "advisory_only": True,
            "authoritative": False,
            "head_sha": str(head_sha) if head_sha else None,
            "reason": "stale_head_sha",
            "findings": ["[BLOCKER][RULE-GATE-03] prepush:1 evidence head_sha does not match expected head"],
        }

    res = ev.get("results") or {}
    cov = ev.get("coverage") or {}
    mods = cov.get("modules") or {}
    if (
        int(res.get("failed") or 0) > 0
        or int(res.get("skipped") or 0) > 0
        or int(res.get("passed") or 0) <= 0
        or float(cov.get("bundle_pct") or 0.0) < float(min_coverage_pct)
        or not mods
        or min(float(v) for v in mods.values()) < float(min_coverage_pct)
    ):
        return {
            "ok": False,
            "status": "red",
            "advisory_only": True,
            "authoritative": False,
            "head_sha": str(head_sha),
            "reason": "evidence_gate_red",
            "findings": ["[BLOCKER][RULE-GATE-01] prepush:1 evidence metrics below gate threshold"],
        }

    return {
        "ok": True,
        "status": "green",
        "advisory_only": True,
        "authoritative": False,
        "head_sha": str(head_sha),
        "reason": "ok",
        "findings": [],
    }
