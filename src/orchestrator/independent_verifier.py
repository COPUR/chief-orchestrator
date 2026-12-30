"""Temporal-native independent verifier for production Gate B auditor verdicts (PLT-735).

Trace: UC-PLT-735 / PLT-FS-735 / PLT-F735.
Architecture:
- Temporal Schedule (`independent-verifier`, overlap SKIP) starts IndependentVerifierSweepWorkflow.
- Sweep lists open, non-draft, mergeable PR heads across all Gate B repos and skips heads that already
  hold a valid HMAC-SHA256 signed verdict for that exact head SHA.
- Spawns one idempotent IndependentVerifierChildWorkflow per (repo, pr_number, head_sha).
- Real default runner checks out the exact head SHA into a fresh ephemeral workspace, runs the repo's
  own test and coverage commands, runs test-integrity diff scanning against base..head, signs the
  canonical verdict payload with HMAC-SHA256 (key readable only by verifier + Gate B, never chiefs),
  records evidence in the append-only ledger (and debt on FAIL/error), and posts ONE conversation comment.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping
import xml.etree.ElementTree as ET

from temporalio import activity, workflow
from temporalio.common import RetryPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ChildWorkflowError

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
    from . import gate_b_prod as _gbp
    from .mask import mask as _mask

SWEEP_WORKFLOW_ID_PATTERN = "/plt/independent-verifier/orchestrator/v01/{activity}"
CHILD_WORKFLOW_ID_PATTERN = "/plt/independent-verifier/orchestrator/v01/verify/{slug}"
VERIFIER_ROLE = "independent-verifier"
SIG_ALG = "hmac-sha256"
_LOGGER = logging.getLogger("orchestrator.independent_verifier")
_VERIFIER_HOOKS: dict[str, Any] = {}

_TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+\.py|[^/]+_test\.py|[^/]+Tests?\.java|[^/]+_test\.go|[^/]+\.(?:test|spec)\.[tj]sx?|[^/]+\.feature)$"
)
_MANIFEST_FILE_RE = re.compile(r"(?:^|/)(?:chief-orch\.manifest|regression-manifest\.yaml)$")
_COV_CFG_FILE_RE = re.compile(
    r"(?:^|/)(?:\.coveragerc|pyproject\.toml|pytest\.ini|setup\.cfg|pom\.xml|vitest\.config\.[tj]s|jest\.config\.[tj]s|\.github/workflows/[^/]+\.ya?ml)$"
)
_PY_TEST_DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(")
_JAVA_TEST_METHOD_RE = re.compile(r"^\s*(?:public\s+|private\s+|protected\s+)?void\s+([A-Za-z0-9_]+)\s*\(")
_GO_TEST_FN_RE = re.compile(r"^\s*func\s+(Test[A-Za-z0-9_]+)\s*\(")
_JS_TEST_RE = re.compile(r"^\s*(?:it|test)\s*\(\s*['\"]([^'\"]+)['\"]")
_GHERKIN_SCENARIO_RE = re.compile(r"^\s*Scenario(?:\s+Outline)?:\s*(.+?)\s*$")
_SKIP_MARKER_PATTERNS = (
    re.compile(r"@pytest\.mark\.(?:skip|skipif|xfail)\b"),
    re.compile(r"\bpytest\.(?:skip|xfail)\s*\("),
    re.compile(r"@unittest\.skip(?:If|Unless)?\b"),
    re.compile(r"@(?:Disabled|Ignore)\b"),
    re.compile(r"\bt\.Skip(?:f|Now)?\s*\("),
    re.compile(r"\b(?:it|test|describe)\.skip\s*\("),
    re.compile(r"^\s*@(?:skip|ignore|wip)\b", re.IGNORECASE),
)
_COV_EXCLUSION_PATTERNS = (
    re.compile(r"#\s*pragma:\s*no\s*cover\b", re.IGNORECASE),
    re.compile(r"/\*\s*(?:istanbul|c8|v8)\s+ignore\b", re.IGNORECASE),
)
_WEAK_ASSERT_PATTERNS = (
    re.compile(r"^\s*assert\s+True\s*(?:#.*)?$"),
    re.compile(r"^\s*expect\s*\(\s*true\s*\)\.toBe\s*\(\s*true\s*\)"),
    re.compile(r"^\s*assertTrue\s*\(\s*true\s*\)"),
)
_COV_THRESHOLD_RE = re.compile(
    r"(?:--cov-fail-under[=\s]+|fail_under\s*=\s*|lines\s*:\s*|minimum\s*>\s*)(0?\.\d+|\d+(?:\.\d+)?)"
)

ACTIVITY_RETRY_POLICY = RetryPolicy(
    maximum_attempts=2,
    initial_interval=timedelta(seconds=3),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    non_retryable_error_types=["ValueError", "PermissionError"],
)


def set_verifier_runtime_hooks(**hooks: Any) -> dict[str, Any]:
    """Install optional runtime hooks (used by worker boot and tests)."""
    for k, v in hooks.items():
        if v is not None:
            _VERIFIER_HOOKS[k] = v
    return dict(_VERIFIER_HOOKS)


def clear_verifier_runtime_hooks() -> None:
    """Clear all verifier runtime hooks."""
    _VERIFIER_HOOKS.clear()


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_heartbeat(detail: str) -> None:
    try:
        activity.heartbeat(detail)
    except RuntimeError:
        pass


def load_verifier_hmac_key(env_cfg: Mapping[str, Any] | None = None) -> bytes | None:
    """Load verifier HMAC-SHA256 key from env or key file (never logged or exposed)."""
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.independent_verifier_env()
    raw_env = str(cfg.get("hmac_key") or cfg.get("verifier_hmac_key") or "").strip()
    if raw_env:
        return raw_env.encode("utf-8")
    key_path_raw = str(cfg.get("hmac_key_file") or cfg.get("verifier_hmac_key_file") or "").strip()
    if not key_path_raw:
        return None
    kp = pathlib.Path(key_path_raw)
    if not kp.is_file():
        return None
    try:
        raw_file = kp.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return raw_file.encode("utf-8") if raw_file else None


def canonical_verdict_bytes(payload: Mapping[str, Any]) -> bytes:
    """Deterministic canonical JSON representation of the signed verdict core."""
    core = {
        "bundle_cov": round(float(payload.get("bundle_cov") or 0.0), 2),
        "integrity_ok": bool(payload.get("integrity_ok")),
        "min_module_cov": round(float(payload.get("min_module_cov") or 0.0), 2),
        "open_blockers": int(payload.get("open_blockers") or 0),
        "sha": str(payload.get("sha") or "").strip(),
        "verdict": str(payload.get("verdict") or "").strip().upper(),
    }
    return json.dumps(core, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_verdict_payload(payload: Mapping[str, Any], *, key: bytes) -> dict[str, Any]:
    """Attach HMAC-SHA256 authenticity signature over canonical verdict fields."""
    if not key:
        raise ValueError("HMAC signing key must not be empty")
    core = json.loads(canonical_verdict_bytes(payload).decode("utf-8"))
    sig = hmac.new(key, canonical_verdict_bytes(core), hashlib.sha256).hexdigest()
    return {
        **core,
        "verifier": VERIFIER_ROLE,
        "sig_alg": SIG_ALG,
        "sig": sig,
    }


def verify_verdict_signature(payload: Mapping[str, Any], *, key: bytes | None) -> bool:
    """Verify HMAC-SHA256 signature in constant time (fail-closed if key or sig missing)."""
    if not key:
        return False
    if str(payload.get("sig_alg") or "").strip().lower() != SIG_ALG:
        return False
    provided = str(payload.get("sig") or "").strip().lower()
    if len(provided) != 64:
        return False
    expected = hmac.new(key, canonical_verdict_bytes(payload), hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided, expected)


def format_verdict_comment(signed_payload: Mapping[str, Any]) -> str:
    """Render the exact PR conversation comment format consumed by production Gate B."""
    return f"[GATE-B-AUDIT] {json.dumps(dict(signed_payload), sort_keys=True, separators=(',', ':'))}"


@dataclass(frozen=True)
class TestIntegrityReport:
    """Result of scanning a PR base..head diff for test-integrity regressions."""

    integrity_ok: bool
    violations: list[dict[str, str]]


def _extract_test_names(lines: list[str], file_path: str) -> set[str]:
    names: set[str] = set()
    for ln in lines:
        for pat in (_PY_TEST_DEF_RE, _GO_TEST_FN_RE, _JS_TEST_RE, _GHERKIN_SCENARIO_RE):
            m = pat.match(ln)
            if m:
                names.add(m.group(1).strip())
                break
        else:
            if file_path.endswith(".java"):
                jm = _JAVA_TEST_METHOD_RE.match(ln)
                if jm:
                    names.add(jm.group(1).strip())
    return names


def _parse_threshold(val: str) -> float:
    num = float(val)
    return num * 100.0 if 0.0 < num <= 1.0 else num


def analyze_test_integrity_diff(
    diff_text: str,
    *,
    name_status_lines: list[str] | None = None,
) -> TestIntegrityReport:
    """Detect deleted tests, skip/xfail markers, lowered coverage, coverage exclusions, weakened asserts, and manifest removals."""
    violations: list[dict[str, str]] = []

    for row in name_status_lines or []:
        parts = row.strip().split("\t")
        if len(parts) >= 2 and parts[0].startswith("D"):
            deleted_path = parts[1].strip()
            if _TEST_FILE_RE.search(deleted_path):
                violations.append({"code": "deleted_test_file", "file": deleted_path, "detail": "test file deleted"})

    per_file_added: dict[str, list[str]] = {}
    per_file_removed: dict[str, list[str]] = {}
    cur_file = ""

    for line in (diff_text or "").splitlines():
        if line.startswith("diff --git "):
            cur_file = ""
            continue
        if line.startswith("+++ b/"):
            cur_file = line[6:].strip()
            per_file_added.setdefault(cur_file, [])
            per_file_removed.setdefault(cur_file, [])
            continue
        if line.startswith("--- ") or line.startswith("+++ "):
            continue
        if not cur_file:
            continue
        if line.startswith("+"):
            per_file_added.setdefault(cur_file, []).append(line[1:])
        elif line.startswith("-"):
            per_file_removed.setdefault(cur_file, []).append(line[1:])

    for fpath in sorted(set(per_file_added) | set(per_file_removed)):
        added = per_file_added.get(fpath, [])
        removed = per_file_removed.get(fpath, [])
        is_test = bool(_TEST_FILE_RE.search(fpath))
        is_manifest = bool(_MANIFEST_FILE_RE.search(fpath))
        is_cov_cfg = bool(_COV_CFG_FILE_RE.search(fpath))

        if is_test:
            removed_names = _extract_test_names(removed, fpath)
            added_names = _extract_test_names(added, fpath)
            for gone in sorted(removed_names - added_names):
                violations.append(
                    {"code": "deleted_test_method", "file": fpath, "detail": f"removed test {gone}"}
                )
            for ln in added:
                for pat in _SKIP_MARKER_PATTERNS:
                    if pat.search(ln):
                        violations.append(
                            {"code": "added_skip_marker", "file": fpath, "detail": "skip/xfail/disabled marker added"}
                        )
                        break
                for wpat in _WEAK_ASSERT_PATTERNS:
                    if wpat.search(ln):
                        violations.append(
                            {"code": "weakened_assertion", "file": fpath, "detail": "tautological assertion added"}
                        )
                        break

        for ln in added:
            for epat in _COV_EXCLUSION_PATTERNS:
                if epat.search(ln):
                    violations.append(
                        {"code": "added_coverage_exclusion", "file": fpath, "detail": "coverage exclusion added"}
                    )
                    break

        if is_cov_cfg:
            removed_vals = [_parse_threshold(m.group(1)) for ln in removed for m in _COV_THRESHOLD_RE.finditer(ln)]
            added_vals = [_parse_threshold(m.group(1)) for ln in added for m in _COV_THRESHOLD_RE.finditer(ln)]
            for val in added_vals:
                if val < 85.0 or (removed_vals and val < max(removed_vals)):
                    violations.append(
                        {
                            "code": "lowered_coverage_threshold",
                            "file": fpath,
                            "detail": f"coverage threshold lowered to {val:.1f}%",
                        }
                    )
                    break

        if is_manifest:
            added_set = {ln.strip() for ln in added if ln.strip()}
            for ln in removed:
                s = ln.strip()
                if s and not s.startswith("#") and s not in added_set:
                    violations.append(
                        {"code": "deleted_manifest_entry", "file": fpath, "detail": f"manifest entry removed: {s[:80]}"}
                    )

    return TestIntegrityReport(integrity_ok=not violations, violations=violations)


def _run_subprocess(cmd: list[str], *, cwd: pathlib.Path | None = None, env: dict[str, str] | None = None, timeout: int = 300) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except OSError as exc:
        return 127, "", _mask(str(exc))
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    return proc.returncode, proc.stdout, _mask(proc.stderr)


def scan_repo_test_integrity(repo_dir: pathlib.Path, *, base_ref: str, head_ref: str) -> TestIntegrityReport:
    """Compute base..head git diff in the fresh checkout and run test-integrity analysis."""
    rc_ns, ns_out, _ = _run_subprocess(["git", "diff", "--name-status", f"{base_ref}..{head_ref}"], cwd=repo_dir, timeout=60)
    rc_d, d_out, _ = _run_subprocess(["git", "diff", "--unified=0", f"{base_ref}..{head_ref}"], cwd=repo_dir, timeout=60)
    if rc_ns != 0 or rc_d != 0:
        return TestIntegrityReport(
            integrity_ok=False,
            violations=[{"code": "diff_unavailable", "file": "", "detail": "unable to compute base..head diff"}],
        )
    return analyze_test_integrity_diff(d_out, name_status_lines=ns_out.splitlines())


def _parse_python_cov_json(cov_json: pathlib.Path) -> tuple[float, float]:
    if not cov_json.is_file():
        return 0.0, 0.0
    data = json.loads(cov_json.read_text(encoding="utf-8"))
    bundle = float((data.get("totals") or {}).get("percent_covered") or 0.0)
    files = data.get("files") or {}
    if not files:
        return bundle, 0.0
    mins = [float((m.get("summary") or {}).get("percent_covered") or 0.0) for m in files.values()]
    return round(bundle, 2), round(min(mins), 2)


def _parse_jacoco_xml(xml_path: pathlib.Path) -> tuple[float, float]:
    if not xml_path.is_file():
        return 0.0, 0.0
    root = ET.parse(xml_path).getroot()
    total_cov = total_miss = 0
    class_pcts: list[float] = []
    for pkg in root.findall("package"):
        for cls in pkg.findall("class"):
            for c in cls.findall("counter"):
                if c.attrib.get("type") == "LINE":
                    m, cov = int(c.attrib.get("missed", "0")), int(c.attrib.get("covered", "0"))
                    if m + cov > 0:
                        class_pcts.append((cov / (m + cov)) * 100.0)
    for c in root.findall("counter"):
        if c.attrib.get("type") == "LINE":
            total_miss = int(c.attrib.get("missed", "0"))
            total_cov = int(c.attrib.get("covered", "0"))
    bundle = 0.0 if (total_cov + total_miss) == 0 else (total_cov / (total_cov + total_miss)) * 100.0
    min_mod = min(class_pcts) if class_pcts else bundle
    return round(bundle, 2), round(min_mod, 2)


def _parse_go_coverprofile(profile: pathlib.Path) -> tuple[float, float]:
    if not profile.is_file():
        return 0.0, 0.0
    per_file: dict[str, list[int]] = {}
    for ln in profile.read_text(encoding="utf-8").splitlines():
        if not ln.strip() or ln.startswith("mode:"):
            continue
        parts = ln.split()
        if len(parts) != 3:
            continue
        fname = parts[0].split(":", 1)[0]
        stmts, count = int(parts[1]), int(parts[2])
        rec = per_file.setdefault(fname, [0, 0])
        rec[0] += stmts
        if count > 0:
            rec[1] += stmts
    if not per_file:
        return 0.0, 0.0
    tot_s = sum(v[0] for v in per_file.values())
    tot_c = sum(v[1] for v in per_file.values())
    bundle = 0.0 if tot_s == 0 else (tot_c / tot_s) * 100.0
    min_mod = min((0.0 if v[0] == 0 else (v[1] / v[0]) * 100.0) for v in per_file.values())
    return round(bundle, 2), round(min_mod, 2)


def _parse_js_cov_summary(summary_json: pathlib.Path) -> tuple[float, float]:
    if not summary_json.is_file():
        return 0.0, 0.0
    data = json.loads(summary_json.read_text(encoding="utf-8"))
    bundle = float(((data.get("total") or {}).get("lines") or {}).get("pct") or 0.0)
    mod_pcts = [
        float(((v or {}).get("lines") or {}).get("pct") or 0.0)
        for k, v in data.items()
        if k != "total" and isinstance(v, Mapping)
    ]
    min_mod = min(mod_pcts) if mod_pcts else bundle
    return round(bundle, 2), round(min_mod, 2)


def _detect_language(repo_dir: pathlib.Path, configured_lang: str = "") -> str:
    if configured_lang and configured_lang in ("python", "java", "go", "javascript", "typescript", "js", "ts"):
        return configured_lang
    if (repo_dir / "pom.xml").is_file() or (repo_dir / "backend" / "pom.xml").is_file():
        return "java"
    if (repo_dir / "go.mod").is_file():
        return "go"
    if (repo_dir / "pyproject.toml").is_file() or (repo_dir / "requirements.txt").is_file() or (repo_dir / "tests").is_dir():
        return "python"
    if (repo_dir / "package.json").is_file() or (repo_dir / "nodejs" / "package.json").is_file():
        return "typescript"
    return "unknown"


def _run_language_suite(
    repo_dir: pathlib.Path,
    *,
    language: str,
    timeout_s: int = 600,
    python_bin: str | None = None,
) -> dict[str, Any]:
    """Run independent test and coverage suite inside the fresh checkout."""
    commands_log: list[dict[str, Any]] = []
    py = python_bin or _VERIFIER_HOOKS.get("python_bin") or sys.executable

    if language == "python":
        cov_json = repo_dir / ".iv-coverage.json"
        cov_target = "src" if (repo_dir / "src").is_dir() else "."
        env = dict(os.environ)
        for drop in ("CHIEF_CONFIG", "CHIEF_PROFILE", "AGENT_ECONOMICS_LEDGER_BACKEND", "AGENT_ECONOMICS_PG_SCHEMA"):
            env.pop(drop, None)
        if (repo_dir / "src").is_dir():
            env["PYTHONPATH"] = str(repo_dir / "src")
        cmd = [
            py,
            "-m",
            "pytest",
            f"--cov={cov_target}",
            f"--cov-report=json:{cov_json}",
            "-q",
            "-p",
            "no:cacheprovider",
        ]
        rc, out, err = _run_subprocess(cmd, cwd=repo_dir, env=env, timeout=timeout_s)
        commands_log.append({"cmd": "pytest", "rc": rc})
        bundle_cov, min_mod_cov = _parse_python_cov_json(cov_json)
        return {
            "tests_passed": rc == 0,
            "bundle_cov": bundle_cov,
            "min_module_cov": min_mod_cov,
            "commands": commands_log,
            "runner_error": "" if rc in (0, 1) else _mask(err or out)[-180:],
        }

    if language == "java":
        pom_dir = repo_dir / "backend" if (repo_dir / "backend" / "pom.xml").is_file() else repo_dir
        mvn_bin = "./mvnw" if (pom_dir / "mvnw").is_file() else "mvn"
        cmd = [mvn_bin, "-B", "test", "jacoco:report"]
        rc, out, err = _run_subprocess(cmd, cwd=pom_dir, timeout=timeout_s)
        commands_log.append({"cmd": "mvn test jacoco:report", "rc": rc})
        xmls = sorted(pom_dir.glob("**/target/site/jacoco/jacoco.xml"))
        bundle_cov, min_mod_cov = _parse_jacoco_xml(xmls[0]) if xmls else (0.0, 0.0)
        return {
            "tests_passed": rc == 0,
            "bundle_cov": bundle_cov,
            "min_module_cov": min_mod_cov,
            "commands": commands_log,
            "runner_error": "" if rc in (0, 1) else _mask(err or out)[-180:],
        }

    if language == "go":
        cov_file = repo_dir / ".iv-go.cover"
        cmd = ["go", "test", f"-coverprofile={cov_file}", "./..."]
        rc, out, err = _run_subprocess(cmd, cwd=repo_dir, timeout=timeout_s)
        commands_log.append({"cmd": "go test -coverprofile", "rc": rc})
        bundle_cov, min_mod_cov = _parse_go_coverprofile(cov_file)
        return {
            "tests_passed": rc == 0,
            "bundle_cov": bundle_cov,
            "min_module_cov": min_mod_cov,
            "commands": commands_log,
            "runner_error": "" if rc in (0, 1) else _mask(err or out)[-180:],
        }

    if language in ("javascript", "typescript", "js", "ts"):
        pkg_dir = repo_dir / "nodejs" if (repo_dir / "nodejs" / "package.json").is_file() else repo_dir
        cmd = ["npm", "test", "--", "--coverage"]
        rc, out, err = _run_subprocess(cmd, cwd=pkg_dir, timeout=timeout_s)
        commands_log.append({"cmd": "npm test -- --coverage", "rc": rc})
        summary = pkg_dir / "coverage" / "coverage-summary.json"
        bundle_cov, min_mod_cov = _parse_js_cov_summary(summary)
        return {
            "tests_passed": rc == 0,
            "bundle_cov": bundle_cov,
            "min_module_cov": min_mod_cov,
            "commands": commands_log,
            "runner_error": "" if rc in (0, 1) else _mask(err or out)[-180:],
        }

    return {
        "tests_passed": False,
        "bundle_cov": 0.0,
        "min_module_cov": 0.0,
        "commands": commands_log,
        "runner_error": f"unsupported language runner: {language}",
    }


def _resolve_clone_url(repo: str, candidate: Mapping[str, Any], env_cfg: Mapping[str, Any]) -> str:
    explicit = str(candidate.get("clone_url") or "").strip()
    if explicit:
        return explicit
    mirrors_root = str(env_cfg.get("mirrors_root") or "").strip()
    if mirrors_root:
        local_mirror = pathlib.Path(mirrors_root) / repo.replace("/", "_")
        if local_mirror.exists():
            return str(local_mirror)
    return f"https://github.com/{repo}.git"


def run_independent_verification(
    candidate: Mapping[str, Any],
    *,
    env_cfg: Mapping[str, Any] | None = None,
    python_bin: str | None = None,
) -> dict[str, Any]:
    """Checkout exact PR head SHA into a fresh ephemeral workspace, run tests+coverage+integrity, and build signed verdict."""
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.independent_verifier_env()
    repo = str(candidate.get("repo") or "").strip()
    pr_num = int(candidate.get("pr_number") or 0)
    head_sha = str(candidate.get("head_sha") or "").strip()
    base_sha = str(candidate.get("base_sha") or "").strip()
    family = str(candidate.get("owning_chief") or "PLT").strip().upper()
    min_cov = float(cfg.get("min_coverage_pct") or 85.0)
    ws_root_raw = str(cfg.get("workspace_root") or "").strip()
    if ws_root_raw:
        pathlib.Path(ws_root_raw).mkdir(parents=True, exist_ok=True)
    ws = pathlib.Path(tempfile.mkdtemp(prefix="iv-ws-", dir=ws_root_raw or None))
    t0 = time.monotonic()

    checked_out_sha = ""
    commands: list[dict[str, Any]] = []
    bundle_cov = 0.0
    min_module_cov = 0.0
    integrity_ok = False
    integrity_violations: list[dict[str, str]] = []
    tests_passed = False
    runner_error = ""

    try:
        clone_src = _resolve_clone_url(repo, candidate, cfg)
        repo_dir = ws / "repo"
        _safe_heartbeat(f"checkout {repo}#{pr_num} {head_sha[:8]}")
        rc_clone, _, err_clone = _run_subprocess(["git", "clone", "--no-single-branch", clone_src, str(repo_dir)], timeout=180)
        commands.append({"cmd": "git clone", "rc": rc_clone})
        if rc_clone != 0:
            runner_error = f"clone failed: {err_clone[:140]}"
        else:
            # Ensure head_sha (and base_sha if supplied) exist locally even on PR refs
            rc_cat, _, _ = _run_subprocess(["git", "cat-file", "-e", f"{head_sha}^{{commit}}"], cwd=repo_dir, timeout=30)
            if rc_cat != 0 and pr_num > 0:
                _run_subprocess(["git", "fetch", "origin", f"pull/{pr_num}/head"], cwd=repo_dir, timeout=120)
            rc_co, _, err_co = _run_subprocess(["git", "checkout", "--detach", head_sha], cwd=repo_dir, timeout=60)
            commands.append({"cmd": "git checkout --detach", "rc": rc_co})
            if rc_co != 0:
                runner_error = f"checkout failed: {err_co[:140]}"
            else:
                _, rev_out, _ = _run_subprocess(["git", "rev-parse", "HEAD"], cwd=repo_dir, timeout=30)
                checked_out_sha = rev_out.strip()
                if checked_out_sha != head_sha:
                    runner_error = f"checked out SHA mismatch ({checked_out_sha[:12]} != {head_sha[:12]})"
                else:
                    _safe_heartbeat(f"integrity {repo}#{pr_num}")
                    effective_base = base_sha
                    if not effective_base:
                        base_ref_name = str(candidate.get("base_ref") or "main").strip()
                        _, mb_out, _ = _run_subprocess(["git", "merge-base", f"origin/{base_ref_name}", head_sha], cwd=repo_dir, timeout=30)
                        effective_base = mb_out.strip()
                    if effective_base:
                        integ = scan_repo_test_integrity(repo_dir, base_ref=effective_base, head_ref=head_sha)
                        integrity_ok = integ.integrity_ok
                        integrity_violations = list(integ.violations)
                    else:
                        integrity_ok = False
                        integrity_violations = [{"code": "base_sha_missing", "file": "", "detail": "unable to resolve base SHA"}]

                    _safe_heartbeat(f"tests {repo}#{pr_num}")
                    lang = _detect_language(repo_dir, str(candidate.get("repo_language") or ""))
                    suite = _run_language_suite(
                        repo_dir,
                        language=lang,
                        timeout_s=int(cfg.get("activity_timeout_s") or 600),
                        python_bin=python_bin,
                    )
                    tests_passed = bool(suite["tests_passed"])
                    bundle_cov = float(suite["bundle_cov"])
                    min_module_cov = float(suite["min_module_cov"])
                    commands.extend(suite["commands"])
                    if suite["runner_error"]:
                        runner_error = str(suite["runner_error"])
    finally:
        shutil.rmtree(ws, ignore_errors=True)

    duration_s = round(time.monotonic() - t0, 2)
    cov_ok = tests_passed and bundle_cov >= min_cov and min_module_cov >= min_cov
    blocker_count = 0
    if runner_error:
        blocker_count += 1
    if not tests_passed:
        blocker_count += 1
    if not cov_ok:
        blocker_count += 1
    if not integrity_ok:
        blocker_count += max(1, len(integrity_violations))

    verdict = "PASS" if (tests_passed and cov_ok and integrity_ok and not runner_error and blocker_count == 0) else "FAIL"
    raw_payload = {
        "sha": head_sha,
        "verdict": verdict,
        "bundle_cov": bundle_cov,
        "min_module_cov": min_module_cov,
        "integrity_ok": integrity_ok,
        "open_blockers": blocker_count,
    }
    hmac_key = load_verifier_hmac_key(cfg)
    if hmac_key:
        signed_payload = sign_verdict_payload(raw_payload, key=hmac_key)
        sig_status = "signed_hmac_sha256"
    else:
        signed_payload = None
        sig_status = "missing_hmac_key"
        verdict = "FAIL"
        runner_error = runner_error or "verifier HMAC signing key unavailable"

    return {
        "repo": repo,
        "pr_number": pr_num,
        "family": family,
        "head_sha": head_sha,
        "checked_out_sha": checked_out_sha,
        "verdict": verdict,
        "bundle_cov": bundle_cov,
        "min_module_cov": min_module_cov,
        "integrity_ok": integrity_ok,
        "integrity_violations": integrity_violations,
        "open_blockers": blocker_count,
        "tests_passed": tests_passed,
        "runner_error": _mask(runner_error),
        "duration_s": duration_s,
        "commands": commands,
        "signature_status": sig_status,
        "signed_payload": signed_payload,
        "comment_body": format_verdict_comment(signed_payload) if signed_payload else "",
    }


class IndependentVerifierLedger:
    """Append-only JSONL ledger recording every independent verification run."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)

    def append(self, record: Mapping[str, Any]) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safe = dict(record)
        safe.setdefault("timestamp_utc", _now_utc())
        # Never persist secrets or raw key bytes
        safe.pop("hmac_key", None)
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
                    obj = json.loads(ln)
                    if isinstance(obj, dict):
                        out.append(obj)
                except json.JSONDecodeError:
                    continue
        return out


