"""ORCH-48 ([DM-SOV 14/14]): Decision-model public article polish verifier and stop-order gate.

Trace: ORCH-48 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-48
Gherkin: features/backlog/orch_48.feature
Debts addressed: DEBT-ORCH-CD7307AC, DEBT-ORCH-36A6BA22, DEBT-ORCH-4694F7D6

Enforces public-page consistency across both decision-model articles after the target-state
additions:
  1. Canonical terminology consistency across both articles (forbids claiming a model is
     Accountable or drifting core governance terms).
  2. Contiguous figure numbering (1..N) per article with zero dangling `Figure K` references.
  3. Concise non-empty figure captions within configured word and character caps.
  4. Bidirectional companion links between both public articles (zero broken/local links).
  5. Complete Key takeaways sections on both articles (>= configured minimum).
  6. Zero unproven controls stated as done or running in production.
  7. Zero calendar dates or clock times on either public article.
  8. Default-closed governance stop-order gate (`publication_stop_order_active=True`,
     `allow_live_publication=False`, `allow_chief_dispatch=False`) until explicitly lifted by
     the human owner with non-self-approved digest-matched authorization.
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
from typing import Any, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from ..mask import mask as _mask
    from ..temporal_memory_audit import iter_jsonl_lines, read_last_nonempty_line
    from . import rbac

POLISH_REPORT_SCHEMA_VERSION = "article-polish-report-v1"
GENESIS_HASH = "0" * 64
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_NON_HUMAN_TOKEN_RE = re.compile(
    r"(?:^|[_.\-\s])(?:model|llm|agent|bot|worker|qwen|lora)(?:$|[_.\-\s])",
    re.IGNORECASE,
)

# Date and clock-time detectors (public pages must contain zero dates or clock times).
_ISO_DATE_RE = re.compile(r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b")
_SLASH_DATE_RE = re.compile(r"\b(?:\d{1,2}/\d{1,2}/(?:19|20)\d{2}|(?:19|20)\d{2}/\d{1,2}/\d{1,2})\b")
_MONTH_NAMES = (
    "jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    "jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_TEXT_DATE_DMY_RE = re.compile(rf"\b\d{{1,2}}\s+(?:{_MONTH_NAMES})\s+(?:19|20)\d{{2}}\b", re.IGNORECASE)
_TEXT_DATE_MDY_RE = re.compile(rf"\b(?:{_MONTH_NAMES})\s+\d{{1,2}}(?:,\s*|\s+)(?:19|20)\d{{2}}\b", re.IGNORECASE)
_CLOCK_TIME_24_RE = re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?:\s*(?:utc|gmt|cet|gst|trt))?\b", re.IGNORECASE)
_CLOCK_TIME_AMPM_RE = re.compile(r"\b(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*(?:a\.?m\.?|p\.?m\.?)\b", re.IGNORECASE)

# Unproven-control-as-done claim detector.
_UNPROVEN_DONE_RE = re.compile(
    r"\b(?:"
    r"live\s+in\s+production|"
    r"currently\s+running\s+in\s+production|"
    r"active\s+in\s+production|"
    r"deployed\s+in\s+production|"
    r"verified\s+in\s+production|"
    r"already\s+completed\s+and\s+verified\s+in\s+production"
    r")\b",
    re.IGNORECASE,
)

# Forbidden terminology drift (e.g., making the model Accountable instead of a human role).
_FORBIDDEN_TERM_DRIFT_RE = re.compile(
    r"\b(?:the\s+model\s+is\s+accountable|autonomous\s+model\s+accountability|raw\s+records?\s+shared\s+across\s+borders)\b",
    re.IGNORECASE,
)

_FIGURE_REF_RE = re.compile(r"\bFigure\s+(\d+)\b")

CANONICAL_GLOSSARY_TERMS: tuple[str, ...] = (
    "decision-layer model",
    "in-country raw-data residency",
    "adapter-only transfer",
    "keep-or-revert",
    "human Accountable",
)

CANONICAL_PUBLIC_ARTICLE_PAIR: dict[str, Any] = {
    "articles": [
        {
            "slug": "decision-layer-model-architecture",
            "public_url": "https://engineering.example.org/articles/decision-layer-model-architecture",
            "title": "Decision-Layer Model Architecture and Locked Evaluation",
            "companion_links": [
                "https://engineering.example.org/articles/decision-model-data-sovereignty-federated-target"
            ],
            "figures": [
                {
                    "number": 1,
                    "lifecycle": "as-is",
                    "caption": "Current single-country decision-layer model loop with locked evaluation and keep-or-revert guard.",
                },
                {
                    "number": 2,
                    "lifecycle": "to-be",
                    "caption": "Target roadmap two-country federated architecture keeping raw records inside each country boundary.",
                },
            ],
            "body": (
                "A decision-layer model assists engineering workflows behind locked evaluation and automatic "
                "keep-or-revert rollback. Figure 1 summarizes the current single-country loop, while Figure 2 "
                "outlines the target roadmap federated architecture that preserves in-country raw-data residency "
                "through adapter-only transfer and names a human Accountable for every governance sign-off."
            ),
            "key_takeaways": [
                "Every decision-layer model promotion runs behind a SHA-256 locked evaluation set with keep-or-revert.",
                "Target-state federated additions stay explicitly labelled as roadmap until validated end to end.",
                "A named human Accountable owns every release and sovereignty sign-off; the model is never Accountable.",
            ],
        },
        {
            "slug": "decision-model-data-sovereignty-federated-target",
            "public_url": "https://engineering.example.org/articles/decision-model-data-sovereignty-federated-target",
            "title": "Decision-Model Data Sovereignty and Two-Country Federated Target",
            "companion_links": [
                "https://engineering.example.org/articles/decision-layer-model-architecture"
            ],
            "figures": [
                {
                    "number": 1,
                    "lifecycle": "as-is",
                    "caption": "Current local anonymization, triple leak scan, and append-only sovereignty audit boundary.",
                },
                {
                    "number": 2,
                    "lifecycle": "to-be",
                    "caption": "Target roadmap adapter-only transfer with signed manifests, four-eyes review, and group FedAvg.",
                },
            ],
            "body": (
                "This companion article details how the decision-layer model scales to a target roadmap across "
                "subsidiaries while preserving in-country raw-data residency. Figure 1 depicts the current "
                "anonymization and local audit boundary, and Figure 2 presents the target roadmap for "
                "adapter-only transfer behind signed manifests, keep-or-revert gates, and a human Accountable."
            ),
            "key_takeaways": [
                "Raw decision records remain inside domestic active-active boundaries with in-country raw-data residency.",
                "Cross-border roadmap exchange uses adapter-only transfer behind signed manifests and four-eyes review.",
                "Both domestic and group locked evaluation sets enforce keep-or-revert under a human Accountable.",
            ],
        },
    ]
}


class ArticlePolishError(RuntimeError):
    """Fail-closed domain error raised for polish, tamper, budget, or stop-order violations."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _validate_safe_id(raw_id: str) -> str:
    val = str(raw_id or "").strip()
    if not _SAFE_ID_RE.match(val):
        raise ArticlePolishError("invalid_audit_id", f"unsafe audit_id: {raw_id!r}")
    return val


