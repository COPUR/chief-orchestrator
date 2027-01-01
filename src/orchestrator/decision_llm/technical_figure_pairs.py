"""ORCH-47 ([DM-SOV 13/14]): Diagram follow-ups — as-is / to-be pairs for technical figures.

Trace: ORCH-47 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-47
Gherkin: features/backlog/orch_47.feature

Governs publication decisions for the drafted to-be pairs of technical Figure 2
(`deployment`), Figure 5 (`training_pipeline`), and Figure 6 (`promotion_gates`):
- Supports `retain_as_is_only` (preserving contiguous 1..N as-is figure numbering without
  renumbering churn while archiving all reviewed to-be drafts as roadmap-only) and
  `publish_as_is_to_be_pairs` (requiring explicit owner approval in single-loader config,
  renumbering every published figure contiguously 1..M with each to-be pair directly
  following its as-is counterpart).
- Enforces `1 <= len(caption) <= max_caption_chars` (<= 250 characters) on every input and
  published caption, mandatory `roadmap` lifecycle + badge + caption markers on every
  to-be draft, and zero unproven live-production claims on roadmap figures.
- Persists deterministic SHA-256 local decision records and an append-only hash-chained
  local audit trail within a strict zero-network I/O budget.
"""

from __future__ import annotations

import datetime as dt
from datetime import timedelta
import hashlib
import hmac
import json
import os
import pathlib
import re
import time
from typing import Any, Mapping, Sequence

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from ..mask import mask as _mask
    from ..temporal_memory_audit import iter_jsonl_lines, read_last_nonempty_line
    from . import rbac

RECORD_SCHEMA_VERSION = "technical-figure-pairs-decision-v1"
GENESIS_HASH = "0" * 64
VALID_DECISIONS = frozenset({"retain_as_is_only", "publish_as_is_to_be_pairs"})
_SAFE_REVIEW_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_LEADING_FIG_PREFIX_RE = re.compile(r"^Figure\s+\d+\s*(?:\([^)]*\))?:\s*", re.IGNORECASE)
_LEADING_ROADMAP_TAG_RE = re.compile(r"^\[Roadmap\]\s*", re.IGNORECASE)
_FORBIDDEN_LIVE_CLAIM_RE = re.compile(
    r"\b(?:currently\s+running\s+in\s+production|already\s+live\s+in\s+production|deployed\s+in\s+production)\b",
    re.IGNORECASE,
)


