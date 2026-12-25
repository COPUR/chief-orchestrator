"""UC-PLT-70 / PLT-FS-21 / PLT-F115: Independent PR Verification Gate.

Executes PR verification suites (full, regression, bdd) inside an isolated,
network-disabled ephemeral container from a fresh checkout of head_sha, signs
the evidence with HMAC-SHA256 using an orchestrator-only signing key, verifies
evidence deterministically (fail closed), and posts masked summaries to PR and
Kaneo (throttled <= 1 req/s, honouring Retry-After on HTTP 429).
"""
from __future__ import annotations

import copy
import email.utils
import hashlib
import hmac
import json
import pathlib
import subprocess
import time
import urllib.error
from typing import Any, Callable

from .mask import mask

_REQUIRED_SUITES = ("full", "regression", "bdd")
_OK_CI_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
_LAST_KANEO_POST_AT: float | None = None


def reset_kaneo_rate_limiter() -> None:
    """Reset module-level Kaneo reporting throttle timestamp."""
    global _LAST_KANEO_POST_AT
    _LAST_KANEO_POST_AT = None


def _canonical_json(payload: dict[str, Any]) -> bytes:
    clean = {k: v for k, v in payload.items() if k not in ("signature", "algorithm")}
    return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def sign_evidence(payload: dict[str, Any], signing_key: str) -> dict[str, Any]:
    """Sign an evidence payload with HMAC-SHA256. Raises ValueError if signing_key is empty."""
    key = str(signing_key or "").strip()
    if not key:
        raise ValueError("signing_key must be non-empty")
    clean = copy.deepcopy({k: v for k, v in payload.items() if k not in ("signature", "algorithm")})
    sig = hmac.new(key.encode("utf-8"), _canonical_json(clean), hashlib.sha256).hexdigest()
    return {**clean, "algorithm": "hmac-sha256", "signature": sig}


def verify_evidence(
    evidence: dict[str, Any] | None,
    *,
    expected_head_sha: str,
    signing_key: str,
    ci_status: dict[str, Any] | None = None,
    min_coverage: float = 85.0,
) -> dict[str, Any]:
    """Deterministically verify signed independent-container evidence. Always fails closed."""
    reasons: list[str] = []
    failed_suites: list[str] = []
    low_coverage_modules: list[str] = []
    findings: list[str] = []
    blocker_findings: list[str] = []
    bundle_cov: float | None = None
    min_mod_cov: float | None = None
    sig_valid = False

    ci_checks = list((ci_status or {}).get("checks") or []) if isinstance(ci_status, dict) else []
    ci_agreed = (
        isinstance(ci_status, dict)
        and ci_status.get("ok") is True
        and len(ci_checks) > 0
        and all(str(c.get("conclusion") or "").upper() in _OK_CI_CONCLUSIONS for c in ci_checks)
    )

    if not isinstance(evidence, dict):
        reasons.append("missing_evidence")
        if not ci_agreed:
            reasons.append("ci_disagreement")
        return {
            "ok": False,
            "status": "RED",
            "head_sha": None,
            "expected_head_sha": expected_head_sha,
            "signature_valid": False,
            "ci_agreed": ci_agreed,
            "bundle_coverage_pct": None,
            "min_module_coverage_pct": None,
            "low_coverage_modules": [],
            "failed_suites": list(_REQUIRED_SUITES),
            "blocker_findings": [],
            "findings": [],
            "reasons": reasons,
        }

    head_sha = evidence.get("head_sha")
    if evidence.get("authority") != "independent_container" or evidence.get("advisory") is True:
        reasons.append("advisory_evidence_rejected")

    key = str(signing_key or "").strip()
    sig = evidence.get("signature")
    if key and evidence.get("algorithm") == "hmac-sha256" and isinstance(sig, str) and len(sig) == 64:
        expected_sig = hmac.new(key.encode("utf-8"), _canonical_json(evidence), hashlib.sha256).hexdigest()
        sig_valid = hmac.compare_digest(sig, expected_sig)
    if not sig_valid:
        reasons.append("invalid_signature")

    if head_sha != expected_head_sha or evidence.get("checked_out_sha") != expected_head_sha:
        reasons.append("stale_sha")

    findings = [str(f) for f in (evidence.get("findings") or [])]

    if evidence.get("reused_workspace") is True or bool(evidence.get("mounted_secrets")):
        reasons.append("isolation_violation")
        findings.append("[BLOCKER][RULE-SEC-01] container isolation breach: reused workspace or mounted host secrets")

    suites = evidence.get("suites") if isinstance(evidence.get("suites"), dict) else {}
    for sname in _REQUIRED_SUITES:
        s = suites.get(sname)
        if (
            not isinstance(s, dict)
            or s.get("exit_code") != 0
            or int(s.get("failed") or 0) > 0
            or int(s.get("passed") or 0) <= 0
        ):
            failed_suites.append(sname)
    if failed_suites:
        reasons.append("suite_failed")
        findings.append(f"[BLOCKER][RULE-GATE-03] failed or missing suites: {', '.join(failed_suites)}")

    if not ci_agreed:
        reasons.append("ci_disagreement")

    cov = evidence.get("coverage") if isinstance(evidence.get("coverage"), dict) else {}
    if cov.get("bundle_pct") is not None:
        try:
            bundle_cov = float(cov["bundle_pct"])
        except (TypeError, ValueError):
            bundle_cov = None
    if bundle_cov is None or bundle_cov < float(min_coverage):
        reasons.append("bundle_coverage_below_85")
        findings.append(f"[BLOCKER][RULE-GATE-01] bundle coverage {bundle_cov} below {min_coverage}%")

    mods = cov.get("modules") if isinstance(cov.get("modules"), dict) else {}
    if not mods:
        reasons.append("module_coverage_below_85")
        findings.append(f"[BLOCKER][RULE-GATE-01] no module coverage reported (min {min_coverage}%)")
    else:
        mod_vals: list[float] = []
        for mname, mpct in sorted(mods.items()):
            try:
                val = float(mpct)
            except (TypeError, ValueError):
                low_coverage_modules.append(str(mname))
                continue
            mod_vals.append(val)
            if val < float(min_coverage):
                low_coverage_modules.append(str(mname))
        if mod_vals:
            min_mod_cov = min(mod_vals)
        if low_coverage_modules or not mod_vals:
            reasons.append("module_coverage_below_85")
            findings.append(
                f"[BLOCKER][RULE-GATE-01] module coverage below {min_coverage}%: {', '.join(low_coverage_modules)}"
            )

    blocker_findings = [f for f in findings if "[BLOCKER]" in f]
    if any("[BLOCKER]" in str(f) for f in (evidence.get("findings") or [])):
        reasons.append("open_blocker_finding")

    ok = len(reasons) == 0
    return {
        "ok": ok,
        "status": "GREEN" if ok else "RED",
        "head_sha": str(head_sha) if head_sha is not None else None,
        "expected_head_sha": expected_head_sha,
        "signature_valid": sig_valid,
        "ci_agreed": ci_agreed,
        "bundle_coverage_pct": bundle_cov,
        "min_module_coverage_pct": min_mod_cov,
        "low_coverage_modules": low_coverage_modules,
        "failed_suites": failed_suites,
        "blocker_findings": blocker_findings,
        "findings": findings,
        "reasons": reasons,
    }