def _enforce_io_budget(
    io_budget: Mapping[str, Any],
    *,
    reads: int,
    writes: int,
    network_calls: int = 0,
    latency_ms: float = 0.0,
) -> dict[str, Any]:
    usage = {
        "reads": int(reads),
        "writes": int(writes),
        "network_calls": int(network_calls),
        "latency_ms": round(float(latency_ms), 3),
    }
    if (
        usage["reads"] > int(io_budget["max_reads"])
        or usage["writes"] > int(io_budget["max_writes"])
        or usage["network_calls"] > int(io_budget["max_network_calls"])
        or usage["latency_ms"] > float(io_budget["max_latency_ms"])
    ):
        raise ArticlePolishError("io_budget_exceeded", f"article polish I/O budget exceeded: {usage}")
    return usage


def _atomic_write_json(path: pathlib.Path, obj: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _append_audit_entry(audit_path: pathlib.Path, payload: Mapping[str, Any]) -> tuple[int, int]:
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    reads = 0
    prev_hash = GENESIS_HASH
    if audit_path.is_file():
        reads += 1
        last = read_last_nonempty_line(audit_path)
        if last:
            prev_hash = str(json.loads(last)["entry_sha256"])
    body = dict(payload)
    body["prev_entry_sha256"] = prev_hash
    entry = dict(body)
    entry["entry_sha256"] = _sha256_canonical(body)
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
    return reads, 1


def _has_date_or_clock_time(text: str) -> str | None:
    for label, pat in (
        ("iso_date", _ISO_DATE_RE),
        ("slash_date", _SLASH_DATE_RE),
        ("dmy_date", _TEXT_DATE_DMY_RE),
        ("mdy_date", _TEXT_DATE_MDY_RE),
        ("clock_time_24h", _CLOCK_TIME_24_RE),
        ("clock_time_ampm", _CLOCK_TIME_AMPM_RE),
    ):
        match = pat.search(text)
        if match:
            return f"{label}={match.group(0)!r}"
    return None


def _validate_article_pair(ap_cfg: Mapping[str, Any], article_pair: Mapping[str, Any]) -> dict[str, Any]:
    articles = article_pair.get("articles")
    if not isinstance(articles, list) or len(articles) != 2:
        raise ArticlePolishError("invalid_article_pair", "article_pair.articles must contain exactly 2 public articles")

    slugs: list[str] = []
    urls: list[str] = []
    for idx, art in enumerate(articles):
        if not isinstance(art, Mapping):
            raise ArticlePolishError("invalid_article_pair", f"article[{idx}] must be a mapping")
        slug = str(art.get("slug") or "").strip()
        url = str(art.get("public_url") or "").strip()
        title = str(art.get("title") or "").strip()
        body = str(art.get("body") or "").strip()
        if not slug or not url.startswith("https://") or not title or not body:
            raise ArticlePolishError("invalid_article_pair", f"article[{idx}] missing slug, https public_url, title, or body")
        slugs.append(slug)
        urls.append(url)

    if len(set(slugs)) != 2 or len(set(urls)) != 2:
        raise ArticlePolishError("invalid_article_pair", "both public articles must have distinct slugs and URLs")

    # Bidirectional companion links check
    for idx, art in enumerate(articles):
        other_url = urls[1 - idx]
        links = art.get("companion_links")
        if not isinstance(links, list) or other_url not in links:
            raise ArticlePolishError(
                "companion_link_mismatch",
                f"article {slugs[idx]!r} must link to companion article {other_url!r}",
            )

    max_words = int(ap_cfg["max_caption_words"])
    max_chars = int(ap_cfg["max_caption_chars"])
    min_takeaways = int(ap_cfg["min_key_takeaways"])
    combined_corpus_parts: list[str] = []

    for idx, art in enumerate(articles):
        slug = slugs[idx]
        figures = art.get("figures")
        if not isinstance(figures, list) or not figures:
            raise ArticlePolishError("figure_numbering_non_contiguous", f"article {slug!r} must declare >= 1 figure")

        expected_nums = list(range(1, len(figures) + 1))
        actual_nums: list[int] = []
        figure_captions: list[str] = []
        for fig in figures:
            if not isinstance(fig, Mapping):
                raise ArticlePolishError("figure_numbering_non_contiguous", f"article {slug!r} has non-mapping figure")
            num = fig.get("number")
            if type(num) is not int:
                raise ArticlePolishError("figure_numbering_non_contiguous", f"article {slug!r} figure number must be int")
            actual_nums.append(num)
            caption = str(fig.get("caption") or "").strip()
            if not caption or len(caption.split()) > max_words or len(caption) > max_chars:
                raise ArticlePolishError(
                    "caption_exceeds_limit",
                    f"article {slug!r} Figure {num} caption exceeds cap ({max_words} words / {max_chars} chars)",
                )
            figure_captions.append(caption)

        if actual_nums != expected_nums:
            raise ArticlePolishError(
                "figure_numbering_non_contiguous",
                f"article {slug!r} figure numbers {actual_nums} must be contiguous {expected_nums}",
            )

        body = str(art["body"])
        for ref_str in _FIGURE_REF_RE.findall(body):
            ref_num = int(ref_str)
            if ref_num not in expected_nums:
                raise ArticlePolishError(
                    "dangling_figure_reference",
                    f"article {slug!r} references Figure {ref_num}, which does not exist",
                )

        takeaways = art.get("key_takeaways")
        if not isinstance(takeaways, list) or len(takeaways) < min_takeaways:
            raise ArticlePolishError(
                "key_takeaways_incomplete",
                f"article {slug!r} must contain >= {min_takeaways} Key takeaways",
            )
        clean_takeaways = [str(t or "").strip() for t in takeaways]
        if any(not t for t in clean_takeaways):
            raise ArticlePolishError("key_takeaways_incomplete", f"article {slug!r} has blank Key takeaway")

        page_segments = [str(art["title"]), body, *figure_captions, *clean_takeaways]
        page_text = "\n".join(page_segments)
        combined_corpus_parts.append(page_text)

        dt_hit = _has_date_or_clock_time(page_text)
        if dt_hit:
            raise ArticlePolishError(
                "date_or_clock_time_forbidden",
                f"article {slug!r} contains forbidden date or clock time ({dt_hit})",
            )

        claim_hit = _UNPROVEN_DONE_RE.search(page_text)
        if claim_hit:
            raise ArticlePolishError(
                "unproven_control_claimed_done",
                f"article {slug!r} states an unproven control as done/running ({claim_hit.group(0)!r})",
            )

        drift_hit = _FORBIDDEN_TERM_DRIFT_RE.search(page_text)
        if drift_hit:
            raise ArticlePolishError(
                "terminology_inconsistency",
                f"article {slug!r} violates canonical governance terminology ({drift_hit.group(0)!r})",
            )

    combined_lower = "\n".join(combined_corpus_parts).lower()
    missing_terms = [term for term in CANONICAL_GLOSSARY_TERMS if term.lower() not in combined_lower]
    if missing_terms:
        raise ArticlePolishError(
            "terminology_inconsistency",
            f"article pair missing canonical glossary terms: {missing_terms}",
        )

    return {
        "articles_checked": slugs,
        "checks": {
            "bidirectional_companion_links_valid": True,
            "captions_within_cap": True,
            "dates_and_times_absent": True,
            "figure_numbering_contiguous": True,
            "key_takeaways_complete": True,
            "terminology_consistent": True,
            "unproven_done_claims_absent": True,
        },
    }


def verify_and_store_polish_report(
    ap_cfg: Mapping[str, Any],
    *,
    audit_id: str,
    article_pair: Mapping[str, Any],
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Verify both public decision-model articles and persist a tamper-evident polish report."""
    rbac.require_role(dict(actor) if actor else None, "article.polish.verify")
    t0 = time.monotonic()
    safe_id = _validate_safe_id(audit_id)
    verified = _validate_article_pair(ap_cfg, article_pair)

    reports_dir = pathlib.Path(str(ap_cfg["reports_dir"]))
    report_path = reports_dir / f"{safe_id}.json"
    reads = 0
    writes = 0

    canonical_body = {
        "article_count": len(verified["articles_checked"]),
        "articles_checked": verified["articles_checked"],
        "audit_id": safe_id,
        "checks": verified["checks"],
        "chief_dispatch_authorized": False,
        "input_sha256": _sha256_canonical(article_pair),
        "live_publication_authorized": False,
        "publication_stop_order_active": bool(ap_cfg.get("publication_stop_order_active", True)),
        "schema_version": POLISH_REPORT_SCHEMA_VERSION,
        "status": "verified_polish_consistent",
    }
    polish_sha = _sha256_canonical(canonical_body)

    if report_path.is_file():
        reads += 1
        existing = json.loads(report_path.read_text(encoding="utf-8"))
        if hmac.compare_digest(str(existing.get("polish_sha256") or ""), polish_sha):
            usage = _enforce_io_budget(
                ap_cfg["io_budget"],
                reads=reads,
                writes=0,
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
            out = dict(existing)
            out["idempotent_replay"] = True
            out["io_usage"] = usage
            return out
        raise ArticlePolishError(
            "audit_id_conflict",
            f"audit_id {safe_id!r} already exists with different polish_sha256",
        )

    stored_doc = dict(canonical_body)
    stored_doc["polish_sha256"] = polish_sha
    _atomic_write_json(report_path, stored_doc)
    writes += 1

    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(ap_cfg["audit_log"])),
        payload={
            "actor_role": _mask(str((actor or {}).get("role") or "unknown")),
            "articles_checked": verified["articles_checked"],
            "audit_id": safe_id,
            "event": "article_polish_verified",
            "polish_sha256": polish_sha,
            "publication_stop_order_active": bool(ap_cfg.get("publication_stop_order_active", True)),
            "timestamp_utc": _utc_now_iso(),
        },
    )
    reads += audit_reads
    writes += audit_writes

    usage = _enforce_io_budget(
        ap_cfg["io_budget"],
        reads=reads,
        writes=writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    out = dict(stored_doc)
    out["idempotent_replay"] = False
    out["io_usage"] = usage
    return out


def read_polish_report(
    ap_cfg: Mapping[str, Any],
    *,
    audit_id: str,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read and integrity-verify a stored article polish report."""
    rbac.require_role(dict(actor) if actor else None, "article.polish.read")
    t0 = time.monotonic()
    safe_id = _validate_safe_id(audit_id)
    report_path = pathlib.Path(str(ap_cfg["reports_dir"])) / f"{safe_id}.json"
    if not report_path.is_file():
        raise ArticlePolishError("report_not_found", f"polish report not found: {safe_id}")
    doc = json.loads(report_path.read_text(encoding="utf-8"))
    actual_sha = str(doc.get("polish_sha256") or "")
    body = {k: v for k, v in doc.items() if k != "polish_sha256"}
    if not hmac.compare_digest(actual_sha, _sha256_canonical(body)):
        raise ArticlePolishError("report_tampered", f"polish report digest mismatch for {safe_id}")
    usage = _enforce_io_budget(
        ap_cfg["io_budget"],
        reads=1,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    out = dict(doc)
    out["io_usage"] = usage
    return out


def assert_live_publication_authorized(
    ap_cfg: Mapping[str, Any],
    *,
    audit_id: str,
    owner_lift_approval: Mapping[str, Any] | None,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Fail-closed stop-order gate blocking public-page mutations and chief dispatch until human owner lift."""
    rbac.require_role(dict(actor) if actor else None, "article.polish.publish_authorize")
    t0 = time.monotonic()

    if (
        ap_cfg.get("publication_stop_order_active", True) is not False
        or ap_cfg.get("allow_live_publication") is not True
        or ap_cfg.get("allow_chief_dispatch") is not True
    ):
        raise ArticlePolishError(
            "stop_order_hold_active",
            "live article publication and chief dispatch remain blocked while publication_stop_order_active is true",
        )

    stored = read_polish_report(ap_cfg, audit_id=audit_id, actor=actor)
    reads = 1

    approval = dict(owner_lift_approval or {})
    approver = str(approval.get("approved_by") or "").strip()
    approver_role = str(approval.get("approved_by_role") or "").strip()
    approver_kind = str(approval.get("approver_kind") or "").strip().lower()
    decision = str(approval.get("decision") or "").strip()
    approved_sha = str(approval.get("polish_sha256") or "").strip().lower()
    caller_user = str((actor or {}).get("user") or "").strip()

    if approver_kind != "human" or _NON_HUMAN_TOKEN_RE.search(approver):
        raise ArticlePolishError(
            "model_approver_forbidden",
            "stop-order lift authorization must come from a human owner, never a model",
        )
    if not approver or approver == caller_user:
        raise ArticlePolishError(
            "self_approval_forbidden",
            "requesting actor cannot self-approve lifting the governance stop order",
        )
    if approver_role != "owner" or decision != "lift_stop_order_for_article_publication":
        raise ArticlePolishError(
            "invalid_owner_lift_approval",
            "live publication requires approved_by_role='owner' and decision='lift_stop_order_for_article_publication'",
        )
    if not hmac.compare_digest(approved_sha, str(stored["polish_sha256"])):
        raise ArticlePolishError(
            "approval_digest_mismatch",
            "owner stop-order lift digest does not match stored polish_sha256",
        )

    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(ap_cfg["audit_log"])),
        payload={
            "actor_role": _mask(str((actor or {}).get("role") or "unknown")),
            "approved_by_role": "owner",
            "approver_kind": "human",
            "audit_id": stored["audit_id"],
            "event": "article_polish_stop_order_lifted",
            "polish_sha256": stored["polish_sha256"],
            "timestamp_utc": _utc_now_iso(),
        },
    )
    reads += audit_reads
    usage = _enforce_io_budget(
        ap_cfg["io_budget"],
        reads=reads,
        writes=audit_writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {
        "audit_id": stored["audit_id"],
        "chief_dispatch_authorized": True,
        "io_usage": usage,
        "live_publication_authorized": True,
        "polish_sha256": stored["polish_sha256"],
    }


def verify_audit_chain(ap_cfg: Mapping[str, Any], *, actor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Stream-verify the local article polish audit log hash chain within I/O budget."""
    rbac.require_role(dict(actor) if actor else None, "article.polish.read")
    t0 = time.monotonic()
    audit_path = pathlib.Path(str(ap_cfg["audit_log"]))
    reads = 0
    count = 0
    expected_prev = GENESIS_HASH
    if audit_path.is_file():
        reads += 1
        for line in iter_jsonl_lines(audit_path):
            obj = json.loads(line)
            actual_sha = str(obj.get("entry_sha256") or "")
            body = {k: v for k, v in obj.items() if k != "entry_sha256"}
            if body.get("prev_entry_sha256") != expected_prev or not hmac.compare_digest(
                actual_sha, _sha256_canonical(body)
            ):
                raise ArticlePolishError(
                    "audit_chain_tampered",
                    f"tampered article polish audit log at entry {count + 1}",
                )
            expected_prev = actual_sha
            count += 1
    usage = _enforce_io_budget(
        ap_cfg["io_budget"],
        reads=reads,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {"valid": True, "entries": count, "head_sha256": expected_prev, "io_usage": usage}


@activity.defn(name="verify_article_polish_activity")
async def verify_article_polish_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity verifying and persisting the article polish audit report."""
    return verify_and_store_polish_report(
        payload["ap_cfg"],
        audit_id=str(payload["audit_id"]),
        article_pair=dict(payload["article_pair"]),
        actor=payload.get("actor"),
    )


@workflow.defn(name="ArticlePolishAuditWorkflow")
class ArticlePolishAuditWorkflow:
    """Deterministic Temporal workflow orchestrating DM-SOV 14/14 article polish verification (ORCH-48)."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            verify_article_polish_activity,
            payload,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