def _gh_post_pr_comment(
    repo: str,
    pr_number: int,
    body: str,
    *,
    gh_app_bin: str,
    runner: Callable[..., tuple[int, str, str]] | None = None,
) -> None:
    run_fn = runner or _run_subprocess
    rc, _, err = run_fn([gh_app_bin, "pr", "comment", str(pr_number), "--repo", repo, "--body", body], timeout=60)
    if rc != 0:
        raise RuntimeError(_mask(f"gh pr comment failed for {repo}#{pr_number} (rc={rc}): {err}"))


def _has_valid_signed_verdict(
    comments: list[Mapping[str, Any]],
    *,
    head_sha: str,
    author: str,
    owning_chief: str,
    env_cfg: Mapping[str, Any],
) -> bool:
    gb_cfg = _cfg_mod.gate_b_prod_env()
    key = load_verifier_hmac_key(env_cfg)
    parsed = _gbp.parse_gate_b_audit_comment(
        comments,
        head_sha=head_sha,
        author=author,
        owning_chief=owning_chief,
        trusted_auditors=gb_cfg["trusted_auditors"],
        verifier_hmac_key=key,
        automation_auditors=env_cfg["automation_auditors"],
    )
    return bool(parsed.get("marker")) and str(parsed.get("sha") or "") == head_sha


