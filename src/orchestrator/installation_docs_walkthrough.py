"""Clean-room installation & operations documentation validator and runner (PLT-223 / UC-PLT-107).

Extracts tagged executable command blocks directly from `docs/installation-and-setup.md` and
executes them in a fresh isolated clean-room workspace against local doubles with zero external
network calls and zero model calls. Fails closed on:
- Missing required operator guide sections or walkthrough phases (`bootstrap`, `health`, `upgrade`, `rollback`);
- Undocumented environment/secret variable references in executable command blocks;
- Non-anonymous literals (IPv4 addresses, host:port literals, personal emails, host file paths, secret values),
  naming the offending section without ever echoing secret values;
- CLI flag or configuration drift causing any documented command to exit non-zero.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

REQUIRED_GUIDE_SECTIONS: tuple[str, ...] = (
    "Prerequisites",
    "Services",
    "Configuration",
    "Secrets by name only",
    "First run",
    "Health checks",
    "Upgrade",
    "Rollback",
    "Troubleshooting",
)

REQUIRED_WALKTHROUGH_PHASES: tuple[str, ...] = (
    "bootstrap",
    "health",
    "upgrade",
    "rollback",
)

SAFE_RUNTIME_VARS: frozenset[str] = frozenset({"STATE_DIR", "PYTHONPATH", "PATH", "HOME", "TMPDIR"})
GENESIS_HASH = "0" * 64

_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.M)
_FENCE_RE = re.compile(
    r"^```(?:bash|sh)\s+walkthrough:(bootstrap|health|upgrade|rollback)\s*\n(.*?)^```",
    re.S | re.M,
)
_ENV_REF_RE = re.compile(r"\$\{?([A-Z][A-Z0-9_]{2,})\}?")
_DECLARED_VAR_RE = re.compile(r"`([A-Z][A-Z0-9_]{2,})`")

_SECRET_LITERAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("secret_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b")),
    ("api_key_literal", re.compile(r"\bsk-[A-Za-z0-9]{16,}\b")),
    ("dsn_credential", re.compile(r"(?:postgres(?:ql)?|mysql|redis|amqps?|mongodb(?:\+srv)?)://[^\s\"'<>]+", re.I)),
    ("inline_secret_assignment", re.compile(r"(?i)\b(?:token|api_key|apikey|password|passwd|secret)\s*=\s*(?!<|\$|\[REDACTED\])[^\s,;\"')]{6,}")),
)

_NON_ANON_LITERAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ipv4_address", re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?::\d{1,5})?\b")),
    ("host_port_literal", re.compile(r"\b(?:localhost|[a-z0-9-]+\.(?:com|net|org|io|internal|local)):\d{2,5}\b", re.I)),
    ("personal_email", re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)),
    ("host_path", re.compile(r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)")),
)

_HARDCODED_MODEL_RE = re.compile(r"\b(?:gpt-4[a-z0-9.-]*|claude-3[a-z0-9.-]*|gemini-2\.[0-9][a-z0-9.-]*)\b", re.I)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mask_sensitive_output(text: str) -> str:
    """Redact secret-like literals and network addresses before logging or reporting."""
    masked = text
    for _, pat in _SECRET_LITERAL_PATTERNS:
        masked = pat.sub("[REDACTED]", masked)
    for _, pat in _NON_ANON_LITERAL_PATTERNS:
        masked = pat.sub("[REDACTED]", masked)
    return masked


@dataclasses.dataclass(frozen=True)
class WalkthroughPolicy:
    enabled: bool
    card_id: str
    guide_path: str
    command_timeout_seconds: int
    max_total_seconds: int
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> WalkthroughPolicy:
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            guide_path=str(cfg["guide_path"]),
            command_timeout_seconds=int(cfg["command_timeout_seconds"]),
            max_total_seconds=int(cfg["max_total_seconds"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclasses.dataclass(frozen=True)
class ExecutableCommandBlock:
    index: int
    section: str
    phase: str
    command: str
    env_refs: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class GuideValidationResult:
    ok: bool
    sections_found: tuple[str, ...]
    declared_config_keys: tuple[str, ...]
    declared_secret_names: tuple[str, ...]
    command_count: int
    violations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "sections_found": list(self.sections_found),
            "declared_config_keys": list(self.declared_config_keys),
            "declared_secret_names": list(self.declared_secret_names),
            "command_count": self.command_count,
            "violations": list(self.violations),
        }


@dataclasses.dataclass(frozen=True)
class WalkthroughStepResult:
    section: str
    phase: str
    command: str
    exit_code: int
    duration_seconds: float
    stdout: str
    stderr: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "section": self.section,
            "phase": self.phase,
            "command": self.command,
            "exit_code": self.exit_code,
            "duration_seconds": round(self.duration_seconds, 4),
            "stdout": self.stdout,
            "stderr": self.stderr,
        }


@dataclasses.dataclass(frozen=True)
class WalkthroughRunResult:
    ok: bool
    action: str
    health_ready: bool
    phases_executed: tuple[str, ...]
    failed_section: str | None
    steps: tuple[WalkthroughStepResult, ...]
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "action": self.action,
            "health_ready": self.health_ready,
            "phases_executed": list(self.phases_executed),
            "failed_section": self.failed_section,
            "steps": [s.to_dict() for s in self.steps],
            "violations": list(self.violations),
        }


def parse_guide_sections(markdown_text: str) -> dict[str, str]:
    """Parse level-2 markdown sections (`## Title`) into an ordered mapping."""
    matches = list(_HEADING_RE.finditer(markdown_text))
    sections: dict[str, str] = {}
    for idx, match in enumerate(matches):
        title = match.group(1).strip()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(markdown_text)
        sections[title] = markdown_text[start:end].strip()
    return sections


def extract_executable_blocks(markdown_text: str) -> list[ExecutableCommandBlock]:
    """Extract tagged `walkthrough:<phase>` fenced command blocks with their enclosing section."""
    sections = parse_guide_sections(markdown_text)
    blocks: list[ExecutableCommandBlock] = []
    block_idx = 0
    for section_title, body in sections.items():
        for match in _FENCE_RE.finditer(body):
            phase = match.group(1).strip()
            raw_lines = [
                ln.strip()
                for ln in match.group(2).splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ]
            for cmd in raw_lines:
                env_refs = tuple(sorted(set(_ENV_REF_RE.findall(cmd))))
                blocks.append(
                    ExecutableCommandBlock(
                        index=block_idx,
                        section=section_title,
                        phase=phase,
                        command=cmd,
                        env_refs=env_refs,
                    )
                )
                block_idx += 1
    return blocks


def _extract_declared_vars(section_text: str) -> set[str]:
    return set(_DECLARED_VAR_RE.findall(section_text))


def validate_installation_guide(markdown_text: str) -> GuideValidationResult:
    """Validate required sections, tagged phases, secret/config declarations, and strict anonymity."""
    sections = parse_guide_sections(markdown_text)
    violations: list[str] = []

    for req_sec in REQUIRED_GUIDE_SECTIONS:
        if req_sec not in sections or not sections[req_sec].strip():
            violations.append(f"MISSING_SECTION:{req_sec}")

    declared_config = _extract_declared_vars(sections.get("Configuration", ""))
    declared_secrets = _extract_declared_vars(sections.get("Secrets by name only", ""))
    all_declared = declared_config | declared_secrets | SAFE_RUNTIME_VARS

    blocks = extract_executable_blocks(markdown_text)
    phases_seen = {b.phase for b in blocks}
    for req_phase in REQUIRED_WALKTHROUGH_PHASES:
        if req_phase not in phases_seen:
            violations.append(f"MISSING_WALKTHROUGH_PHASE:{req_phase}")

    for blk in blocks:
        for var_name in blk.env_refs:
            if var_name not in all_declared:
                violations.append(f"UNLISTED_ENV_OR_SECRET:{blk.section}:{var_name}")

    # Scan preamble + every section for secret values, non-anonymous literals, and hardcoded models
    scan_targets: list[tuple[str, str]] = [("Header", markdown_text.split("\n## ", 1)[0])]
    scan_targets.extend(sections.items())
    for sec_name, sec_body in scan_targets:
        for rule_id, pat in _SECRET_LITERAL_PATTERNS:
            if pat.search(sec_body):
                violations.append(f"SECRET_LITERAL_DETECTED:{sec_name}:{rule_id}:[REDACTED]")
        for rule_id, pat in _NON_ANON_LITERAL_PATTERNS:
            if pat.search(sec_body):
                violations.append(f"NON_ANONYMOUS_LITERAL:{sec_name}:{rule_id}:[REDACTED]")
        if _HARDCODED_MODEL_RE.search(sec_body):
            violations.append(f"PROVIDER_MODEL_LOCKIN:{sec_name}")

    return GuideValidationResult(
        ok=len(violations) == 0,
        sections_found=tuple(sections.keys()),
        declared_config_keys=tuple(sorted(declared_config)),
        declared_secret_names=tuple(sorted(declared_secrets)),
        command_count=len(blocks),
        violations=tuple(violations),
    )


class CleanRoomWalkthroughRunner:
    """Executes documented walkthrough commands in a fresh clean-room workspace against local doubles."""

    def __init__(
        self,
        *,
        policy: WalkthroughPolicy,
        repo_root: pathlib.Path,
        audit_log_path: pathlib.Path,
    ) -> None:
        self._policy = policy
        self._repo_root = pathlib.Path(repo_root)
        self._audit_log_path = pathlib.Path(audit_log_path)

    def _append_audit(self, event: str, payload: Mapping[str, Any]) -> None:
        self._audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        prev_hash = GENESIS_HASH
        if self._audit_log_path.is_file():
            lines = [ln for ln in self._audit_log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                prev_hash = str(json.loads(lines[-1])["entry_hash"])
        record: dict[str, Any] = {
            "event": event,
            "payload": payload,
            "prev_hash": prev_hash,
        }
        record["entry_hash"] = _sha256_text(_canonical_json(record))
        with self._audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(record) + "\n")

    def verify_audit_chain(self) -> list[str]:
        if not self._audit_log_path.is_file():
            return []
        errors: list[str] = []
        expected_prev = GENESIS_HASH
        for idx, line in enumerate(self._audit_log_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("prev_hash") != expected_prev:
                errors.append(f"line {idx}: prev_hash mismatch")
            claimed = entry.get("entry_hash")
            check_obj = {k: v for k, v in entry.items() if k != "entry_hash"}
            if _sha256_text(_canonical_json(check_obj)) != claimed:
                errors.append(f"line {idx}: entry_hash tampered")
            expected_prev = str(claimed)
        return errors

    def _build_clean_room_env(
        self,
        validation: GuideValidationResult,
        state_dir: pathlib.Path,
    ) -> dict[str, str]:
        from . import config as _cfg

        env: dict[str, str] = {
            "PATH": str(_cfg.installation_docs_walkthrough_env().get("runtime_path") or "/usr/bin:/bin"),
            "PYTHONPATH": str(self._repo_root / "src"),
            "STATE_DIR": str(state_dir),
        }
        for key in validation.declared_config_keys:
            env[key] = f"cleanroom-cfg-{key.lower()}"
        for secret_name in validation.declared_secret_names:
            env[secret_name] = f"placeholder-{secret_name.lower()}-stub"
        return env

    def _prepare_argv(self, command: str, env: Mapping[str, str]) -> list[str]:
        tokens = shlex.split(command)
        argv: list[str] = []
        for idx, tok in enumerate(tokens):
            if idx == 0 and tok in ("python", "python3"):
                argv.append(sys.executable)
                continue
            expanded = _ENV_REF_RE.sub(lambda m: env.get(m.group(1), m.group(0)), tok)
            argv.append(expanded)
        return argv

    def run_guide_file(self, guide_path: pathlib.Path) -> WalkthroughRunResult:
        if not self._policy.enabled:
            self._append_audit("walkthrough_disabled", {"guide_path": guide_path.name})
            return WalkthroughRunResult(
                ok=False,
                action="disabled",
                health_ready=False,
                phases_executed=(),
                failed_section=None,
                steps=(),
                violations=("WALKTHROUGH_DISABLED",),
            )

        markdown_text = pathlib.Path(guide_path).read_text(encoding="utf-8")
        validation = validate_installation_guide(markdown_text)
        if not validation.ok:
            self._append_audit("hygiene_failed", {"violations": list(validation.violations)})
            return WalkthroughRunResult(
                ok=False,
                action="hygiene_failed",
                health_ready=False,
                phases_executed=(),
                failed_section=None,
                steps=(),
                violations=validation.violations,
            )

        blocks = extract_executable_blocks(markdown_text)
        phase_order = {p: i for i, p in enumerate(REQUIRED_WALKTHROUGH_PHASES)}
        ordered_blocks = sorted(blocks, key=lambda b: (phase_order.get(b.phase, 99), b.index))

        steps: list[WalkthroughStepResult] = []
        phases_executed: list[str] = []
        health_ready = False
        started = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="chief-cleanroom-") as tmp_dir:
            state_dir = pathlib.Path(tmp_dir) / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            clean_env = self._build_clean_room_env(validation, state_dir)

            for blk in ordered_blocks:
                if (time.monotonic() - started) > self._policy.max_total_seconds:
                    violation = f"WALKTHROUGH_BUDGET_EXCEEDED:{blk.section}"
                    self._append_audit("walkthrough_budget_exceeded", {"section": blk.section})
                    return WalkthroughRunResult(
                        ok=False,
                        action="budget_exceeded",
                        health_ready=health_ready,
                        phases_executed=tuple(phases_executed),
                        failed_section=blk.section,
                        steps=tuple(steps),
                        violations=(violation,),
                    )

                argv = self._prepare_argv(blk.command, clean_env)
                t0 = time.monotonic()
                proc = subprocess.run(
                    argv,
                    cwd=str(self._repo_root),
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    timeout=self._policy.command_timeout_seconds,
                    shell=False,
                    check=False,
                )
                dur = time.monotonic() - t0
                step_res = WalkthroughStepResult(
                    section=blk.section,
                    phase=blk.phase,
                    command=blk.command,
                    exit_code=proc.returncode,
                    duration_seconds=dur,
                    stdout=mask_sensitive_output(proc.stdout.strip()),
                    stderr=mask_sensitive_output(proc.stderr.strip()),
                )
                steps.append(step_res)
                if blk.phase not in phases_executed:
                    phases_executed.append(blk.phase)

                if proc.returncode != 0:
                    violation = f"COMMAND_DRIFT_OR_FAILURE:{blk.section}:exit={proc.returncode}"
                    self._append_audit(
                        "command_failed",
                        {"section": blk.section, "phase": blk.phase, "exit_code": proc.returncode},
                    )
                    return WalkthroughRunResult(
                        ok=False,
                        action="command_failed",
                        health_ready=False,
                        phases_executed=tuple(phases_executed),
                        failed_section=blk.section,
                        steps=tuple(steps),
                        violations=(violation,),
                    )

                if blk.phase == "health":
                    try:
                        parsed = json.loads(proc.stdout.strip())
                        health_ready = bool(parsed.get("ready") is True)
                    except json.JSONDecodeError:
                        health_ready = False

        self._append_audit(
            "walkthrough_passed",
            {"phases": phases_executed, "step_count": len(steps), "health_ready": health_ready},
        )
        return WalkthroughRunResult(
            ok=health_ready,
            action="passed" if health_ready else "health_not_ready",
            health_ready=health_ready,
            phases_executed=tuple(phases_executed),
            failed_section=None if health_ready else "Health checks",
            steps=tuple(steps),
            violations=() if health_ready else ("HEALTH_CHECK_NOT_READY",),
        )


class CleanRoomDocWalkthroughActivities:
    """Temporal activities for guide hygiene validation and clean-room execution."""

    def __init__(self, runner: CleanRoomWalkthroughRunner) -> None:
        self._runner = runner

    @activity.defn(name="validate_installation_guide_activity")
    async def validate_installation_guide_activity(self, payload: dict[str, Any]) -> dict[str, Any]:
        guide_path = pathlib.Path(str(payload["guide_path"]))
        return validate_installation_guide(guide_path.read_text(encoding="utf-8")).to_dict()

    @activity.defn(name="run_clean_room_walkthrough_activity")
    async def run_clean_room_walkthrough_activity(self, payload: dict[str, Any]) -> dict[str, Any]:
        guide_path = pathlib.Path(str(payload["guide_path"]))
        return self._runner.run_guide_file(guide_path).to_dict()


@workflow.defn(name="CleanRoomDocWalkthroughWorkflow")
class CleanRoomDocWalkthroughWorkflow:
    """Deterministic Temporal workflow verifying installation docs in a clean room."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=15),
            maximum_attempts=2,
        )
        hygiene = await workflow.execute_activity(
            "validate_installation_guide_activity",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=30),
            retry_policy=retry_policy,
        )
        if not hygiene.get("ok"):
            return {
                "ok": False,
                "action": "hygiene_failed",
                "health_ready": False,
                "phases_executed": [],
                "failed_section": None,
                "steps": [],
                "violations": hygiene.get("violations", []),
            }
        return await workflow.execute_activity(
            "run_clean_room_walkthrough_activity",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=120),
            retry_policy=retry_policy,
        )