class TechnicalFigurePairsError(RuntimeError):
    """Fail-closed error raised on unapproved publication, numbering drift, caption overruns, or tamper."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"technical figure pairs review failed ({self.reason_code})")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_bytes(obj)).hexdigest()


def _atomic_write_bytes(path: pathlib.Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _validate_review_id(review_id: str) -> str:
    val = str(review_id or "").strip()
    if not _SAFE_REVIEW_ID_RE.match(val) or ".." in val:
        raise TechnicalFigurePairsError("invalid_review_id", f"unsafe or empty review_id: {review_id!r}")
    return val


def _enforce_io_budget(io_budget: Mapping[str, Any], *, reads: int, writes: int, latency_ms: float) -> dict[str, Any]:
    usage = {
        "reads": int(reads),
        "writes": int(writes),
        "network_calls": 0,
        "latency_ms": round(float(latency_ms), 2),
    }
    if (
        reads > int(io_budget["max_reads"])
        or writes > int(io_budget["max_writes"])
        or int(io_budget.get("max_network_calls", 0)) != 0
        or latency_ms > float(io_budget["max_latency_ms"])
    ):
        raise TechnicalFigurePairsError(
            "io_budget_exceeded",
            f"technical figure pairs I/O budget exceeded: usage={usage} budget={dict(io_budget)}",
        )
    return usage


def _check_caption_length(caption: str, *, max_chars: int, label: str) -> str:
    cleaned = _mask(str(caption or "").strip())
    if not cleaned:
        raise TechnicalFigurePairsError("empty_figure_caption", f"{label} caption must be non-empty")
    if len(cleaned) > max_chars:
        raise TechnicalFigurePairsError(
            "caption_exceeds_max_length",
            f"{label} caption length {len(cleaned)} exceeds maximum {max_chars} characters",
        )
    return cleaned


def _format_published_caption(number: int, variant: str, raw_caption: str, *, max_chars: int) -> str:
    body = _LEADING_FIG_PREFIX_RE.sub("", raw_caption).strip()
    body = _LEADING_ROADMAP_TAG_RE.sub("", body).strip()
    prefix = f"Figure {number} (As-Is): " if variant == "as_is" else f"Figure {number} (To-Be, Roadmap): "
    formatted = f"{prefix}{body}"
    return _check_caption_length(formatted, max_chars=max_chars, label=f"Figure {number} ({variant})")


def evaluate_technical_figure_pairs(
    tfp_cfg: Mapping[str, Any],
    *,
    decision: str,
    rationale: str,
    as_is_figures: Sequence[Mapping[str, Any]],
    to_be_drafts: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Validate as-is figures, drafted to-be pairs, numbering consistency, caption limits, and roadmap markers."""
    if tfp_cfg.get("enabled") is not True or tfp_cfg.get("require_roadmap_marker_on_to_be") is not True:
        raise TechnicalFigurePairsError(
            "figure_pairs_policy_disabled",
            "technical_figure_pairs governance flags must remain enabled",
        )

    dec = str(decision or "").strip()
    if dec not in VALID_DECISIONS:
        raise TechnicalFigurePairsError("invalid_decision", f"unsupported figure pairs decision: {dec!r}")

    if dec == "publish_as_is_to_be_pairs" and tfp_cfg.get("owner_approved_publication") is not True:
        raise TechnicalFigurePairsError(
            "owner_approval_required_to_apply_to_be",
            "publishing drafted to-be technical figure pairs requires owner_approved_publication=true",
        )

    max_chars = int(tfp_cfg.get("max_caption_chars", 250))
    if max_chars < 1 or max_chars > 250:
        raise TechnicalFigurePairsError("invalid_caption_budget", f"max_caption_chars out of 1..250: {max_chars}")

    if not isinstance(as_is_figures, Sequence) or not as_is_figures:
        raise TechnicalFigurePairsError("empty_as_is_figures", "as_is_figures must be a non-empty list")

    normalized_as_is: list[dict[str, Any]] = []
    seen_numbers: list[int] = []
    as_is_by_slot: dict[str, dict[str, Any]] = {}

    for item in as_is_figures:
        num = item.get("figure_number")
        slot = str(item.get("slot_key") or "").strip()
        title = _mask(str(item.get("title") or "").strip())
        if type(num) is not int or num < 1 or not slot or not title or slot in as_is_by_slot:
            raise TechnicalFigurePairsError(
                "inconsistent_figure_numbering",
                f"invalid or duplicate as-is figure entry: slot={slot!r} number={num!r}",
            )
        caption = _check_caption_length(str(item.get("caption") or ""), max_chars=max_chars, label=f"as-is {slot}")
        seen_numbers.append(num)
        rec = {
            "figure_number": num,
            "slot_key": slot,
            "variant": "as_is",
            "title": title,
            "caption": caption,
            "lifecycle_state": str(item.get("lifecycle_state") or "active_baseline").strip(),
        }
        normalized_as_is.append(rec)
        as_is_by_slot[slot] = rec

    normalized_as_is.sort(key=lambda r: r["figure_number"])
    expected_contiguous = list(range(1, len(normalized_as_is) + 1))
    if sorted(seen_numbers) != expected_contiguous:
        raise TechnicalFigurePairsError(
            "inconsistent_figure_numbering",
            f"as-is figure numbers must be contiguous 1..{len(normalized_as_is)}, got {sorted(seen_numbers)}",
        )

    required_topics = [str(t).strip() for t in (tfp_cfg.get("required_figure_topics") or [])]
    drafts_by_slot: dict[str, dict[str, Any]] = {}
    for draft in to_be_drafts or ():
        slot = str(draft.get("paired_with_slot") or "").strip()
        if not slot or slot not in as_is_by_slot or slot in drafts_by_slot:
            raise TechnicalFigurePairsError(
                "invalid_to_be_pair_slot",
                f"to-be draft references unknown or duplicate as-is slot {slot!r}",
            )
        raw_cap = _check_caption_length(str(draft.get("caption") or ""), max_chars=max_chars, label=f"to-be {slot}")
        lifecycle = str(draft.get("lifecycle_state") or "").strip()
        badge = draft.get("roadmap_badge_present")
        has_caption_marker = "roadmap" in raw_cap.lower() or "target architecture" in raw_cap.lower()
        if lifecycle != "roadmap" or badge is not True or not has_caption_marker:
            raise TechnicalFigurePairsError(
                "to_be_figure_not_marked_roadmap",
                f"to-be draft for {slot!r} must declare lifecycle_state='roadmap', roadmap_badge_present=True, and a roadmap caption marker",
            )
        if _FORBIDDEN_LIVE_CLAIM_RE.search(raw_cap):
            raise TechnicalFigurePairsError(
                "unproven_live_claim_on_roadmap_figure",
                f"to-be roadmap draft for {slot!r} must not claim live production execution",
            )
        drafts_by_slot[slot] = {
            "paired_with_slot": slot,
            "source_figure_number": as_is_by_slot[slot]["figure_number"],
            "draft_path": _mask(str(draft.get("draft_path") or "").strip()),
            "variant": "to_be",
            "title": _mask(str(draft.get("title") or "").strip()),
            "caption": raw_cap,
            "lifecycle_state": "roadmap",
            "roadmap_badge_present": True,
        }

    for req_slot in required_topics:
        if req_slot not in drafts_by_slot:
            raise TechnicalFigurePairsError(
                "missing_required_technical_figure",
                f"missing required drafted to-be technical figure for {req_slot!r}",
            )

    published_figures: list[dict[str, Any]] = []
    deferred_drafts: list[dict[str, Any]] = []
    apply_pairs = dec == "publish_as_is_to_be_pairs"

    next_num = 1
    for base_fig in normalized_as_is:
        slot = base_fig["slot_key"]
        pub_cap = _format_published_caption(next_num, "as_is", base_fig["caption"], max_chars=max_chars)
        published_figures.append(
            {
                "published_number": next_num,
                "original_figure_number": base_fig["figure_number"],
                "slot_key": slot,
                "variant": "as_is",
                "title": base_fig["title"],
                "published_caption": pub_cap,
                "lifecycle_state": base_fig["lifecycle_state"],
                "roadmap_badge_present": False,
            }
        )
        next_num += 1

        if slot in drafts_by_slot:
            d = drafts_by_slot[slot]
            if apply_pairs:
                to_be_cap = _format_published_caption(next_num, "to_be", d["caption"], max_chars=max_chars)
                published_figures.append(
                    {
                        "published_number": next_num,
                        "paired_as_is_number": next_num - 1,
                        "original_figure_number": d["source_figure_number"],
                        "slot_key": slot,
                        "variant": "to_be",
                        "draft_path": d["draft_path"],
                        "title": d["title"],
                        "published_caption": to_be_cap,
                        "lifecycle_state": "roadmap",
                        "roadmap_badge_present": True,
                    }
                )
                next_num += 1
            else:
                deferred_drafts.append({**d, "applied": False, "deferral_reason": "avoid_figure_renumbering"})

    max_len_observed = max(
        [len(f["published_caption"]) for f in published_figures]
        + [len(d["caption"]) for d in deferred_drafts]
    )
    return {
        "decision": dec,
        "rationale": _mask(str(rationale or "").strip()),
        "to_be_applied": apply_pairs,
        "renumbered": apply_pairs,
        "published_figure_count": len(published_figures),
        "all_to_be_marked_roadmap": True,
        "max_caption_chars_budget": max_chars,
        "max_caption_length_observed": max_len_observed,
        "reviewed_topics": sorted(drafts_by_slot.keys()),
        "published_figures": published_figures,
        "deferred_to_be_drafts": deferred_drafts,
    }