@activity.defn(name="verifier_list_candidates_activity")
def verifier_list_candidates_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """List open, non-draft, mergeable PR heads needing independent verification across Gate B repos."""
    env_cfg = _cfg_mod.independent_verifier_env()
    gb_cfg = _cfg_mod.gate_b_prod_env()
    orch_cfg = _cfg_mod.load()
    gh_bin = env_cfg["gh_app_bin"]
    lister = _VERIFIER_HOOKS.get("pr_lister")
    debt_store = _VERIFIER_HOOKS.get("debt_store")
    if debt_store is None:
        debt_store = _de.open_debt_store(orch_cfg)

    repo_meta: dict[str, tuple[str, str]] = {_gbp.ORCHESTRATOR_REPO: ("PLT", "python")}
    for entry in orch_cfg.get("repos") or []:
        if isinstance(entry, Mapping) and entry.get("enabled", True):
            r = str(entry.get("repo") or "").strip()
            if r:
                chief = str(entry.get("chief") or entry.get("slug") or "PLT").strip().upper()
                lang = str(entry.get("language") or ("java" if chief in ("CON", "OPF", "MSF", "LEND", "CBDC") else "python")).strip().lower()
                repo_meta[r] = (chief, lang)

    scan_repos = list(_VERIFIER_HOOKS.get("scan_repos") or _gbp.configured_scan_repos(orch_cfg))
    held_prs = set(gb_cfg["held_prs"])
    candidates: list[dict[str, Any]] = []
    skipped_verified = 0
    list_errors: list[dict[str, Any]] = []

    for repo in scan_repos:
        chief, lang = repo_meta.get(repo, ("PLT", "python"))
        try:
            raw_prs = lister(repo) if lister is not None else _gbp.gh_list_open_prs(repo, gh_app_bin=gh_bin)
        except Exception as exc:
            err_msg = _mask(str(exc))[:180]
            list_errors.append({"repo": repo, "error": err_msg})
            debt_store.record_debt(
                family=chief,
                repo=repo,
                card_key=f"{chief}-VERIFIER",
                gate="independent_verifier",
                finding=f"verifier_list_failed:{err_msg}",
                severity="major",
                src_ref=repo,
            )
            continue

        for raw_pr in _gbp.filter_scannable_prs(raw_prs):
            pr_num = int(raw_pr.get("number") or 0)
            pr_ref = f"{repo}#{pr_num}"
            if pr_ref in held_prs:
                continue
            if str(raw_pr.get("mergeable") or "").upper() != "MERGEABLE":
                continue
            head_sha = str(raw_pr.get("headRefOid") or raw_pr.get("head_sha") or "").strip()
            if not head_sha:
                continue
            raw_auth = raw_pr.get("author")
            author = str(raw_auth.get("login") if isinstance(raw_auth, Mapping) else raw_auth or "").strip()
            pr_chief = str(raw_pr.get("owning_chief") or chief).strip().upper()
            pr_lang = str(raw_pr.get("language") or lang).strip().lower()
            comments = list(raw_pr.get("comments") or [])
            if _has_valid_signed_verdict(comments, head_sha=head_sha, author=author, owning_chief=pr_chief, env_cfg=env_cfg):
                skipped_verified += 1
                continue
            candidates.append(
                {
                    "repo": repo,
                    "pr_number": pr_num,
                    "head_sha": head_sha,
                    "base_sha": str(raw_pr.get("baseRefOid") or "").strip(),
                    "base_ref": str(raw_pr.get("baseRefName") or "main").strip(),
                    "author": author,
                    "owning_chief": pr_chief,
                    "repo_language": pr_lang,
                    "clone_url": str(raw_pr.get("clone_url") or "").strip(),
                }
            )
    return {
        "candidates": candidates,
        "skipped_verified": skipped_verified,
        "list_errors": list_errors,
    }