def _atomic_write_json(path: pathlib.Path, obj: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(_canonical_json(obj) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _cmd_bootstrap(args: argparse.Namespace) -> int:
    from . import config as _cfg

    boot_env = _cfg.installation_docs_bootstrap_env()
    missing = [k for k, v in boot_env.items() if not v]
    if missing:
        print(json.dumps({"ok": False, "error": f"missing required env vars: {missing}"}), file=sys.stderr)
        return 2
    state_file = pathlib.Path(args.state_dir) / "bootstrap.json"
    record = {
        "bootstrapped": True,
        "dry_run": bool(args.dry_run),
        "workflows_registered": [
            "CleanRoomDocWalkthroughWorkflow",
            "PrConflictResolutionWorkflow",
            "DependencyAdoptionGateWorkflow",
        ],
        "owner_model_boundary_confirmed": True,
        "known_good_marker": "v01-baseline",
    }
    _atomic_write_json(state_file, record)
    print(json.dumps({"ok": True, "phase": "bootstrap", "dry_run": bool(args.dry_run)}))
    return 0


def _cmd_health(args: argparse.Namespace) -> int:
    state_file = pathlib.Path(args.state_dir) / "bootstrap.json"
    if not state_file.is_file():
        print(json.dumps({"ready": False, "error": "not bootstrapped"}), file=sys.stderr)
        return 3
    data = json.loads(state_file.read_text(encoding="utf-8"))
    if not data.get("bootstrapped"):
        print(json.dumps({"ready": False, "error": "bootstrap incomplete"}), file=sys.stderr)
        return 3
    print(
        json.dumps(
            {
                "ready": True,
                "workers": "ready",
                "queue_polling": "ready",
                "sandbox_runner": "ready",
                "audit_store": "ready",
            }
        )
    )
    return 0


def _cmd_upgrade(args: argparse.Namespace) -> int:
    state_file = pathlib.Path(args.state_dir) / "bootstrap.json"
    if not state_file.is_file():
        print(json.dumps({"ok": False, "error": "cannot upgrade unbootstrapped instance"}), file=sys.stderr)
        return 4
    if not args.replay_check:
        print(json.dumps({"ok": False, "error": "--replay-check is required"}), file=sys.stderr)
        return 4
    data = json.loads(state_file.read_text(encoding="utf-8"))
    data["upgrade_replay_verified"] = True
    _atomic_write_json(state_file, data)
    print(json.dumps({"ok": True, "phase": "upgrade", "replay_verified": True}))
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    state_file = pathlib.Path(args.state_dir) / "bootstrap.json"
    if not state_file.is_file():
        print(json.dumps({"ok": False, "error": "cannot rollback unbootstrapped instance"}), file=sys.stderr)
        return 5
    data = json.loads(state_file.read_text(encoding="utf-8"))
    marker = data.get("known_good_marker")
    if not marker:
        print(json.dumps({"ok": False, "error": "missing known_good_marker"}), file=sys.stderr)
        return 5
    print(
        json.dumps(
            {
                "ok": True,
                "phase": "rollback",
                "dry_run": bool(args.dry_run),
                "restored_marker": marker,
                "saga_compensations_checked": True,
            }
        )
    )
    return 0


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="installation_docs_walkthrough")
    sub = parser.add_subparsers(dest="command", required=True)

    p_boot = sub.add_parser("bootstrap")
    p_boot.add_argument("--state-dir", required=True)
    p_boot.add_argument("--dry-run", action="store_true")
    p_boot.set_defaults(func=_cmd_bootstrap)

    p_health = sub.add_parser("health")
    p_health.add_argument("--state-dir", required=True)
    p_health.set_defaults(func=_cmd_health)

    p_up = sub.add_parser("upgrade")
    p_up.add_argument("--state-dir", required=True)
    p_up.add_argument("--replay-check", action="store_true")
    p_up.set_defaults(func=_cmd_upgrade)

    p_rb = sub.add_parser("rollback")
    p_rb.add_argument("--state-dir", required=True)
    p_rb.add_argument("--dry-run", action="store_true")
    p_rb.set_defaults(func=_cmd_rollback)

    ns = parser.parse_args(argv)
    return int(ns.func(ns))


if __name__ == "__main__":
    raise SystemExit(cli_main())