def review_and_record_figure_pairs(
    tfp_cfg: Mapping[str, Any],
    *,
    review_id: str,
    decision: str,
    rationale: str,
    as_is_figures: Sequence[Mapping[str, Any]],
    to_be_drafts: Sequence[Mapping[str, Any]],
    actor: dict | None,
) -> dict[str, Any]:
    """Enforce RBAC, evaluate figure pair rules, and atomically persist record + hash-chained audit entry."""
    t0 = time.perf_counter()
    rbac.require_role(actor, "diagram.pairs.review")
    safe_id = _validate_review_id(review_id)
    evaluated = evaluate_technical_figure_pairs(
        tfp_cfg,
        decision=decision,
        rationale=rationale,
        as_is_figures=as_is_figures,
        to_be_drafts=to_be_drafts,
    )

    input_fingerprint = _sha256_canonical(
        {
            "decision": evaluated["decision"],
            "rationale": evaluated["rationale"],
            "published_figures": evaluated["published_figures"],
            "deferred_to_be_drafts": evaluated["deferred_to_be_drafts"],
        }
    )

    rec_file = pathlib.Path(str(tfp_cfg["records_dir"])) / safe_id / "figure_pairs_decision.json"
    reads = 0
    writes = 0

    if rec_file.is_file():
        reads += 1
        existing = json.loads(rec_file.read_text(encoding="utf-8"))
        if not hmac.compare_digest(str(existing.get("input_fingerprint") or ""), input_fingerprint):
            raise TechnicalFigurePairsError(
                "conflicting_review_id_payload",
                f"review_id {safe_id!r} already exists with different figure review inputs",
            )
        usage = _enforce_io_budget(
            tfp_cfg["io_budget"],
            reads=reads,
            writes=0,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
        return {
            "review_id": safe_id,
            "decision": existing["decision"],
            "to_be_applied": existing["to_be_applied"],
            "renumbered": existing["renumbered"],
            "published_figure_count": existing["published_figure_count"],
            "all_to_be_marked_roadmap": existing["all_to_be_marked_roadmap"],
            "max_caption_length_observed": existing["max_caption_length_observed"],
            "record_sha256": existing["record_sha256"],
            "idempotent_replay": True,
            "io_usage": usage,
        }

    record_body = {
        "schema_version": RECORD_SCHEMA_VERSION,
        "review_id": safe_id,
        "input_fingerprint": input_fingerprint,
        **evaluated,
    }
    record_sha256 = _sha256_canonical(record_body)
    stored_record = {
        **record_body,
        "recorded_at": _utc_now_iso(),
        "recorded_by": _mask(str((actor or {}).get("user") or "unknown")),
        "record_sha256": record_sha256,
    }

    audit_path = pathlib.Path(str(tfp_cfg["audit_log"]))
    prev_hash = GENESIS_HASH
    if audit_path.is_file():
        reads += 1
        last_line = read_last_nonempty_line(audit_path)
        if last_line:
            prev_hash = str(json.loads(last_line).get("entry_hash") or GENESIS_HASH)

    audit_core = {
        "actor": _mask(str((actor or {}).get("user") or "unknown")),
        "decision": evaluated["decision"],
        "event": "technical_figure_pairs_reviewed",
        "prev_hash": prev_hash,
        "published_figure_count": evaluated["published_figure_count"],
        "record_sha256": record_sha256,
        "recorded_at": stored_record["recorded_at"],
        "review_id": safe_id,
        "role": str((actor or {}).get("role") or ""),
        "to_be_applied": evaluated["to_be_applied"],
    }
    entry_hash = _sha256_canonical(audit_core)
    audit_entry = {**audit_core, "entry_hash": entry_hash}

    _atomic_write_bytes(rec_file, _canonical_bytes(stored_record) + b"\n")
    writes += 1
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(audit_entry, sort_keys=True) + "\n")
    writes += 1

    usage = _enforce_io_budget(
        tfp_cfg["io_budget"],
        reads=reads,
        writes=writes,
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )
    return {
        "review_id": safe_id,
        "decision": evaluated["decision"],
        "to_be_applied": evaluated["to_be_applied"],
        "renumbered": evaluated["renumbered"],
        "published_figure_count": evaluated["published_figure_count"],
        "all_to_be_marked_roadmap": evaluated["all_to_be_marked_roadmap"],
        "max_caption_length_observed": evaluated["max_caption_length_observed"],
        "record_sha256": record_sha256,
        "idempotent_replay": False,
        "io_usage": usage,
    }