@activity.defn(name="verifier_execute_pr_head_activity")
def verifier_execute_pr_head_activity(candidate: dict[str, Any]) -> dict[str, Any]:
    """Execute real independent checkout + tests + coverage + test-integrity scan and record ledger & debt."""
    env_cfg = _cfg_mod.independent_verifier_env()
    orch_cfg = _cfg_mod.load()
    debt_store = _VERIFIER_HOOKS.get("debt_store")
    if debt_store is None:
        debt_store = _de.open_debt_store(orch_cfg)

    res = run_independent_verification(candidate, env_cfg=env_cfg)

    debt_id = ""
    if res["verdict"] != "PASS" or res["runner_error"]:
        reason_bits = []
        if res["runner_error"]:
            reason_bits.append(f"runner={res['runner_error'][:80]}")
        if not res["tests_passed"]:
            reason_bits.append("tests_failed")
        if not res["integrity_ok"]:
            codes = sorted({v.get("code", "integrity") for v in res["integrity_violations"]})
            reason_bits.append("integrity=" + ",".join(codes[:4]))
        if res["bundle_cov"] < float(env_cfg["min_coverage_pct"]) or res["min_module_cov"] < float(env_cfg["min_coverage_pct"]):
            reason_bits.append(f"cov={res['bundle_cov']}/{res['min_module_cov']}")
        d_rec = debt_store.record_debt(
            family=res["family"],
            repo=res["repo"],
            card_key=f"{res['family']}-PR-{res['pr_number']}",
            gate="independent_verifier",
            finding=f"verifier_fail:{'; '.join(reason_bits) or 'failed'}"[:240],
            severity="major",
            src_ref=f"{res['repo']}#{res['pr_number']}@{res['head_sha'][:12]}",
        )
        debt_id = str(d_rec.get("debt_id") or "")

    ledger = IndependentVerifierLedger(env_cfg["ledger_path"])
    ledger.append(
        {
            "repo": res["repo"],
            "pr_number": res["pr_number"],
            "family": res["family"],
            "head_sha": res["head_sha"],
            "checked_out_sha": res["checked_out_sha"],
            "verdict": res["verdict"],
            "bundle_cov": res["bundle_cov"],
            "min_module_cov": res["min_module_cov"],
            "integrity_ok": res["integrity_ok"],
            "open_blockers": res["open_blockers"],
            "duration_s": res["duration_s"],
            "signature_status": res["signature_status"],
            "debt_id": debt_id,
            "runner_error": res["runner_error"],
        }
    )
    res["debt_id"] = debt_id
    return res