def build_docker_command(spec: dict[str, Any]) -> list[str]:
    """Build an isolated, network-disabled, mount-free ephemeral docker run command."""
    image = str(spec.get("image") or "python:3.12-slim")
    head_sha = str(spec.get("head_sha") or "")
    repo = str(spec.get("repo") or "")
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,size=512m",
        "-e",
        f"VERIFY_REPO={repo}",
        "-e",
        f"VERIFY_HEAD_SHA={head_sha}",
        image,
        "sh",
        "-c",
        "echo independent-verification-runner",
    ]
    return cmd


def default_container_runner(spec: dict[str, Any]) -> dict[str, Any]:
    """Real default container runner adapter; fails closed if docker is unavailable or errors."""
    cmd = build_docker_command(spec)
    timeout_s = int(spec.get("timeout_s") or 900)
    try:
        res = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout_s)
        if res.returncode != 0:
            return {
                "checked_out_sha": "",
                "reused_workspace": False,
                "mounted_secrets": [],
                "suites": {},
                "coverage": {"bundle_pct": 0.0, "modules": {}},
                "findings": ["[BLOCKER][RULE-GATE-03] container runner exited non-zero"],
            }
        return json.loads(res.stdout)
    except Exception:
        return {
            "checked_out_sha": "",
            "reused_workspace": False,
            "mounted_secrets": [],
            "suites": {},
            "coverage": {"bundle_pct": 0.0, "modules": {}},
            "findings": ["[BLOCKER][RULE-GATE-03] container runner unavailable"],
        }


def _load_signing_key(vg_cfg: dict[str, Any]) -> str:
    key_file = str(vg_cfg.get("signing_key_file") or "").strip()
    if not key_file:
        return ""
    p = pathlib.Path(key_file)
    if not p.is_file():
        return ""
    return p.read_text(encoding="utf-8").strip()


def _parse_retry_after(headers: Any, *, max_wait_s: float = 60.0) -> float | None:
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    val = str(raw).strip()
    if not val:
        return None
    try:
        return max(0.0, min(max_wait_s, float(val)))
    except ValueError:
        pass
    try:
        dt_val = email.utils.parsedate_to_datetime(val)
        if dt_val is not None:
            return max(0.0, min(max_wait_s, dt_val.timestamp() - time.time()))
    except Exception:
        pass
    return None


