"""[FS-ISAC #6] End-of-life: EOL tracking of runtimes, frameworks, and components (PLT-132 / UC-PLT-08 / PLT-F10).

Evaluates runtimes, frameworks, and third-party components in the software inventory against
published end-of-life (EOL) catalogs:
1. **Published EOL Catalog Matching**: Normalizes component versions (`3.12.7`, `17.0.13`, `^3.5.13`)
   against published release cycles (`major.minor` then `major`) and extracts published ISO `YYYY-MM-DD`
   EOL dates fail-closed.
2. **KPI Gate (`components_with_known_eol_date_pct >= 100`)**: Fails closed whenever any inventoried
   runtime, framework, or component lacks a published EOL date (`EOL_UNKNOWN_EOL_DATE`), blocking
   partial card creation.
3. **Past-EOL & Warning-Window Flagging**: Flags every component with `eol_date < as_of_date`
   (`PAST_EOL`) or `0 <= (eol_date - as_of_date).days <= warning_window_days` (`WARNING_WINDOW`)
   with its published EOL date and remaining days.
4. **Idempotent Kaneo Card Creation & Hash-Chained Audit Ledger**: Opens one remediation Kaneo card
   per flagged `(repo, category, product, matched_cycle, eol_date)` via `orchestrator.kaneo_assign.KaneoClient`
   (or plans in `dry_run`), deduplicated through a persistent ledger and audited via SHA-256 hash chaining.

Configuration is injected exclusively via `orchestrator.config.eol_tracking_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import json
import os
import pathlib
import re
from typing import Any, Iterable, Mapping

from . import kaneo_assign
from .mask import mask

_ALLOWED_CATEGORIES = frozenset({"runtime", "framework", "component"})
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VERSION_CLEAN_RE = re.compile(r"^[vV=^~<>\s]*(\d+(?:\.\d+){0,3})")
_FROM_LINE_RE = re.compile(r"(?im)^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)")
_GO_VERSION_RE = re.compile(r"(?m)^\s*go\s+(\d+\.\d+(?:\.\d+)?)\s*$")
_GRADLE_JAVA_RE = re.compile(r"JavaLanguageVersion\.of\((\d+)\)")
_SPRING_BOOT_PLUGIN_RE = re.compile(
    r'org\.springframework\.boot["\']\)\s+version\s+["\'](\d+\.\d+(?:\.\d+)?)["\']'
)
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-132 traceability", re.compile(r"\bPLT-132\b")),
    ("FS-ISAC #6 control", re.compile(r"FS-ISAC #6")),
    ("UC-PLT-08 traceability", re.compile(r"\bUC-PLT-08\b")),
    ("PLT-FS-05 traceability", re.compile(r"\bPLT-FS-05\b")),
    ("PLT-F10 traceability", re.compile(r"\bPLT-F10\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/eol-tracking/platform-security-resilience/mvp-1/eol-tracker/v01/evaluate-component-eol"
        ),
    ),
    ("warning window flagging", re.compile(r"warning window", re.IGNORECASE)),
    ("Kaneo card creation", re.compile(r"Kaneo card", re.IGNORECASE)),
    (
        "KPI components_with_known_eol_date_pct >= 100",
        re.compile(r"components_with_known_eol_date_pct\s*>=\s*100"),
    ),
)


@dataclass(frozen=True)
class EolTrackingPolicy:
    enabled: bool
    card_id: str
    warning_window_days: int
    kpi_min_known_eol_pct: float
    default_kaneo_project: str
    dry_run: bool
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "EolTrackingPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            warning_window_days=int(cfg["warning_window_days"]),
            kpi_min_known_eol_pct=float(cfg["kpi_min_known_eol_pct"]),
            default_kaneo_project=str(cfg["default_kaneo_project"]).upper(),
            dry_run=bool(cfg["dry_run"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class EolCycleRecord:
    product: str
    cycle: str
    eol_date: str
    lts: bool = False
    latest_version: str = ""


@dataclass(frozen=True)
class ComponentEolEvaluation:
    repo: str
    family: str
    category: str
    product: str
    version: str
    matched_cycle: str | None
    eol_date: str | None
    days_until_eol: int | None
    status: str
    flagged: bool


@dataclass(frozen=True)
class OpenedEolCard:
    idempotency_key: str
    repo: str
    family: str
    product: str
    version: str
    matched_cycle: str
    eol_date: str
    status: str
    card_key: str
    task_id: str
    created: bool
    duplicate: bool


@dataclass(frozen=True)
class EolKpiReport:
    kpi_met: bool
    total_components: int
    known_eol_components: int
    components_with_known_eol_date_pct: float
    past_eol_count: int
    warning_window_count: int
    flagged_count: int


@dataclass(frozen=True)
class EolRunReport:
    accepted: bool
    evaluations: tuple[ComponentEolEvaluation, ...]
    opened_cards: tuple[OpenedEolCard, ...]
    kpi: EolKpiReport
    violations: tuple[str, ...]


def _parse_iso_date(raw_date: Any) -> date:
    if isinstance(raw_date, bool) or not isinstance(raw_date, str):
        raise ValueError(f"expected YYYY-MM-DD date string, got {raw_date!r}")
    text = raw_date.strip()
    if not _ISO_DATE_RE.match(text):
        raise ValueError(f"invalid ISO date (expected YYYY-MM-DD): {text!r}")
    return date.fromisoformat(text)


def _normalize_version_candidates(raw_version: str) -> tuple[str, tuple[str, ...]]:
    cleaned = str(raw_version or "").strip()
    m = _VERSION_CLEAN_RE.match(cleaned)
    if not m:
        raise ValueError(f"invalid semantic version: {raw_version!r}")
    core = m.group(1)
    parts = core.split(".")
    candidates: list[str] = []
    if len(parts) >= 3:
        candidates.append(".".join(parts[:3]))
    if len(parts) >= 2:
        candidates.append(".".join(parts[:2]))
    candidates.append(parts[0])
    dedup = tuple(dict.fromkeys(candidates))
    return core, dedup


def parse_eol_catalog_json(raw_json: str) -> dict[str, dict[str, EolCycleRecord]]:
    """Parse a published EOL catalog JSON snapshot fail-closed into product -> cycle -> EolCycleRecord."""
    payload = json.loads(raw_json)
    if not isinstance(payload, dict) or not isinstance(payload.get("products"), dict):
        raise ValueError("EOL_INVALID_CATALOG: expected top-level 'products' mapping")

    catalog: dict[str, dict[str, EolCycleRecord]] = {}
    for raw_prod, raw_cycles in payload["products"].items():
        product = str(raw_prod or "").strip().lower()
        if not product or not isinstance(raw_cycles, list) or not raw_cycles:
            raise ValueError(f"EOL_INVALID_CATALOG_PRODUCT:{raw_prod!r}")
        cycle_map: dict[str, EolCycleRecord] = {}
        for entry in raw_cycles:
            if not isinstance(entry, dict):
                raise ValueError(f"EOL_INVALID_CATALOG_ENTRY:{product}")
            cycle = str(entry.get("cycle") or "").strip()
            if not cycle:
                raise ValueError(f"EOL_INVALID_CATALOG_CYCLE:{product}")
            eol_dt = _parse_iso_date(entry.get("eol"))
            cycle_map[cycle] = EolCycleRecord(
                product=product,
                cycle=cycle,
                eol_date=eol_dt.isoformat(),
                lts=bool(entry.get("lts", False)),
                latest_version=str(entry.get("latest") or ""),
            )
        catalog[product] = cycle_map
    return catalog


def extract_inventory_from_repo_manifests(
    *,
    repo: str,
    family: str,
    dockerfile_text: str = "",
    go_mod_text: str = "",
    gradle_text: str = "",
    package_json_text: str = "",
    python_version_text: str = "",
) -> list[dict[str, str]]:
    """Extract runtime, framework, and component versions deterministically from repository manifests."""
    seen: set[tuple[str, str, str]] = set()
    items: list[dict[str, str]] = []

    def _add(category: str, product: str, raw_ver: str) -> None:
        core, _ = _normalize_version_candidates(raw_ver)
        key = (category, product, core)
        if key not in seen:
            seen.add(key)
            items.append(
                {
                    "repo": repo.strip(),
                    "family": family.strip().upper(),
                    "category": category,
                    "product": product,
                    "version": core,
                }
            )

    for fm in _FROM_LINE_RE.finditer(dockerfile_text or ""):
        image_ref = fm.group(1).strip().split("@", 1)[0]
        if ":" not in image_ref:
            continue
        img_name, tag = image_ref.rsplit(":", 1)
        short_img = img_name.rsplit("/", 1)[-1].lower()
        ver_match = _VERSION_CLEAN_RE.match(tag)
        if not ver_match:
            continue
        if "temurin" in short_img or short_img in ("openjdk", "java"):
            _add("runtime", "java", ver_match.group(1))
        elif short_img in ("postgres", "postgresql"):
            _add("component", "postgresql", ver_match.group(1))
        elif short_img == "python":
            _add("runtime", "python", ver_match.group(1))
        elif short_img in ("node", "nodejs"):
            _add("runtime", "nodejs", ver_match.group(1))

    gom = _GO_VERSION_RE.search(go_mod_text or "")
    if gom:
        _add("runtime", "go", gom.group(1))

    gjm = _GRADLE_JAVA_RE.search(gradle_text or "")
    if gjm:
        _add("runtime", "java", gjm.group(1))
    sbm = _SPRING_BOOT_PLUGIN_RE.search(gradle_text or "")
    if sbm:
        _add("framework", "spring-boot", sbm.group(1))

    if (package_json_text or "").strip():
        pkg = json.loads(package_json_text)
        engines = pkg.get("engines") or {}
        if engines.get("node"):
            _add("runtime", "nodejs", str(engines["node"]))
        deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
        if deps.get("vue"):
            _add("framework", "vue", str(deps["vue"]))

    if (python_version_text or "").strip():
        _add("runtime", "python", python_version_text.strip())

    return items


def _empty_kpi() -> EolKpiReport:
    return EolKpiReport(
        kpi_met=False,
        total_components=0,
        known_eol_components=0,
        components_with_known_eol_date_pct=0.0,
        past_eol_count=0,
        warning_window_count=0,
        flagged_count=0,
    )


class EolTracker:
    """[FS-ISAC #6] End-of-life tracking engine with KPI enforcement and idempotent Kaneo card creation."""

    def __init__(
        self,
        *,
        policy: EolTrackingPolicy,
        catalog: Mapping[str, Mapping[str, EolCycleRecord]],
        ledger_path: pathlib.Path,
        audit_log_path: pathlib.Path,
    ) -> None:
        self._policy = policy
        self._catalog = {
            str(prod).lower(): dict(cycles) for prod, cycles in catalog.items()
        }
        self._ledger_path = pathlib.Path(ledger_path)
        self._audit_path = pathlib.Path(audit_log_path)
        self._last_hash = self._recover_last_hash()

    def _recover_last_hash(self) -> str:
        if not self._audit_path.is_file():
            return "0" * 64
        lines = [ln for ln in self._audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not lines:
            return "0" * 64
        return str(json.loads(lines[-1]).get("entry_hash") or ("0" * 64))

    def _load_ledger(self) -> dict[str, dict[str, Any]]:
        if not self._ledger_path.is_file():
            return {}
        return dict(json.loads(self._ledger_path.read_text(encoding="utf-8")))

    def _save_ledger(self, data: Mapping[str, Mapping[str, Any]]) -> None:
        self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._ledger_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self._ledger_path)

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

    @staticmethod
    def _idempotency_key(*, repo: str, category: str, product: str, cycle: str, eol_date: str) -> str:
        raw = f"{repo}|{category}|{product}|{cycle}|{eol_date}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def evaluate_and_open_cards(
        self,
        *,
        inventory: Iterable[Mapping[str, Any]],
        as_of_date: str,
        kaneo_client: kaneo_assign.KaneoClient,
    ) -> EolRunReport:
        """Atomically check every inventoried component against published EOL dates and open Kaneo cards."""
        if not self._policy.enabled:
            return EolRunReport(
                accepted=False,
                evaluations=(),
                opened_cards=(),
                kpi=_empty_kpi(),
                violations=("EOL_TRACKING_DISABLED_FAIL_CLOSED",),
            )

        try:
            eval_dt = _parse_iso_date(as_of_date)
        except ValueError:
            return EolRunReport(
                accepted=False,
                evaluations=(),
                opened_cards=(),
                kpi=_empty_kpi(),
                violations=("EOL_INVALID_EVALUATION_DATE",),
            )

        raw_list = list(inventory)
        if not raw_list:
            return EolRunReport(
                accepted=False,
                evaluations=(),
                opened_cards=(),
                kpi=_empty_kpi(),
                violations=("EOL_EMPTY_INVENTORY",),
            )

        structural_violations: list[str] = []
        normalized_rows: list[tuple[str, str, str, str, str, tuple[str, ...]]] = []

        for idx, raw in enumerate(raw_list):
            repo = str(raw.get("repo") or "").strip()
            family = str(raw.get("family") or self._policy.default_kaneo_project).strip().upper()
            category = str(raw.get("category") or "").strip().lower()
            product = str(raw.get("product") or "").strip().lower()
            raw_ver = str(raw.get("version") or "").strip()

            if not repo or not product or not raw_ver:
                structural_violations.append(f"EOL_INVALID_COMPONENT:index={idx}")
                continue
            if category not in _ALLOWED_CATEGORIES:
                structural_violations.append(f"EOL_INVALID_CATEGORY:{product}={category}")
                continue
            try:
                core_ver, candidates = _normalize_version_candidates(raw_ver)
            except ValueError:
                structural_violations.append(f"EOL_INVALID_VERSION:{product}={raw_ver}")
                continue
            try:
                kaneo_client.project_id(family)
            except kaneo_assign.ProjectRefused:
                structural_violations.append(f"EOL_UNCONFIGURED_KANEO_PROJECT:{family}")
                continue

            normalized_rows.append((repo, family, category, product, core_ver, candidates))

        if structural_violations:
            return EolRunReport(
                accepted=False,
                evaluations=(),
                opened_cards=(),
                kpi=_empty_kpi(),
                violations=tuple(structural_violations),
            )

        evaluations: list[ComponentEolEvaluation] = []
        unknown_violations: list[str] = []
        known_count = 0
        past_eol_count = 0
        warning_count = 0

        for repo, family, category, product, core_ver, candidates in normalized_rows:
            prod_cycles = self._catalog.get(product) or {}
            matched_rec: EolCycleRecord | None = None
            for cand in candidates:
                if cand in prod_cycles:
                    matched_rec = prod_cycles[cand]
                    break

            if matched_rec is None:
                unknown_violations.append(f"EOL_UNKNOWN_EOL_DATE:{repo}:{product}@{core_ver}")
                evaluations.append(
                    ComponentEolEvaluation(
                        repo=repo,
                        family=family,
                        category=category,
                        product=product,
                        version=core_ver,
                        matched_cycle=None,
                        eol_date=None,
                        days_until_eol=None,
                        status="UNKNOWN_EOL",
                        flagged=False,
                    )
                )
                continue

            known_count += 1
            eol_dt = _parse_iso_date(matched_rec.eol_date)
            days_left = (eol_dt - eval_dt).days
            if days_left < 0:
                status = "PAST_EOL"
                flagged = True
                past_eol_count += 1
            elif days_left <= self._policy.warning_window_days:
                status = "WARNING_WINDOW"
                flagged = True
                warning_count += 1
            else:
                status = "ACTIVE"
                flagged = False

            evaluations.append(
                ComponentEolEvaluation(
                    repo=repo,
                    family=family,
                    category=category,
                    product=product,
                    version=core_ver,
                    matched_cycle=matched_rec.cycle,
                    eol_date=matched_rec.eol_date,
                    days_until_eol=days_left,
                    status=status,
                    flagged=flagged,
                )
            )

        total = len(evaluations)
        known_pct = round((known_count / total) * 100.0, 2)
        kpi_met = known_pct >= self._policy.kpi_min_known_eol_pct and len(unknown_violations) == 0
        kpi = EolKpiReport(
            kpi_met=kpi_met,
            total_components=total,
            known_eol_components=known_count,
            components_with_known_eol_date_pct=known_pct,
            past_eol_count=past_eol_count,
            warning_window_count=warning_count,
            flagged_count=past_eol_count + warning_count,
        )

        if not kpi_met:
            return EolRunReport(
                accepted=False,
                evaluations=tuple(evaluations),
                opened_cards=(),
                kpi=kpi,
                violations=tuple(unknown_violations),
            )

        ledger = self._load_ledger()
        ledger_dirty = False
        opened_cards: list[OpenedEolCard] = []

        for ev in evaluations:
            if not ev.flagged:
                continue
            assert ev.matched_cycle is not None and ev.eol_date is not None
            idem_key = self._idempotency_key(
                repo=ev.repo,
                category=ev.category,
                product=ev.product,
                cycle=ev.matched_cycle,
                eol_date=ev.eol_date,
            )
            existing = ledger.get(idem_key)
            if existing is not None:
                opened_cards.append(
                    OpenedEolCard(
                        idempotency_key=idem_key,
                        repo=ev.repo,
                        family=ev.family,
                        product=ev.product,
                        version=ev.version,
                        matched_cycle=ev.matched_cycle,
                        eol_date=ev.eol_date,
                        status=ev.status,
                        card_key=str(existing["card_key"]),
                        task_id=str(existing["task_id"]),
                        created=False,
                        duplicate=True,
                    )
                )
                continue

            title = (
                f"[FS-ISAC #6][EOL] Upgrade {ev.product} {ev.version} in {ev.repo} "
                f"({ev.status}, EOL {ev.eol_date})"
            )
            description = (
                f"Control: FS-ISAC #6 End-of-Life Tracking ({self._policy.card_id} / UC-PLT-08 / PLT-F10)\n"
                f"Repository: {ev.repo}\n"
                f"Category: {ev.category}\n"
                f"Component: {ev.product} {ev.version} (cycle {ev.matched_cycle})\n"
                f"EOL Status: {ev.status}\n"
                f"EOL Date: {ev.eol_date}\n"
                f"Days Until EOL: {ev.days_until_eol}\n"
                f"Idempotency Key: {idem_key}\n"
            )
            try:
                created_resp = kaneo_client.create_task(
                    ev.family,
                    title,
                    description,
                    dry_run=self._policy.dry_run,
                )
            except (kaneo_assign.OperationRefused, kaneo_assign.ProjectRefused, RuntimeError) as exc:
                return EolRunReport(
                    accepted=False,
                    evaluations=tuple(evaluations),
                    opened_cards=(),
                    kpi=kpi,
                    violations=(f"EOL_KANEO_CARD_CREATION_FAILED:{mask(str(exc))}",),
                )

            res_kind = created_resp.get("result")
            if res_kind not in ("created", "planned"):
                return EolRunReport(
                    accepted=False,
                    evaluations=tuple(evaluations),
                    opened_cards=(),
                    kpi=kpi,
                    violations=(f"EOL_KANEO_CARD_CREATION_FAILED:{res_kind}",),
                )

            card_key = str(created_resp.get("card") or f"{ev.family}-DRYRUN")
            task_id = str(created_resp.get("task_id") or f"dryrun-{idem_key}")

            if not self._policy.dry_run:
                ledger[idem_key] = {
                    "card_key": card_key,
                    "task_id": task_id,
                    "repo": ev.repo,
                    "family": ev.family,
                    "category": ev.category,
                    "product": ev.product,
                    "version": ev.version,
                    "matched_cycle": ev.matched_cycle,
                    "eol_date": ev.eol_date,
                    "status": ev.status,
                }
                ledger_dirty = True

            opened_cards.append(
                OpenedEolCard(
                    idempotency_key=idem_key,
                    repo=ev.repo,
                    family=ev.family,
                    product=ev.product,
                    version=ev.version,
                    matched_cycle=ev.matched_cycle,
                    eol_date=ev.eol_date,
                    status=ev.status,
                    card_key=card_key,
                    task_id=task_id,
                    created=(res_kind == "created"),
                    duplicate=False,
                )
            )
            self._append_audit(
                action="eol_card_opened" if res_kind == "created" else "eol_card_planned",
                detail={
                    "repo": ev.repo,
                    "family": ev.family,
                    "category": ev.category,
                    "product": ev.product,
                    "version": ev.version,
                    "matched_cycle": ev.matched_cycle,
                    "eol_date": ev.eol_date,
                    "status": ev.status,
                    "card_key": card_key,
                    "idempotency_key": idem_key,
                },
            )

        if ledger_dirty:
            self._save_ledger(ledger)

        self._append_audit(
            action="eol_check_completed",
            detail={
                "as_of_date": eval_dt.isoformat(),
                "total_components": kpi.total_components,
                "known_eol_components": kpi.known_eol_components,
                "components_with_known_eol_date_pct": kpi.components_with_known_eol_date_pct,
                "flagged_count": kpi.flagged_count,
            },
        )

        return EolRunReport(
            accepted=True,
            evaluations=tuple(evaluations),
            opened_cards=tuple(opened_cards),
            kpi=kpi,
            violations=(),
        )

    def verify_audit_chain(self) -> list[str]:
        """Verify SHA-256 hash linkage across every record in the EOL tracking JSONL audit ledger."""
        if not self._audit_path.is_file():
            return []
        errors: list[str] = []
        expected_prev = "0" * 64
        for idx, raw_line in enumerate(self._audit_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw_line.strip():
                continue
            rec = json.loads(raw_line)
            if rec.get("prev_hash") != expected_prev:
                errors.append(f"EOL_AUDIT_CHAIN_BROKEN_AT_LINE_{idx}")
            claimed = rec.get("entry_hash")
            core = {k: v for k, v in rec.items() if k != "entry_hash"}
            canonical = json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if claimed != actual:
                errors.append(f"EOL_AUDIT_HASH_MISMATCH_AT_LINE_{idx}")
            expected_prev = str(claimed or "")
        return errors


def validate_eol_tracking_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-132-fs-isac-6-eol-tracking.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-132 section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