@activity.defn(name="verifier_post_verdict_comment_activity")
def verifier_post_verdict_comment_activity(req: dict[str, Any]) -> dict[str, Any]:
    """Post ONE signed [GATE-B-AUDIT] PR conversation comment via GitHub App helper (idempotent per SHA)."""
    env_cfg = _cfg_mod.independent_verifier_env()
    repo = str(req.get("repo") or "").strip()
    pr_num = int(req.get("pr_number") or 0)
    head_sha = str(req.get("head_sha") or "").strip()
    author = str(req.get("author") or "").strip()
    family = str(req.get("family") or "PLT").strip().upper()
    body = str(req.get("comment_body") or "").strip()
    if not body or str(req.get("signature_status") or "") != "signed_hmac_sha256":
        return {"posted": False, "reason": "unsigned_or_empty_comment"}

    lister = _VERIFIER_HOOKS.get("pr_lister")
    if lister is not None:
        raw_prs = lister(repo)
        for p in raw_prs:
            if int(p.get("number") or 0) == pr_num:
                if _has_valid_signed_verdict(
                    list(p.get("comments") or []),
                    head_sha=head_sha,
                    author=author,
                    owning_chief=family,
                    env_cfg=env_cfg,
                ):
                    return {"posted": False, "reason": "already_posted"}

    commenter = _VERIFIER_HOOKS.get("pr_commenter")
    if commenter is not None:
        commenter(repo, pr_num, body)
    else:
        _gh_post_pr_comment(repo, pr_num, body, gh_app_bin=env_cfg["gh_app_bin"])
    return {"posted": True, "reason": "posted"}


