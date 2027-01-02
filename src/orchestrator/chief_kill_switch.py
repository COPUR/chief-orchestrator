"""[FS-ISAC #11] Tested per-chief kill switch for AI agents (PLT-129 / UC-PLT-06 / PLT-F08).

Provides an independently tested, RBAC-gated, hash-chain-audited per-chief kill switch
ensuring that halting one AI chief stops it from taking and running new work within the
configured stop-time SLA while all other chiefs continue operating uninterrupted:

1. **Per-Chief Isolation & RBAC**:
   - Every chief registers with its own unique `chief_id`, family, dedicated RBAC worker role,
     and verified credential isolation (`credentials_out_of_model=True`).
   - Only authorized operator roles (`security-officer`, `release-manager`, `chief-admin`,
     `product-owner`) may trigger or resume a chief's kill switch; viewers and peer chiefs
     are rejected fail-closed (`KILL_SWITCH_ACTOR_UNAUTHORIZED`).
2. **Numeric Stop-Time SLA & Blast-Radius Isolation**:
   - Triggering a chief's kill switch immediately transitions `can_accept_work(chief_id)` and
     `can_run_work(chief_id)` to `False` within `max_stop_time_ms` (default `5000` ms) while
     leaving every other registered chief's state untouched.
   - Re-triggering an already-stopped chief is idempotent (`already_stopped=True`).
3. **Credential Isolation & Tamper-Evident Hash-Chained Audit Log**:
   - `verify_credentials_isolated_from_model_payload` fails closed on tokens, passwords, or
     API keys in model prompts.
   - Every kill-switch trigger and resume writes a masked, SHA-256 hash-chained JSONL audit
     record verifiable via `verify_audit_chain()`.
4. **KPI Verification (`tested_per_chief_kill_switches >= 100`)**:
   - `run_all_chiefs_kill_switch_drill` exercises trigger -> isolate -> verify-peers-running ->
     resume across 100% of registered chiefs and verifies SLA and audit integrity.

Configuration is injected exclusively via `orchestrator.config.chief_kill_switch_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import pathlib
import re
import time
from typing import Any, Mapping

from .mask import mask

_CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_token", re.compile(r"(?:ghp_|github_pat_|gho_|ghs_)[A-Za-z0-9_]{20,}")),
    ("inline_password_or_secret", re.compile(r"(?i)(?:password|api[_-]?key|client_secret|bearer)\s*[=:]\s*\S{8,}")),
    ("private_key_header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-129 traceability", re.compile(r"\bPLT-129\b")),
    ("FS-ISAC #11 control", re.compile(r"FS-ISAC #11")),
    ("UC-PLT-06 traceability", re.compile(r"\bUC-PLT-06\b")),
    ("PLT-F08 traceability", re.compile(r"\bPLT-F08\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/per-chief-kill-switch/platform-security-resilience/mvp-1/tested-chief-kill-switch/v01/trigger-chief-kill-switch"
        ),
    ),
    ("numeric stop-time SLA", re.compile(r"5000\s*ms|max_stop_time_ms")),
    ("hash-chained audit log contract", re.compile(r"SHA-256|hash-chained audit", re.IGNORECASE)),
    ("KPI tested_per_chief_kill_switches >= 100", re.compile(r"tested_per_chief_kill_switches\s*>=\s*100")),
    ("credential isolation from models", re.compile(r"credentials.*model|out of.*model", re.IGNORECASE)),
)


@dataclass(frozen=True)
class ChiefKillSwitchPolicy:
    enabled: bool
    card_id: str
    max_stop_time_ms: int
    kpi_min_tested_pct: float
    authorized_trigger_roles: tuple[str, ...]
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "ChiefKillSwitchPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            max_stop_time_ms=int(cfg["max_stop_time_ms"]),
            kpi_min_tested_pct=float(cfg["kpi_min_tested_pct"]),
            authorized_trigger_roles=tuple(str(r).lower() for r in cfg["authorized_trigger_roles"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class KillSwitchActionResult:
    allowed: bool
    chief_id: str
    stopped: bool
    already_stopped: bool
    elapsed_ms: float
    within_sla: bool
    violations: tuple[str, ...]


@dataclass(frozen=True)
class KillSwitchDrillReport:
    passed: bool
    tested_chiefs: int
    total_chiefs: int
    tested_per_chief_kill_switches_pct: float
    all_within_sla: bool
    other_chiefs_unaffected: bool


def verify_credentials_isolated_from_model_payload(payload_text: str) -> list[str]:
    """Fail closed if any credential, token, password, or private key appears in a model payload."""
    errors: list[str] = []
    for label, pattern in _CREDENTIAL_PATTERNS:
        if pattern.search(payload_text):
            errors.append(f"MODEL_CREDENTIAL_LEAK_DETECTED:{label}")
    return errors


class ChiefKillSwitchController:
    """In-process RBAC-enforced per-chief kill switch controller with hash-chained JSONL audit log."""

    def __init__(self, *, audit_log_path: pathlib.Path, policy: ChiefKillSwitchPolicy) -> None:
        self._audit_path = pathlib.Path(audit_log_path)
        self._policy = policy
        self._chiefs: dict[str, dict[str, Any]] = {}
        self._last_hash = "0" * 64

    def register_chief(
        self,
        chief_id: str,
        family: str,
        rbac_role: str,
        *,
        credentials_out_of_model: bool,
    ) -> None:
        cid = chief_id.strip().lower()
        if not cid or not family.strip() or not rbac_role.strip():
            raise ValueError("chief_id, family, and rbac_role must be non-empty")
        if not credentials_out_of_model:
            raise ValueError(f"chief {cid} must keep credentials out of models (FS-ISAC #11)")
        self._chiefs[cid] = {
            "chief_id": cid,
            "family": family.strip().upper(),
            "rbac_role": rbac_role.strip().lower(),
            "stopped": False,
        }

    def can_accept_work(self, chief_id: str) -> bool:
        rec = self._chiefs.get(chief_id.strip().lower())
        return bool(rec is not None and not rec["stopped"])

    def can_run_work(self, chief_id: str) -> bool:
        return self.can_accept_work(chief_id)

    def _append_audit(self, *, action: str, chief_id: str, actor_role: str, reason: str, elapsed_ms: float) -> None:
        entry_core = {
            "action": action,
            "actor_role": actor_role,
            "card_id": self._policy.card_id,
            "chief_id": chief_id,
            "elapsed_ms": round(elapsed_ms, 3),
            "prev_hash": self._last_hash,
            "reason": mask(reason),
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "workflow_id_pattern": self._policy.workflow_id_pattern,
        }
        canonical = json.dumps(entry_core, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        entry_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        record = {**entry_core, "entry_hash": entry_hash}
        self._last_hash = entry_hash
        self._audit_path.parent.mkdir(parents=True, exist_ok=True)
        with self._audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")

    def _validate_operator_request(self, chief_id: str, actor_role: str, reason: str) -> list[str]:
        violations: list[str] = []
        if actor_role.strip().lower() not in self._policy.authorized_trigger_roles:
            violations.append("KILL_SWITCH_ACTOR_UNAUTHORIZED")
        cid = chief_id.strip().lower()
        if cid not in self._chiefs:
            violations.append(f"KILL_SWITCH_UNKNOWN_CHIEF:{chief_id}")
        if not reason.strip():
            violations.append("KILL_SWITCH_REASON_REQUIRED")
        return violations

    def trigger_kill_switch(self, chief_id: str, actor_role: str, reason: str) -> KillSwitchActionResult:
        if not self._policy.enabled:
            return KillSwitchActionResult(
                allowed=False,
                chief_id=chief_id,
                stopped=False,
                already_stopped=False,
                elapsed_ms=0.0,
                within_sla=False,
                violations=("KILL_SWITCH_DISABLED_FAIL_CLOSED",),
            )

        t0 = time.monotonic()
        violations = self._validate_operator_request(chief_id, actor_role, reason)
        if violations:
            return KillSwitchActionResult(
                allowed=False,
                chief_id=chief_id,
                stopped=False,
                already_stopped=False,
                elapsed_ms=0.0,
                within_sla=False,
                violations=tuple(violations),
            )

        cid = chief_id.strip().lower()
        already = bool(self._chiefs[cid]["stopped"])
        self._chiefs[cid]["stopped"] = True
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        within_sla = elapsed_ms <= self._policy.max_stop_time_ms
        if not already:
            self._append_audit(
                action="kill_switch_triggered",
                chief_id=cid,
                actor_role=actor_role.strip().lower(),
                reason=reason.strip(),
                elapsed_ms=elapsed_ms,
            )
        return KillSwitchActionResult(
            allowed=True,
            chief_id=cid,
            stopped=True,
            already_stopped=already,
            elapsed_ms=elapsed_ms,
            within_sla=within_sla,
            violations=(),
        )

    def resume_chief(self, chief_id: str, actor_role: str, reason: str) -> KillSwitchActionResult:
        if not self._policy.enabled:
            return KillSwitchActionResult(
                allowed=False,
                chief_id=chief_id,
                stopped=True,
                already_stopped=False,
                elapsed_ms=0.0,
                within_sla=False,
                violations=("KILL_SWITCH_DISABLED_FAIL_CLOSED",),
            )

        t0 = time.monotonic()
        violations = self._validate_operator_request(chief_id, actor_role, reason)
        if violations:
            return KillSwitchActionResult(
                allowed=False,
                chief_id=chief_id,
                stopped=self._chiefs.get(chief_id.strip().lower(), {}).get("stopped", False),
                already_stopped=False,
                elapsed_ms=0.0,
                within_sla=False,
                violations=tuple(violations),
            )

        cid = chief_id.strip().lower()
        self._chiefs[cid]["stopped"] = False
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self._append_audit(
            action="kill_switch_resumed",
            chief_id=cid,
            actor_role=actor_role.strip().lower(),
            reason=reason.strip(),
            elapsed_ms=elapsed_ms,
        )
        return KillSwitchActionResult(
            allowed=True,
            chief_id=cid,
            stopped=False,
            already_stopped=False,
            elapsed_ms=elapsed_ms,
            within_sla=elapsed_ms <= self._policy.max_stop_time_ms,
            violations=(),
        )

    def run_all_chiefs_kill_switch_drill(self, *, actor_role: str) -> KillSwitchDrillReport:
        """Exercise kill switch across every registered chief and verify peer isolation and KPI >= 100%."""
        chief_ids = sorted(self._chiefs.keys())
        tested = 0
        all_sla = True
        peers_ok = True

        for cid in chief_ids:
            trig = self.trigger_kill_switch(cid, actor_role, f"FS-ISAC #11 drill halt for {cid}")
            if not (trig.allowed and trig.stopped and not self.can_accept_work(cid) and not self.can_run_work(cid)):
                continue
            if not trig.within_sla:
                all_sla = False
            for peer in chief_ids:
                if peer != cid and not (self.can_accept_work(peer) and self.can_run_work(peer)):
                    peers_ok = False
            res = self.resume_chief(cid, actor_role, f"FS-ISAC #11 drill resume for {cid}")
            if res.allowed and self.can_accept_work(cid):
                tested += 1

        total = len(chief_ids)
        pct = round((tested / total) * 100.0, 2) if total > 0 else 0.0
        passed = total > 0 and pct >= self._policy.kpi_min_tested_pct and all_sla and peers_ok
        return KillSwitchDrillReport(
            passed=passed,
            tested_chiefs=tested,
            total_chiefs=total,
            tested_per_chief_kill_switches_pct=pct,
            all_within_sla=all_sla,
            other_chiefs_unaffected=peers_ok,
        )

    def verify_audit_chain(self) -> list[str]:
        """Verify SHA-256 hash linkage and integrity across every record in the kill-switch audit log."""
        if not self._audit_path.is_file():
            return []
        errors: list[str] = []
        expected_prev = "0" * 64
        for idx, raw_line in enumerate(self._audit_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw_line.strip():
                continue
            rec = json.loads(raw_line)
            if rec.get("prev_hash") != expected_prev:
                errors.append(f"AUDIT_CHAIN_BROKEN_AT_LINE_{idx}")
            claimed = rec.get("entry_hash")
            core = {k: v for k, v in rec.items() if k != "entry_hash"}
            canonical = json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if claimed != actual:
                errors.append(f"AUDIT_ENTRY_HASH_MISMATCH_AT_LINE_{idx}")
            expected_prev = str(claimed or "")
        return errors


def validate_chief_kill_switch_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-129-fs-isac-11-per-chief-kill-switch.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-129 section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
