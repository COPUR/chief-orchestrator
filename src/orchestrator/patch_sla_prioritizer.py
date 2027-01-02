"""[FS-ISAC #3] Compress patching: patch SLAs with EPSS and CISA KEV prioritization (PLT-131 / UC-PLT-07 / PLT-F09).

Replaces CVSS-only vulnerability ordering with a multi-signal patch SLA engine combining:
1. **CISA Known Exploited Vulnerabilities (KEV) catalog** (`P0_KEV`, default `48h` compressed SLA —
   always ranked ahead of non-KEV findings regardless of CVSS score).
2. **FIRST.org Exploit Prediction Scoring System (EPSS)** (`P1_HIGH_EPSS`, default `72h` compressed SLA
   when `epss >= epss_high_threshold` and `cvss >= 7.0` or `epss >= 0.75`, ranked ahead of low-EPSS
   CVSS-only critical findings).
3. **Numeric Patch SLAs & UTC Deadlines** across `P0_KEV` (`48h`), `P1_HIGH_EPSS` (`72h`),
   `P2_CRITICAL_CVSS` (`168h`), `P3_HIGH` (`336h`), `P4_MEDIUM` (`720h`), and `P5_LOW` (`2160h`).
4. **Idempotent Queue Ingestion, Runtime `cvedetector` Bridge, Hash-Chained Audit Ledger, and KPI Gate**
   enforcing `kev_findings_patched_within_sla_pct >= 100`.

Configuration is injected exclusively via `orchestrator.config.patch_sla_prioritization_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import pathlib
import re
from typing import Any, Iterable, Mapping

from .mask import mask

_CVE_ID_RE = re.compile(r"^CVE-\d{4}-\d{4,}$")
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_SEVERITY_DEFAULT_CVSS: dict[str, float] = {
    "critical": 9.5,
    "high": 7.8,
    "medium": 5.5,
    "low": 2.5,
    "unknown": 5.0,
}

_TIER_ORDER: dict[str, int] = {
    "P0_KEV": 0,
    "P1_HIGH_EPSS": 1,
    "P2_CRITICAL_CVSS": 2,
    "P3_HIGH": 3,
    "P4_MEDIUM": 4,
    "P5_LOW": 5,
}

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-131 traceability", re.compile(r"\bPLT-131\b")),
    ("FS-ISAC #3 control", re.compile(r"FS-ISAC #3")),
    ("UC-PLT-07 traceability", re.compile(r"\bUC-PLT-07\b")),
    ("PLT-FS-05 traceability", re.compile(r"\bPLT-FS-05\b")),
    ("PLT-F09 traceability", re.compile(r"\bPLT-F09\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/epss-kev-patch-sla/platform-security-resilience/mvp-1/patch-sla-prioritizer/v01/prioritize-patch-queue"
        ),
    ),
    ("EPSS scoring", re.compile(r"\bEPSS\b")),
    ("CISA KEV catalog", re.compile(r"CISA KEV")),
    ("compressed 48h KEV SLA", re.compile(r"48\s*h|48 hours", re.IGNORECASE)),
    ("KPI kev_findings_patched_within_sla_pct >= 100", re.compile(r"kev_findings_patched_within_sla_pct\s*>=\s*100")),
)


@dataclass(frozen=True)
class PatchSlaPolicy:
    enabled: bool
    card_id: str
    kev_sla_hours: int
    critical_epss_sla_hours: int
    critical_cvss_sla_hours: int
    high_sla_hours: int
    medium_sla_hours: int
    low_sla_hours: int
    epss_high_threshold: float
    epss_elevated_threshold: float
    kpi_min_kev_pct: float
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "PatchSlaPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            kev_sla_hours=int(cfg["kev_sla_hours"]),
            critical_epss_sla_hours=int(cfg["critical_epss_sla_hours"]),
            critical_cvss_sla_hours=int(cfg["critical_cvss_sla_hours"]),
            high_sla_hours=int(cfg["high_sla_hours"]),
            medium_sla_hours=int(cfg["medium_sla_hours"]),
            low_sla_hours=int(cfg["low_sla_hours"]),
            epss_high_threshold=float(cfg["epss_high_threshold"]),
            epss_elevated_threshold=float(cfg["epss_elevated_threshold"]),
            kpi_min_kev_pct=float(cfg["kpi_min_kev_pct"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class RankedPatchItem:
    cve_id: str
    repo: str
    component: str
    cvss: float
    epss: float
    in_kev: bool
    priority_tier: str
    sla_hours: int
    detected_at: str
    due_at: str
    patched_at: str | None = None
    pr_ref: str | None = None


@dataclass(frozen=True)
class IngestResult:
    accepted: bool
    ingested_count: int
    violations: tuple[str, ...]


@dataclass(frozen=True)
class PatchRecordResult:
    recorded: bool
    already_patched: bool
    within_sla: bool
    violations: tuple[str, ...]


@dataclass(frozen=True)
class PatchSlaKpiReport:
    kpi_met: bool
    kev_total: int
    kev_patched_within_sla: int
    kev_findings_patched_within_sla_pct: float
    total_findings: int
    breached_finding_ids: tuple[str, ...]


def _parse_utc(raw_ts: str) -> datetime:
    text = str(raw_ts or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_cisa_kev_catalog(raw_json: str) -> frozenset[str]:
    """Parse a CISA KEV JSON catalog payload fail-closed into a normalized set of CVE IDs."""
    payload = json.loads(raw_json)
    if not isinstance(payload, dict) or not isinstance(payload.get("vulnerabilities"), list):
        raise ValueError("PATCH_SLA_INVALID_KEV_CATALOG: expected CISA KEV 'vulnerabilities' list")
    cves: set[str] = set()
    for entry in payload["vulnerabilities"]:
        cve_id = str((entry or {}).get("cveID") or "").strip().upper()
        if not _CVE_ID_RE.match(cve_id):
            raise ValueError(f"PATCH_SLA_INVALID_CVE_ID:{cve_id}")
        cves.add(cve_id)
    return frozenset(cves)


def parse_epss_scores(raw_json: str) -> dict[str, float]:
    """Parse a FIRST.org EPSS JSON payload fail-closed into a CVE -> probability mapping."""
    payload = json.loads(raw_json)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("PATCH_SLA_INVALID_EPSS_FEED: expected FIRST.org EPSS 'data' list")
    scores: dict[str, float] = {}
    for row in payload["data"]:
        cve_id = str((row or {}).get("cve") or "").strip().upper()
        if not _CVE_ID_RE.match(cve_id):
            raise ValueError(f"PATCH_SLA_INVALID_CVE_ID:{cve_id}")
        score = float((row or {}).get("epss"))
        if math.isnan(score) or not (0.0 <= score <= 1.0):
            raise ValueError(f"PATCH_SLA_INVALID_EPSS_SCORE:{cve_id}={score}")
        scores[cve_id] = score
    return scores


def findings_from_cvedetector_items(
    items: Iterable[Mapping[str, Any]],
    *,
    repo: str,
    detected_at: str,
) -> list[dict[str, Any]]:
    """Map runtime `orchestrator.cvedetector.parse_cves` items into `PatchSlaPrioritizer` input dicts."""
    mapped: list[dict[str, Any]] = []
    for item in items:
        sev = str(item.get("severity") or "unknown").strip().lower()
        mapped.append(
            {
                "cve_id": str(item.get("id") or "").strip().upper(),
                "repo": repo,
                "component": str(item.get("product") or "").strip(),
                "cvss": float(item.get("cvss", _SEVERITY_DEFAULT_CVSS.get(sev, 5.0))),
                "epss": float(item.get("epss", 0.0)),
                "kev": bool(item.get("kev", False)),
                "detected_at": detected_at,
            }
        )
    return mapped


class PatchSlaPrioritizer:
    """Multi-signal CVE patch SLA engine ranking findings by CISA KEV, EPSS, and CVSS."""

    def __init__(
        self,
        *,
        policy: PatchSlaPolicy,
        audit_log_path: pathlib.Path,
        kev_catalog: Iterable[str] = (),
        epss_scores: Mapping[str, float] | None = None,
    ) -> None:
        self._policy = policy
        self._audit_path = pathlib.Path(audit_log_path)
        self._kev_catalog = frozenset(str(c).strip().upper() for c in kev_catalog)
        self._epss_scores = {str(k).strip().upper(): float(v) for k, v in (epss_scores or {}).items()}
        self._items: dict[tuple[str, str, str], RankedPatchItem] = {}
        self._last_hash = "0" * 64

    def _classify_tier_and_sla(self, *, in_kev: bool, cvss: float, epss: float) -> tuple[str, int]:
        if in_kev:
            return "P0_KEV", self._policy.kev_sla_hours
        if (epss >= self._policy.epss_high_threshold and cvss >= 7.0) or epss >= 0.75:
            return "P1_HIGH_EPSS", self._policy.critical_epss_sla_hours
        if cvss >= 9.0:
            return "P2_CRITICAL_CVSS", self._policy.critical_cvss_sla_hours
        if cvss >= 7.0 or epss >= self._policy.epss_elevated_threshold:
            return "P3_HIGH", self._policy.high_sla_hours
        if cvss >= 4.0:
            return "P4_MEDIUM", self._policy.medium_sla_hours
        return "P5_LOW", self._policy.low_sla_hours

    def _append_audit(self, *, action: str, detail: Mapping[str, Any]) -> None:
        entry_core = {
            "action": action,
            "card_id": self._policy.card_id,
            "detail": {k: mask(str(v)) if isinstance(v, str) else v for k, v in detail.items()},
            "prev_hash": self._last_hash,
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

    def ingest_findings(self, findings: Iterable[Mapping[str, Any]]) -> IngestResult:
        """Atomically validate, enrich with CISA KEV + EPSS, and assign compressed patch SLAs."""
        if not self._policy.enabled:
            return IngestResult(
                accepted=False,
                ingested_count=0,
                violations=("PATCH_SLA_DISABLED_FAIL_CLOSED",),
            )

        staged: list[tuple[tuple[str, str, str], RankedPatchItem]] = []
        violations: list[str] = []

        for raw in findings:
            cve_id = str(raw.get("cve_id") or "").strip().upper()
            repo = str(raw.get("repo") or "").strip()
            component = str(raw.get("component") or "").strip()
            if not _CVE_ID_RE.match(cve_id):
                violations.append(f"PATCH_SLA_INVALID_CVE_ID:{cve_id}")
                continue
            if not repo or not component:
                violations.append(f"PATCH_SLA_COMPONENT_REQUIRED:{cve_id}")
                continue

            try:
                cvss = float(raw.get("cvss"))
            except (TypeError, ValueError):
                cvss = -1.0
            if math.isnan(cvss) or not (0.0 <= cvss <= 10.0):
                violations.append(f"PATCH_SLA_INVALID_CVSS:{cve_id}={cvss}")
                continue

            try:
                raw_epss = float(raw.get("epss", 0.0))
            except (TypeError, ValueError):
                raw_epss = -1.0
            if math.isnan(raw_epss) or not (0.0 <= raw_epss <= 1.0):
                violations.append(f"PATCH_SLA_INVALID_EPSS:{cve_id}={raw_epss}")
                continue

            try:
                detected_dt = _parse_utc(str(raw.get("detected_at") or ""))
            except ValueError:
                violations.append(f"PATCH_SLA_INVALID_TIMESTAMP:{cve_id}")
                continue

            in_kev = bool(raw.get("kev", False)) or (cve_id in self._kev_catalog)
            feed_epss = self._epss_scores.get(cve_id, 0.0)
            effective_epss = round(max(raw_epss, feed_epss), 6)
            tier, sla_hours = self._classify_tier_and_sla(
                in_kev=in_kev,
                cvss=cvss,
                epss=effective_epss,
            )
            due_dt = detected_dt + timedelta(hours=sla_hours)
            key = (repo, component, cve_id)
            existing = self._items.get(key)
            if existing is not None:
                staged.append((key, existing))
            else:
                staged.append(
                    (
                        key,
                        RankedPatchItem(
                            cve_id=cve_id,
                            repo=repo,
                            component=component,
                            cvss=round(cvss, 2),
                            epss=effective_epss,
                            in_kev=in_kev,
                            priority_tier=tier,
                            sla_hours=sla_hours,
                            detected_at=detected_dt.isoformat(),
                            due_at=due_dt.isoformat(),
                        ),
                    )
                )

        if violations:
            return IngestResult(accepted=False, ingested_count=0, violations=tuple(violations))

        new_writes = 0
        for key, item in staged:
            if key not in self._items:
                self._items[key] = item
                new_writes += 1
                self._append_audit(
                    action="finding_ingested",
                    detail={
                        "cve_id": item.cve_id,
                        "repo": item.repo,
                        "component": item.component,
                        "in_kev": item.in_kev,
                        "epss": item.epss,
                        "cvss": item.cvss,
                        "priority_tier": item.priority_tier,
                        "sla_hours": item.sla_hours,
                        "due_at": item.due_at,
                    },
                )
        return IngestResult(accepted=True, ingested_count=new_writes, violations=())

    def rank_patch_queue(self) -> list[RankedPatchItem]:
        """Rank queued findings deterministically: CISA KEV first, then shortest SLA, EPSS, and CVSS."""
        return sorted(
            self._items.values(),
            key=lambda item: (
                not item.in_kev,
                _TIER_ORDER[item.priority_tier],
                item.sla_hours,
                -item.epss,
                -item.cvss,
                item.due_at,
                item.cve_id,
                item.repo,
                item.component,
            ),
        )

    def record_patch_applied(
        self,
        *,
        repo: str,
        component: str,
        cve_id: str,
        patched_at: str,
        pr_ref: str,
    ) -> PatchRecordResult:
        """Record remediation completion timestamp and evaluate SLA compliance idempotently."""
        key = (repo.strip(), component.strip(), cve_id.strip().upper())
        existing = self._items.get(key)
        if existing is None:
            return PatchRecordResult(
                recorded=False,
                already_patched=False,
                within_sla=False,
                violations=("PATCH_SLA_UNKNOWN_FINDING",),
            )

        patched_dt = _parse_utc(patched_at)
        detected_dt = _parse_utc(existing.detected_at)
        if patched_dt < detected_dt:
            return PatchRecordResult(
                recorded=False,
                already_patched=False,
                within_sla=False,
                violations=("PATCH_SLA_PATCH_BEFORE_DETECTION",),
            )

        due_dt = _parse_utc(existing.due_at)
        within_sla = patched_dt <= due_dt
        if existing.patched_at is not None:
            return PatchRecordResult(
                recorded=True,
                already_patched=True,
                within_sla=_parse_utc(existing.patched_at) <= due_dt,
                violations=(),
            )

        updated = RankedPatchItem(
            cve_id=existing.cve_id,
            repo=existing.repo,
            component=existing.component,
            cvss=existing.cvss,
            epss=existing.epss,
            in_kev=existing.in_kev,
            priority_tier=existing.priority_tier,
            sla_hours=existing.sla_hours,
            detected_at=existing.detected_at,
            due_at=existing.due_at,
            patched_at=patched_dt.isoformat(),
            pr_ref=pr_ref.strip(),
        )
        self._items[key] = updated
        self._append_audit(
            action="patch_applied",
            detail={
                "cve_id": updated.cve_id,
                "repo": updated.repo,
                "component": updated.component,
                "patched_at": updated.patched_at,
                "pr_ref": updated.pr_ref,
                "within_sla": within_sla,
            },
        )
        return PatchRecordResult(
            recorded=True,
            already_patched=False,
            within_sla=within_sla,
            violations=(),
        )

    def evaluate_patch_sla_kpis(self, *, as_of: str) -> PatchSlaKpiReport:
        """Compute `kev_findings_patched_within_sla_pct` and identify any SLA breaches."""
        now_dt = _parse_utc(as_of)
        kev_total = 0
        kev_ok = 0
        breached: list[str] = []

        for item in self.rank_patch_queue():
            due_dt = _parse_utc(item.due_at)
            if item.patched_at is not None:
                item_ok = _parse_utc(item.patched_at) <= due_dt
                if not item_ok:
                    breached.append(item.cve_id)
            else:
                item_ok = False
                if now_dt > due_dt:
                    breached.append(item.cve_id)

            if item.in_kev:
                kev_total += 1
                if item_ok:
                    kev_ok += 1

        kev_pct = 100.0 if kev_total == 0 else round((kev_ok / kev_total) * 100.0, 2)
        kpi_met = kev_pct >= self._policy.kpi_min_kev_pct and len(breached) == 0
        return PatchSlaKpiReport(
            kpi_met=kpi_met,
            kev_total=kev_total,
            kev_patched_within_sla=kev_ok,
            kev_findings_patched_within_sla_pct=kev_pct,
            total_findings=len(self._items),
            breached_finding_ids=tuple(breached),
        )

    def verify_audit_chain(self) -> list[str]:
        """Verify SHA-256 hash linkage across every record in the patch-SLA JSONL audit ledger."""
        if not self._audit_path.is_file():
            return []
        errors: list[str] = []
        expected_prev = "0" * 64
        for idx, raw_line in enumerate(self._audit_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw_line.strip():
                continue
            rec = json.loads(raw_line)
            if rec.get("prev_hash") != expected_prev:
                errors.append(f"PATCH_SLA_AUDIT_CHAIN_BROKEN_AT_LINE_{idx}")
            claimed = rec.get("entry_hash")
            core = {k: v for k, v in rec.items() if k != "entry_hash"}
            canonical = json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if claimed != actual:
                errors.append(f"PATCH_SLA_AUDIT_HASH_MISMATCH_AT_LINE_{idx}")
            expected_prev = str(claimed or "")
        return errors


def validate_patch_sla_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-131-fs-isac-3-epss-kev-patch-sla.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-131 section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