@workflow.defn(name="IndependentVerifierChildWorkflow")
class IndependentVerifierChildWorkflow:
    """Idempotent child workflow verifying one (repo, pr_number, head_sha) and posting its signed verdict."""

    @workflow.run
    async def run(self, candidate: dict[str, Any]) -> dict[str, Any]:
        timeout_s = max(60, int(candidate.get("activity_timeout_s") or 900))
        res = await workflow.execute_activity(
            "verifier_execute_pr_head_activity",
            candidate,
            start_to_close_timeout=timedelta(seconds=timeout_s),
            heartbeat_timeout=timedelta(seconds=300),
            retry_policy=ACTIVITY_RETRY_POLICY,
        )
        post_res = {"posted": False, "reason": "skipped"}
        if res.get("comment_body") and res.get("signature_status") == "signed_hmac_sha256":
            post_res = await workflow.execute_activity(
                "verifier_post_verdict_comment_activity",
                {
                    "repo": res["repo"],
                    "pr_number": res["pr_number"],
                    "head_sha": res["head_sha"],
                    "author": candidate.get("author", ""),
                    "family": res["family"],
                    "comment_body": res["comment_body"],
                    "signature_status": res["signature_status"],
                },
                start_to_close_timeout=timedelta(seconds=120),
                retry_policy=ACTIVITY_RETRY_POLICY,
            )
        return {**res, "comment_posted": bool(post_res.get("posted")), "comment_reason": post_res.get("reason", "")}