def read_figure_pairs_record(
    tfp_cfg: Mapping[str, Any],
    *,
    review_id: str,
    actor: dict | None,
) -> dict[str, Any]:
    """Read and cryptographically verify a stored technical figure pairs decision record."""
    t0 = time.perf_counter()
    rbac.require_role(actor, "diagram.pairs.read")
    safe_id = _validate_review_id(review_id)
    rec_file = pathlib.Path(str(tfp_cfg["records_dir"])) / safe_id / "figure_pairs_decision.json"
    if not rec_file.is_file():
        raise TechnicalFigurePairsError("record_not_found", f"no decision record for review_id {safe_id!r}")

    stored = json.loads(rec_file.read_text(encoding="utf-8"))
    _enforce_io_budget(
        tfp_cfg["io_budget"],
        reads=1,
        writes=0,
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )
    expected_body = {
        k: v
        for k, v in stored.items()
        if k not in ("recorded_at", "recorded_by", "record_sha256")
    }
    computed_sha = _sha256_canonical(expected_body)
    if not hmac.compare_digest(str(stored.get("record_sha256") or ""), computed_sha):
        raise TechnicalFigurePairsError(
            "decision_record_tampered",
            f"decision record SHA-256 mismatch for review_id {safe_id!r}",
        )
    return stored


