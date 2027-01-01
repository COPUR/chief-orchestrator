"""Immutable 20-repository / 96-commit inventory of legacy unreviewed main-branch commits (PLT-67 / UC-PLT-42 / PLT-F50).

Implements the 2026-12-03 product-owner decision across all 20 EV PnC repositories:
1. Future unreviewed (PR-less) direct pushes to `main` are strictly forbidden.
2. Historical PR-less commits (`96` commits across `20` repositories scanned read-only on `2026-12-03`)
   are NEVER deleted or rewritten (`delete_commit` / `force_push_rewrite` always fail closed);
   any revert requires a separate `Accepted` `DEC-<n>` decision by `product-owner`.
3. Every commit entry carries `repository`, `sha` (40-char lowercase hex), `short_sha` (7-char),
   `committed_at_utc3`, `author_role` (`owner`), `subject`, `url`, and `verification` (`verified`
   or explicit `doğrulanamadı` if incomplete/suspect).
4. `PLT-67` maintains the verified inventory and records decision notes without closing `DEC-41`
   (closing `DEC` cards belongs exclusively to `product-owner`).

Configuration is injected exclusively from `orchestrator.config.legacy_prless_inventory_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import pathlib
import re
from typing import Any, Mapping, Sequence

EXPECTED_REPO_BASELINES: dict[str, tuple[int, str]] = {
    "COPUR/EV_PNC_docs": (7, "1529ef3"),
    "COPUR/EV_PNC_infra": (6, "8d2b54e"),
    "COPUR/EV_PNC_infra-modules": (5, "f00e29f"),
    "COPUR/EV_PNC_simulator": (4, "9c46fb9"),
    "COPUR/EV_PNC_ocpi-model": (6, "4877a05"),
    "COPUR/EV_PNC_ocpi-emsp": (5, "c96f957"),
    "COPUR/EV_PNC_hub-contracts": (4, "c0c42d9"),
    "COPUR/EV_PNC_hub-gateway": (4, "c834fce"),
    "COPUR/EV_PnC_Consent_contracts": (9, "de3297d"),
    "COPUR/EV_PnC_Consent_registry": (5, "5d32cfd"),
    "COPUR/EV_PnC_Consent_decision": (6, "fef9bf6"),
    "COPUR/EV_PnC_Consent_docs": (6, "9e53d08"),
    "COPUR/EV_PnC_Consent_testkit": (4, "66ffb59"),
    "COPUR/EV_PnC_Consent_infra": (5, "9eb3fba"),
    "COPUR/EV_PNC_telemetry": (4, "98e3770"),
    "COPUR/EV_PNC_pilot-analytics": (4, "ce31fe3"),
    "COPUR/EV_PNC_planner": (3, "a9d5b9b"),
    "COPUR/EV_PNC_payments": (3, "1194bd0"),
    "COPUR/EV_PNC_invoicing": (3, "b6bb6d1"),
    "COPUR/EV_PNC_loyalty": (3, "1ec7d58"),
}

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_COMMIT_URL_RE = re.compile(r"^https://github\.com/COPUR/[A-Za-z0-9_.-]+/commit/[0-9a-f]{40}$")
_DEC_RE = re.compile(r"^DEC-[1-9][0-9]*$")
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-67 traceability", re.compile(r"\bPLT-67\b")),
    ("UC-PLT-42 traceability", re.compile(r"\bUC-PLT-42\b")),
    ("PLT-F50 traceability", re.compile(r"\bPLT-F50\b")),
    ("DEC-41 reference", re.compile(r"\bDEC-41\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/legacy-commit-inventory/repo-ci-guardrails/mvp-1/unreviewed-main-commits/v01/inventory-legacy-commits"
        ),
    ),
    ("total 96 commits", re.compile(r"\b96\b")),
    ("non-deletion rule", re.compile(r"silinmez|never deleted", re.IGNORECASE)),
    ("doğrulanamadı fallback rule", re.compile(r"doğrulanamadı")),
)


@dataclass(frozen=True)
class PrlessInventoryPolicy:
    enabled: bool
    card_id: str
    dec_card_id: str
    expected_repo_count: int
    expected_commit_count: int
    preserve_history: bool
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "PrlessInventoryPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            dec_card_id=str(cfg["dec_card_id"]),
            expected_repo_count=int(cfg["expected_repo_count"]),
            expected_commit_count=int(cfg["expected_commit_count"]),
            preserve_history=bool(cfg["preserve_history"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class InventoryValidationVerdict:
    valid: bool
    repo_count: int
    commit_count: int
    unverified_count: int
    errors: tuple[str, ...]


@dataclass(frozen=True)
class HistoryActionVerdict:
    allowed: bool
    violations: tuple[str, ...]


def load_canonical_inventory(path: pathlib.Path) -> list[dict[str, Any]]:
    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    return list(data.get("commits") or [])


def validate_inventory(
    records: Sequence[Mapping[str, Any]],
    policy: PrlessInventoryPolicy,
    *,
    allow_unverified: bool = False,
) -> InventoryValidationVerdict:
    """Validate all 96 commit entries across the 20 EV PnC repositories."""
    errors: list[str] = []
    if not policy.enabled:
        return InventoryValidationVerdict(
            valid=False,
            repo_count=0,
            commit_count=len(records),
            unverified_count=0,
            errors=("PRLESS_INV_DISABLED_FAIL_CLOSED",),
        )

    if len(records) != policy.expected_commit_count:
        errors.append(
            f"total commit count mismatch: got {len(records)}, expected {policy.expected_commit_count}"
        )

    by_repo: dict[str, list[Mapping[str, Any]]] = {}
    seen_shas: set[tuple[str, str]] = set()
    unverified_count = 0

    for idx, rec in enumerate(records):
        repo = str(rec.get("repository") or "").strip()
        sha = str(rec.get("sha") or "").strip().lower()
        short_sha = str(rec.get("short_sha") or "").strip().lower()
        ts = str(rec.get("committed_at_utc3") or "").strip()
        author = str(rec.get("author_role") or "").strip()
        subject = str(rec.get("subject") or "").strip()
        url = str(rec.get("url") or "").strip()
        verif = str(rec.get("verification") or "").strip()

        by_repo.setdefault(repo, []).append(rec)

        if verif == "doğrulanamadı":
            unverified_count += 1
            if not allow_unverified:
                errors.append(f"row {idx}: unverified row marked doğrulanamadı where full verified set required")
            continue

        if verif != "verified":
            errors.append(f"row {idx}: missing or invalid verification state (must be verified or doğrulanamadı)")
            continue

        if not _HEX40_RE.fullmatch(sha) or short_sha != sha[:7]:
            errors.append(
                f"row {idx} ({repo}): invalid 40-char SHA or short_sha without doğrulanamadı marker"
            )
        if not _COMMIT_URL_RE.fullmatch(url) or not url.endswith(f"/{sha}"):
            errors.append(f"row {idx} ({repo}): invalid GitHub commit URL {url!r}")
        if not ts.endswith("UTC+3") or author != "owner" or not subject:
            errors.append(f"row {idx} ({repo}): missing UTC+3 timestamp, anonymized owner role, or subject")
        if (repo, sha) in seen_shas:
            errors.append(f"row {idx} ({repo}): duplicate commit SHA {sha}")
        seen_shas.add((repo, sha))

    if len(by_repo) != policy.expected_repo_count:
        errors.append(
            f"repository count mismatch: got {len(by_repo)}, expected {policy.expected_repo_count}"
        )

    for expected_repo, (exp_cnt, exp_latest) in EXPECTED_REPO_BASELINES.items():
        repo_rows = by_repo.get(expected_repo) or []
        if len(repo_rows) != exp_cnt:
            errors.append(
                f"{expected_repo}: commit count {len(repo_rows)} != expected {exp_cnt}"
            )
        elif str(repo_rows[0].get("verification") or "") == "verified":
            if not str(repo_rows[0].get("short_sha") or "").startswith(exp_latest):
                errors.append(
                    f"{expected_repo}: latest short_sha {repo_rows[0].get('short_sha')!r} != expected {exp_latest!r}"
                )

    return InventoryValidationVerdict(
        valid=len(errors) == 0,
        repo_count=len(by_repo),
        commit_count=len(records),
        unverified_count=unverified_count,
        errors=tuple(errors),
    )


def evaluate_history_action(
    *,
    action: str,
    actor_role: str,
    close_dec_card: bool,
    policy: PrlessInventoryPolicy,
    separate_revert_dec_card: str = "",
    separate_revert_dec_status: str = "Proposed",
) -> HistoryActionVerdict:
    """Enforce non-deletion, separate PO DEC for revert, and PO-only DEC closure."""
    if not policy.enabled:
        return HistoryActionVerdict(allowed=False, violations=("PRLESS_INV_DISABLED_FAIL_CLOSED",))

    violations: list[str] = []
    act = action.strip().lower()
    role = actor_role.strip().lower()

    if close_dec_card and role != "product-owner":
        violations.append("PRLESS_INV_ONLY_PO_CAN_CLOSE_DEC")

    if act in ("delete_commit", "force_push_rewrite"):
        violations.append("PRLESS_INV_HISTORY_DELETION_FORBIDDEN")
    elif act == "revert_via_pr":
        if not (
            _DEC_RE.fullmatch(separate_revert_dec_card.strip().upper())
            and separate_revert_dec_status.strip().lower() == "accepted"
        ):
            violations.append("PRLESS_INV_REVERT_REQUIRES_SEPARATE_PO_DEC")
    elif act == "record_inventory_note":
        pass
    else:
        violations.append("PRLESS_INV_UNKNOWN_ACTION")

    return HistoryActionVerdict(allowed=len(violations) == 0, violations=tuple(violations))


def render_inventory_digest(records: Sequence[Mapping[str, Any]], policy: PrlessInventoryPolicy) -> str:
    """Deterministically render a per-repository summary of the 96 inventoried commits."""
    counts: dict[str, int] = {}
    latest: dict[str, str] = {}
    for rec in records:
        short_repo = str(rec.get("repository") or "").split("/")[-1]
        counts[short_repo] = counts.get(short_repo, 0) + 1
        latest.setdefault(short_repo, str(rec.get("short_sha") or "doğrulanamadı"))

    lines = [
        f"# Legacy PR-less Main Commits Digest — {policy.card_id} (DEC: {policy.dec_card_id})",
        f"- Repositories: {len(counts)} · Total commits: {len(records)} · Preserve history: {policy.preserve_history}",
    ]
    for short_repo in sorted(counts):
        lines.append(f"- {short_repo}: {counts[short_repo]} (latest: {latest[short_repo]})")
    return "\n".join(lines)


def validate_inventory_markdown(markdown_text: str) -> list[str]:
    """Validate completeness across all 20 EV PnC repos and strict anonymity of the PLT-67 markdown dossier."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-67 section: {label}")
    for repo in EXPECTED_REPO_BASELINES:
        short_name = repo.split("/")[-1]
        if short_name not in markdown_text:
            errors.append(f"markdown missing repository table entry: {short_name}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