@workflow.defn(name="IndependentVerifierSweepWorkflow")
class IndependentVerifierSweepWorkflow:
    """Scheduled sweep spawning one IndependentVerifierChildWorkflow per unverified open PR head."""

    def __init__(self) -> None:
        self._last_status: dict[str, Any] = {"mode": "init", "candidates_count": 0, "results": []}

    @workflow.query
    def status(self) -> dict[str, Any]:
        return dict(self._last_status)

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if bool(cfg.get("paused")):
            self._last_status = {"mode": "paused", "candidates_count": 0, "results": []}
            return dict(self._last_status)

        listing = await workflow.execute_activity(
            "verifier_list_candidates_activity",
            cfg,
            start_to_close_timeout=timedelta(seconds=180),
            retry_policy=ACTIVITY_RETRY_POLICY,
        )
        candidates = list(listing.get("candidates") or [])
        results: list[dict[str, Any]] = []
        child_timeout = max(60, int(cfg.get("child_timeout_s") or 1200))

        for cand in candidates:
            repo_slug = re.sub(r"[^a-z0-9]+", "-", str(cand.get("repo") or "repo").lower()).strip("-")
            pr_num = int(cand.get("pr_number") or 0)
            sha_short = str(cand.get("head_sha") or "")[:12].lower()
            child_id = CHILD_WORKFLOW_ID_PATTERN.format(slug=f"{repo_slug}-pr-{pr_num}-{sha_short}")
            try:
                child_res = await workflow.execute_child_workflow(
                    IndependentVerifierChildWorkflow.run,
                    cand,
                    id=child_id,
                    execution_timeout=timedelta(seconds=child_timeout),
                    id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                )
                results.append(child_res)
            except ChildWorkflowError as exc:
                results.append(
                    {
                        "repo": cand.get("repo", ""),
                        "pr_number": pr_num,
                        "head_sha": cand.get("head_sha", ""),
                        "verdict": "FAIL",
                        "comment_posted": False,
                        "runner_error": f"child_workflow_error: {str(exc)[:140]}",
                    }
                )

        self._last_status = {
            "mode": "active",
            "candidates_count": len(candidates),
            "skipped_verified": int(listing.get("skipped_verified") or 0),
            "list_errors": list(listing.get("list_errors") or []),
            "results": results,
        }
        return dict(self._last_status)