def verify_audit_chain(tfp_cfg: Mapping[str, Any], *, actor: dict | None) -> dict[str, Any]:
    """Verify hash-chain integrity across the technical figure pairs JSONL audit trail."""
    t0 = time.perf_counter()
    rbac.require_role(actor, "diagram.pairs.read")
    audit_path = pathlib.Path(str(tfp_cfg["audit_log"]))
    reads = 1 if audit_path.is_file() else 0
    _enforce_io_budget(
        tfp_cfg["io_budget"],
        reads=reads,
        writes=0,
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )
    if not audit_path.is_file():
        return {"valid": True, "entries": 0, "head_hash": GENESIS_HASH}

    prev = GENESIS_HASH
    count = 0
    for raw in iter_jsonl_lines(audit_path):
        entry = json.loads(raw)
        claimed_hash = str(entry.get("entry_hash") or "")
        core = {k: v for k, v in entry.items() if k != "entry_hash"}
        if core.get("prev_hash") != prev or not hmac.compare_digest(_sha256_canonical(core), claimed_hash):
            raise TechnicalFigurePairsError("audit_chain_tampered", f"audit chain broken at entry #{count + 1}")
        prev = claimed_hash
        count += 1
    return {"valid": True, "entries": count, "head_hash": prev}


@activity.defn(name="review_technical_figure_pairs_activity")
def review_technical_figure_pairs_activity(payload: dict[str, Any]) -> dict[str, Any]:
    return review_and_record_figure_pairs(
        payload["tfp_cfg"],
        review_id=payload["review_id"],
        decision=payload["decision"],
        rationale=payload.get("rationale", ""),
        as_is_figures=payload["as_is_figures"],
        to_be_drafts=payload["to_be_drafts"],
        actor=payload.get("actor"),
    )


@workflow.defn
class TechnicalFigurePairsReviewWorkflow:
    """Deterministic Temporal workflow governing DM-SOV 13/14 technical figure pair publication."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            review_technical_figure_pairs_activity,
            payload,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(
                maximum_attempts=2,
                non_retryable_error_types=["TechnicalFigurePairsError", "PermissionError"],
            ),
        )