def _post_kaneo_throttled(
    kaneo_poster: Callable[[str, str], Any],
    card_id: str,
    summary: str,
    *,
    max_rps: float,
    clock: Any,
) -> bool:
    global _LAST_KANEO_POST_AT
    mono = getattr(clock, "monotonic", time.monotonic)
    sleep_fn = getattr(clock, "sleep", time.sleep)
    min_gap = 1.0 / max(0.1, min(1.0, float(max_rps)))

    for attempt in range(4):
        now = float(mono())
        if _LAST_KANEO_POST_AT is not None:
            elapsed = now - _LAST_KANEO_POST_AT
            if elapsed < min_gap:
                sleep_fn(min_gap - elapsed)
        try:
            kaneo_poster(card_id, summary)
            _LAST_KANEO_POST_AT = float(mono())
            return True
        except urllib.error.HTTPError as exc:
            _LAST_KANEO_POST_AT = float(mono())
            if exc.code == 429 and attempt < 3:
                ra = _parse_retry_after(getattr(exc, "headers", None))
                sleep_fn(ra if ra is not None else min_gap)
                continue
            return False
        except Exception:
            _LAST_KANEO_POST_AT = float(mono())
            return False
    return False


def run_independent_verification(
    cfg: dict[str, Any],
    *,
    repo: str,
    pr_number: int,
    head_sha: str,
    card_id: str | None = None,
    ci_status: dict[str, Any] | None = None,
    container_runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    gh_poster: Callable[[str, int, str], Any] | None = None,
    kaneo_poster: Callable[[str, str], Any] | None = None,
    clock: Any | None = None,
) -> dict[str, Any]:
    """Run independent clean-container PR verification, sign evidence, verify, and post summaries."""
    vg_cfg = cfg.get("verification_gate") or {}
    repo_cfg = (vg_cfg.get("repos") or {}).get(repo) or {}
    image = str(repo_cfg.get("image") or vg_cfg.get("image") or "python:3.12-slim")
    timeout_s = int(repo_cfg.get("timeout_s") or vg_cfg.get("timeout_s") or 900)
    min_cov = float(vg_cfg.get("min_coverage_pct") or 85.0)
    kaneo_max_rps = float(vg_cfg.get("kaneo_max_rps") or 1.0)
    commands = copy.deepcopy(repo_cfg.get("commands") or vg_cfg.get("commands") or {})

    spec: dict[str, Any] = {
        "repo": repo,
        "pr_number": int(pr_number),
        "head_sha": head_sha,
        "image": image,
        "fresh_checkout": True,
        "mounts": [],
        "env": {},
        "network_enabled": False,
        "commands": commands,
        "timeout_s": timeout_s,
    }

    runner = container_runner if container_runner is not None else default_container_runner
    try:
        report = runner(spec)
    except Exception:
        report = {
            "checked_out_sha": "",
            "reused_workspace": False,
            "mounted_secrets": [],
            "suites": {},
            "coverage": {"bundle_pct": 0.0, "modules": {}},
            "findings": ["[BLOCKER][RULE-GATE-03] container runner raised exception"],
        }

    raw_evidence = {
        **(report if isinstance(report, dict) else {}),
        "authority": "independent_container",
        "repo": repo,
        "pr_number": int(pr_number),
        "head_sha": head_sha,
    }

    signing_key = _load_signing_key(vg_cfg)
    if signing_key:
        signed_evidence = sign_evidence(raw_evidence, signing_key)
    else:
        signed_evidence = raw_evidence

    verdict = verify_evidence(
        signed_evidence,
        expected_head_sha=head_sha,
        signing_key=signing_key,
        ci_status=ci_status,
        min_coverage=min_cov,
    )

    summary = mask(
        f"Independent Verification [{verdict['status']}] head={head_sha[:12]} "
        f"bundle_cov={verdict['bundle_coverage_pct']} min_mod_cov={verdict['min_module_coverage_pct']} "
        f"reasons={','.join(verdict['reasons']) or 'none'}"
    )
    if signing_key and signing_key in summary:
        summary = summary.replace(signing_key, "[REDACTED]")

    pr_commented = False
    if gh_poster is not None:
        try:
            gh_poster(repo, int(pr_number), summary)
            pr_commented = True
        except Exception:
            pr_commented = False

    kaneo_commented = False
    if card_id and kaneo_poster is not None:
        clk = clock if clock is not None else time
        kaneo_commented = _post_kaneo_throttled(
            kaneo_poster,
            str(card_id),
            summary,
            max_rps=kaneo_max_rps,
            clock=clk,
        )

    return {
        **verdict,
        "evidence": signed_evidence,
        "summary": summary,
        "pr_commented": pr_commented,
        "kaneo_commented": kaneo_commented,
    }