async def ensure_independent_verifier_schedule(
    client: Any,
    *,
    env_cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Idempotently ensure Temporal Schedule 'independent-verifier' (agentops, overlap SKIP)."""
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.independent_verifier_env()
    sid = str(cfg["schedule_id"])
    iv = int(cfg["interval_s"])
    paused = bool(cfg.get("paused", False))
    tq = str(cfg.get("task_queue") or "chief-plt")
    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            IndependentVerifierSweepWorkflow.run,
            {"paused": paused, "child_timeout_s": int(cfg.get("child_timeout_s") or 1200)},
            id=SWEEP_WORKFLOW_ID_PATTERN.format(activity=sid),
            task_queue=tq,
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


async def ensure_independent_verifier_schedule_with_retry(
    client: Any,
    *,
    env_cfg: Mapping[str, Any] | None = None,
    max_attempts: int = 3,
    backoff_s: float = 0.25,
) -> dict[str, Any]:
    """Ensure independent-verifier schedule at boot with bounded retry and redacted logging."""
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            res = await ensure_independent_verifier_schedule(client, env_cfg=env_cfg)
            _LOGGER.info("independent-verifier schedule ensured: %s", res)
            return res
        except Exception as exc:
            last_exc = exc
            _LOGGER.warning("independent-verifier schedule ensure attempt %d failed: %s", attempt + 1, _mask(str(exc)))
            if attempt < max_attempts - 1 and backoff_s > 0:
                await asyncio.sleep(backoff_s * (attempt + 1))
    raise RuntimeError(_mask(f"independent-verifier schedule ensure failed after {max_attempts} attempts: {last_exc}"))
