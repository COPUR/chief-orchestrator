"""ORCH-46 ([DM-SOV 12/14]): Group and country RACI governance for the federated target.

Trace: ORCH-46 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-46
Gherkin: features/backlog/orch_46.feature

Enforces verifiable RACI governance across group-level and per-country decision-model
responsibilities (`cfg["federated_raci"]`):
- Every row in the RACI matrix assigns **exactly one human Accountable (`A`)** whose
  accountability scope matches the row's scope (`GROUP` or ISO country code such as
  `AE`, `TR`).
- **Model and automation actors are NEVER Accountable** (`model_accountable_forbidden` /
  `non_human_accountable_forbidden`), and disguising a model/LLM/agent/bot stakeholder as
  `kind="human"` fails closed (`disguised_model_as_human`).
- **Reviewed by owner before any article use**: `assert_article_use_authorized()` refuses
  any article or external publication use until single-loader config enables
  `owner_review_status == "reviewed_by_owner"` + `allow_article_use == True` AND a
  non-self-approved human `owner` review sign-off matching `raci_sha256` is verified.
- Persists deterministic SHA-256 RACI packs, rendered Markdown charts, and a bounded
  hash-chained local audit trail within a strict zero-network I/O budget.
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

RACI_PACK_SCHEMA_VERSION = "federated-target-raci-v1"
GENESIS_HASH = "0" * 64
VALID_STAKEHOLDER_KINDS = frozenset({"human", "model", "automation"})
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_NON_HUMAN_TOKEN_RE = re.compile(r"(?:^|[_.\-\s])(?:model|llm|agent|bot|worker|qwen|lora)(?:$|[_.\-\s])", re.IGNORECASE)

DEFAULT_FEDERATED_RACI_STAKEHOLDERS: dict[str, dict[str, str]] = {
    "group_sovereignty_owner": {
        "kind": "human",
        "scope": "GROUP",
        "role_title": "Group Data-Sovereignty Owner",
    },
    "group_platform_engineering_lead": {
        "kind": "human",
        "scope": "GROUP",
        "role_title": "Group Platform Engineering Lead",
    },
    "group_security_officer": {
        "kind": "human",
        "scope": "GROUP",
        "role_title": "Group Security and Compliance Officer",
    },
    "country_sovereignty_officer_ae": {
        "kind": "human",
        "scope": "AE",
        "role_title": "AE Country Data-Sovereignty Officer",
    },
    "country_engineering_lead_ae": {
        "kind": "human",
        "scope": "AE",
        "role_title": "AE Country Engineering Lead",
    },
    "country_sovereignty_officer_tr": {
        "kind": "human",
        "scope": "TR",
        "role_title": "TR Country Data-Sovereignty Officer",
    },
    "country_engineering_lead_tr": {
        "kind": "human",
        "scope": "TR",
        "role_title": "TR Country Engineering Lead",
    },
    "federated_aggregator_worker": {
        "kind": "automation",
        "scope": "GROUP",
        "role_title": "Temporal Federated Aggregation Pipeline",
    },
    "decision_llm_model": {
        "kind": "model",
        "scope": "GROUP",
        "role_title": "Decision-Layer LLM Adapter Artifact",
    },
}

DEFAULT_FEDERATED_RACI_ROWS: list[dict[str, Any]] = [
    {
        "row_id": "grp-01-federated-policy-and-schema",
        "scope": "GROUP",
        "activity": "Group federated LoRA schema, aggregation policy, and cross-border raw-data prohibition",
        "accountable": ["group_sovereignty_owner"],
        "responsible": ["group_platform_engineering_lead"],
        "consulted": ["group_security_officer", "country_sovereignty_officer_ae", "country_sovereignty_officer_tr"],
        "informed": ["country_engineering_lead_ae", "country_engineering_lead_tr"],
    },
    {
        "row_id": "grp-02-signed-adapter-aggregation-and-audit",
        "scope": "GROUP",
        "activity": "Cryptographic manifest verification, sample-weighted FedAvg, and group audit chain",
        "accountable": ["group_platform_engineering_lead"],
        "responsible": ["group_platform_engineering_lead", "federated_aggregator_worker"],
        "consulted": ["group_security_officer"],
        "informed": ["group_sovereignty_owner", "decision_llm_model"],
    },
    {
        "row_id": "grp-03-owner-review-and-article-publication-gate",
        "scope": "GROUP",
        "activity": "Owner governance review sign-off prior to any external article or report citation",
        "accountable": ["group_sovereignty_owner"],
        "responsible": ["group_platform_engineering_lead"],
        "consulted": ["group_security_officer", "country_sovereignty_officer_ae", "country_sovereignty_officer_tr"],
        "informed": ["country_engineering_lead_ae", "country_engineering_lead_tr"],
    },
    {
        "row_id": "ae-01-in-country-raw-data-and-active-active-pair",
        "scope": "AE",
        "activity": "AE raw decision-data residency and synchronous in-country active-active replication",
        "accountable": ["country_sovereignty_officer_ae"],
        "responsible": ["country_engineering_lead_ae"],
        "consulted": ["group_security_officer"],
        "informed": ["group_sovereignty_owner"],
    },
    {
        "row_id": "ae-02-local-anonymization-and-partition-lora-training",
        "scope": "AE",
        "activity": "AE on-partition anonymization, leak scan, and local LoRA adapter derivation",
        "accountable": ["country_engineering_lead_ae"],
        "responsible": ["country_engineering_lead_ae"],
        "consulted": ["country_sovereignty_officer_ae", "group_security_officer"],
        "informed": ["decision_llm_model"],
    },
    {
        "row_id": "ae-03-outbound-adapter-manifest-signing-and-release",
        "scope": "AE",
        "activity": "AE zero-raw-record boundary check and HMAC-SHA256 adapter manifest release approval",
        "accountable": ["country_sovereignty_officer_ae"],
        "responsible": ["country_engineering_lead_ae"],
        "consulted": ["group_security_officer"],
        "informed": ["group_platform_engineering_lead", "federated_aggregator_worker"],
    },
    {
        "row_id": "tr-01-in-country-raw-data-and-active-active-pair",
        "scope": "TR",
        "activity": "TR raw decision-data residency and synchronous in-country active-active replication",
        "accountable": ["country_sovereignty_officer_tr"],
        "responsible": ["country_engineering_lead_tr"],
        "consulted": ["group_security_officer"],
        "informed": ["group_sovereignty_owner"],
    },
    {
        "row_id": "tr-02-local-anonymization-and-partition-lora-training",
        "scope": "TR",
        "activity": "TR on-partition anonymization, leak scan, and local LoRA adapter derivation",
        "accountable": ["country_engineering_lead_tr"],
        "responsible": ["country_engineering_lead_tr"],
        "consulted": ["country_sovereignty_officer_tr", "group_security_officer"],
        "informed": ["decision_llm_model"],
    },
    {
        "row_id": "tr-03-outbound-adapter-manifest-signing-and-release",
        "scope": "TR",
        "activity": "TR zero-raw-record boundary check and HMAC-SHA256 adapter manifest release approval",
        "accountable": ["country_sovereignty_officer_tr"],
        "responsible": ["country_engineering_lead_tr"],
        "consulted": ["group_security_officer"],
        "informed": ["group_platform_engineering_lead", "federated_aggregator_worker"],
    },
]


class FederatedRaciError(RuntimeError):
    """Fail-closed error raised on model accountability, missing/duplicate A, scope mismatch, unreviewed article use, or tamper."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"federated RACI governance check failed ({self.reason_code})")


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


def _validate_pack_id(pack_id: str) -> str:
    val = str(pack_id or "").strip()
    if not _SAFE_ID_RE.match(val) or ".." in val:
        raise FederatedRaciError("invalid_pack_id", f"unsafe or empty pack_id: {pack_id!r}")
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
        raise FederatedRaciError(
            "io_budget_exceeded",
            f"federated RACI I/O budget exceeded: usage={usage} budget={dict(io_budget)}",
        )
    return usage


def render_markdown_raci_table(rows: Sequence[Mapping[str, Any]]) -> str:
    """Render a deterministic Markdown RACI chart showing the single human Accountable per row."""
    lines = [
        "| Row ID | Scope | Governance Activity | Accountable (Human) | Responsible | Consulted | Informed |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            "| `{row_id}` | `{scope}` | {act} | `{acc}` | {resp} | {cons} | {inf} |".format(
                row_id=row["row_id"],
                scope=row["scope"],
                act=row["activity"],
                acc=row["accountable"][0],
                resp=", ".join(f"`{x}`" for x in row["responsible"]),
                cons=", ".join(f"`{x}`" for x in row["consulted"]) or "-",
                inf=", ".join(f"`{x}`" for x in row["informed"]) or "-",
            )
        )
    return "\n".join(lines)


def validate_raci_matrix(
    raci_cfg: Mapping[str, Any],
    *,
    stakeholders: Mapping[str, Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Validate group + country RACI stakeholders and rows fail-closed."""
    if (
        raci_cfg.get("enabled") is not True
        or raci_cfg.get("forbid_model_accountable") is not True
        or raci_cfg.get("require_single_human_accountable_per_row") is not True
    ):
        raise FederatedRaciError("raci_policy_disabled", "federated_raci policy invariants must stay enabled")

    required_countries = [str(c).strip().upper() for c in (raci_cfg.get("required_countries") or [])]
    allowed_scopes = {"GROUP", *required_countries}

    if not isinstance(stakeholders, Mapping) or len(stakeholders) == 0:
        raise FederatedRaciError("empty_stakeholders", "stakeholders mapping must not be empty")
    if not isinstance(rows, Sequence) or len(rows) == 0:
        raise FederatedRaciError("empty_raci_rows", "RACI rows must be a non-empty sequence")

    norm_stakeholders: dict[str, dict[str, str]] = {}
    for raw_id, meta in stakeholders.items():
        sid = str(raw_id or "").strip()
        kind = str(meta.get("kind") or "").strip().lower()
        scope = str(meta.get("scope") or "").strip().upper()
        title = _mask(str(meta.get("role_title") or "").strip())
        if not sid or kind not in VALID_STAKEHOLDER_KINDS or scope not in allowed_scopes or not title:
            raise FederatedRaciError(
                "invalid_stakeholder_definition",
                f"invalid stakeholder definition for {sid!r}",
            )
        if kind == "human" and (_NON_HUMAN_TOKEN_RE.search(sid) or _NON_HUMAN_TOKEN_RE.search(title)):
            raise FederatedRaciError(
                "disguised_model_as_human",
                f"stakeholder {sid!r} ({title!r}) carries model/agent/bot identifiers and cannot be declared human",
            )
        norm_stakeholders[sid] = {"kind": kind, "role_title": title, "scope": scope}

    seen_row_ids: set[str] = set()
    scopes_seen: set[str] = set()
    norm_rows: list[dict[str, Any]] = []

    for raw_row in rows:
        row_id = str(raw_row.get("row_id") or "").strip()
        scope = str(raw_row.get("scope") or "").strip().upper()
        activity_desc = _mask(str(raw_row.get("activity") or "").strip())
        if not _SAFE_ID_RE.match(row_id) or scope not in allowed_scopes or len(activity_desc) < 6:
            raise FederatedRaciError("invalid_raci_row", f"invalid RACI row metadata for {row_id!r}")
        if row_id in seen_row_ids:
            raise FederatedRaciError("duplicate_row_id", f"duplicate RACI row_id: {row_id!r}")
        seen_row_ids.add(row_id)

        acc_list = [str(a).strip() for a in (raw_row.get("accountable") or []) if str(a).strip()]
        resp_list = [str(a).strip() for a in (raw_row.get("responsible") or []) if str(a).strip()]
        cons_list = [str(a).strip() for a in (raw_row.get("consulted") or []) if str(a).strip()]
        inf_list = [str(a).strip() for a in (raw_row.get("informed") or []) if str(a).strip()]

        for actor_id in (*acc_list, *resp_list, *cons_list, *inf_list):
            if actor_id not in norm_stakeholders:
                raise FederatedRaciError(
                    "unknown_stakeholder",
                    f"row {row_id!r} references unregistered stakeholder {actor_id!r}",
                )

        if len(acc_list) == 0:
            raise FederatedRaciError("missing_accountable", f"row {row_id!r} has zero Accountable actors")
        if len(acc_list) > 1:
            raise FederatedRaciError(
                "multiple_accountable_forbidden",
                f"row {row_id!r} must assign exactly 1 human Accountable, got {acc_list}",
            )

        acc_actor = acc_list[0]
        acc_meta = norm_stakeholders[acc_actor]
        if acc_meta["kind"] == "model":
            raise FederatedRaciError(
                "model_accountable_forbidden",
                f"row {row_id!r} assigns model {acc_actor!r} as Accountable; models are never Accountable",
            )
        if acc_meta["kind"] != "human":
            raise FederatedRaciError(
                "non_human_accountable_forbidden",
                f"row {row_id!r} assigns non-human {acc_actor!r} ({acc_meta['kind']}) as Accountable",
            )
        if acc_meta["scope"] != scope:
            raise FederatedRaciError(
                "cross_scope_accountable_mismatch",
                f"row {row_id!r} scope {scope!r} requires Accountable with matching scope, got {acc_actor!r} ({acc_meta['scope']!r})",
            )

        if len(resp_list) == 0:
            raise FederatedRaciError("missing_responsible", f"row {row_id!r} requires at least 1 Responsible actor")

        scopes_seen.add(scope)
        norm_rows.append(
            {
                "accountable": [acc_actor],
                "accountable_kind": "human",
                "activity": activity_desc,
                "consulted": sorted(dict.fromkeys(cons_list)),
                "informed": sorted(dict.fromkeys(inf_list)),
                "responsible": list(dict.fromkeys(resp_list)),
                "row_id": row_id,
                "scope": scope,
            }
        )

    missing_scopes = sorted(allowed_scopes - scopes_seen)
    if missing_scopes:
        raise FederatedRaciError(
            "scope_coverage_incomplete",
            f"RACI matrix must include GROUP and every configured country; missing scopes: {missing_scopes}",
        )

    return {
        "human_accountable_every_row": True,
        "markdown_table": render_markdown_raci_table(norm_rows),
        "model_accountable_count": 0,
        "row_count": len(norm_rows),
        "rows": norm_rows,
        "scopes_covered": sorted(scopes_seen),
        "stakeholders": dict(sorted(norm_stakeholders.items())),
    }


def _append_audit_entry(audit_path: pathlib.Path, *, payload: dict[str, Any]) -> tuple[int, int]:
    """Append one hash-chained audit record using bounded backward tail read; return (reads, writes)."""
    reads = 0
    prev_hash = GENESIS_HASH
    if audit_path.is_file():
        reads += 1
        last_line = read_last_nonempty_line(audit_path)
        if last_line:
            last_obj = json.loads(last_line)
            prev_hash = str(last_obj.get("entry_sha256") or GENESIS_HASH)
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    record_body = {**payload, "prev_entry_sha256": prev_hash}
    entry_sha = _sha256_canonical(record_body)
    full_entry = {**record_body, "entry_sha256": entry_sha}
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(full_entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n")
    return reads, 1


def evaluate_and_store_raci_pack(
    raci_cfg: Mapping[str, Any],
    *,
    pack_id: str,
    stakeholders: Mapping[str, Mapping[str, Any]],
    rows: Sequence[Mapping[str, Any]],
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Validate and atomically store a group + country federated RACI pack locally."""
    rbac.require_role(dict(actor) if actor else None, "federated.raci.evaluate")
    t0 = time.monotonic()
    clean_id = _validate_pack_id(pack_id)
    validated = validate_raci_matrix(raci_cfg, stakeholders=stakeholders, rows=rows)

    owner_status = str(raci_cfg.get("owner_review_status") or "pending_owner_review")
    article_allowed = bool(raci_cfg.get("allow_article_use") is True and owner_status == "reviewed_by_owner")

    core_matrix_digest = _sha256_canonical(
        {"rows": validated["rows"], "stakeholders": validated["stakeholders"]}
    )
    reads = 0
    writes = 0
    pack_path = pathlib.Path(str(raci_cfg["packs_dir"])) / clean_id / "raci_pack.json"

    if pack_path.is_file():
        reads += 1
        existing = json.loads(pack_path.read_text(encoding="utf-8"))
        if existing.get("matrix_sha256") == core_matrix_digest:
            usage = _enforce_io_budget(
                raci_cfg["io_budget"],
                reads=reads,
                writes=0,
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
            replay = dict(existing)
            replay["idempotent_replay"] = True
            replay["io_usage"] = usage
            return replay
        raise FederatedRaciError(
            "conflicting_pack_id_payload",
            f"pack_id {clean_id!r} already exists with a different RACI matrix digest",
        )

    actor_role = _mask(str((actor or {}).get("role") or "unknown"))
    pack_body: dict[str, Any] = {
        "actor_role": actor_role,
        "article_use_allowed": article_allowed,
        "human_accountable_every_row": True,
        "markdown_table": validated["markdown_table"],
        "matrix_sha256": core_matrix_digest,
        "model_accountable_count": 0,
        "owner_review_status": owner_status,
        "pack_id": clean_id,
        "pack_path": str(pack_path),
        "row_count": validated["row_count"],
        "rows": validated["rows"],
        "schema_version": RACI_PACK_SCHEMA_VERSION,
        "scopes_covered": validated["scopes_covered"],
        "stakeholders": validated["stakeholders"],
        "status": "verified_human_accountable",
    }
    raci_sha = _sha256_canonical(pack_body)
    stored_doc = {**pack_body, "raci_sha256": raci_sha}
    _atomic_write_bytes(pack_path, _canonical_bytes(stored_doc))
    writes += 1

    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(raci_cfg["audit_log"])),
        payload={
            "actor_role": actor_role,
            "article_use_allowed": article_allowed,
            "event": "federated_raci_pack_verified",
            "model_accountable_count": 0,
            "owner_review_status": owner_status,
            "pack_id": clean_id,
            "raci_sha256": raci_sha,
            "row_count": validated["row_count"],
            "scopes_covered": validated["scopes_covered"],
            "timestamp_utc": _utc_now_iso(),
        },
    )
    reads += audit_reads
    writes += audit_writes

    usage = _enforce_io_budget(
        raci_cfg["io_budget"],
        reads=reads,
        writes=writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    result = dict(stored_doc)
    result["idempotent_replay"] = False
    result["io_usage"] = usage
    return result


def read_raci_pack(
    raci_cfg: Mapping[str, Any],
    *,
    pack_id: str,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read and SHA-256-verify a stored federated target RACI pack within I/O budget."""
    rbac.require_role(dict(actor) if actor else None, "federated.raci.read")
    t0 = time.monotonic()
    clean_id = _validate_pack_id(pack_id)
    pack_path = pathlib.Path(str(raci_cfg["packs_dir"])) / clean_id / "raci_pack.json"
    if not pack_path.is_file():
        raise FederatedRaciError("raci_pack_not_found", f"RACI pack not found for {clean_id!r}")

    doc = json.loads(pack_path.read_text(encoding="utf-8"))
    recorded_sha = str(doc.get("raci_sha256") or "")
    body = {k: v for k, v in doc.items() if k != "raci_sha256"}
    if not hmac.compare_digest(recorded_sha, _sha256_canonical(body)):
        raise FederatedRaciError("raci_pack_tampered", f"tampered RACI pack detected for {clean_id!r}")

    usage = _enforce_io_budget(
        raci_cfg["io_budget"],
        reads=1,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    out = dict(doc)
    out["io_usage"] = usage
    return out


def assert_article_use_authorized(
    raci_cfg: Mapping[str, Any],
    *,
    pack_id: str,
    owner_review: Mapping[str, Any] | None,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Enforce that the federated RACI chart is reviewed by the human owner before any article use."""
    rbac.require_role(dict(actor) if actor else None, "federated.raci.article_use")
    t0 = time.monotonic()

    if raci_cfg.get("allow_article_use") is not True or raci_cfg.get("owner_review_status") != "reviewed_by_owner":
        raise FederatedRaciError(
            "owner_review_pending",
            "federated RACI chart cannot be used in articles before explicit owner review",
        )

    stored = read_raci_pack(raci_cfg, pack_id=pack_id, actor=actor)
    reads = 1

    review = dict(owner_review or {})
    reviewer = str(review.get("reviewed_by") or "").strip()
    reviewer_role = str(review.get("reviewed_by_role") or "").strip()
    reviewer_kind = str(review.get("reviewer_kind") or "").strip().lower()
    decision = str(review.get("decision") or "").strip()
    reviewed_sha = str(review.get("raci_sha256") or "").strip().lower()
    caller_user = str((actor or {}).get("user") or "").strip()

    if reviewer_kind != "human" or _NON_HUMAN_TOKEN_RE.search(reviewer):
        raise FederatedRaciError(
            "model_reviewer_forbidden",
            "owner review sign-off for article use must come from a human owner, never a model",
        )
    if not reviewer or reviewer == caller_user:
        raise FederatedRaciError(
            "self_review_forbidden",
            "requesting actor cannot self-approve owner review for article use",
        )
    if reviewer_role != "owner" or decision != "approved_for_article_use":
        raise FederatedRaciError(
            "invalid_owner_review",
            "article use requires reviewed_by_role='owner' and decision='approved_for_article_use'",
        )
    if not hmac.compare_digest(reviewed_sha, str(stored["raci_sha256"])):
        raise FederatedRaciError(
            "review_digest_mismatch",
            "owner review sign-off digest does not match stored raci_sha256",
        )

    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(raci_cfg["audit_log"])),
        payload={
            "actor_role": _mask(str((actor or {}).get("role") or "unknown")),
            "event": "federated_raci_article_use_authorized",
            "pack_id": stored["pack_id"],
            "raci_sha256": stored["raci_sha256"],
            "reviewed_by_role": "owner",
            "reviewer_kind": "human",
            "timestamp_utc": _utc_now_iso(),
        },
    )
    reads += audit_reads
    usage = _enforce_io_budget(
        raci_cfg["io_budget"],
        reads=reads,
        writes=audit_writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {
        "article_use_authorized": True,
        "io_usage": usage,
        "pack_id": stored["pack_id"],
        "raci_sha256": stored["raci_sha256"],
        "reviewed_by_role": "owner",
    }


def verify_audit_chain(raci_cfg: Mapping[str, Any], *, actor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Stream-verify the local federated RACI audit log hash chain within I/O budget."""
    rbac.require_role(dict(actor) if actor else None, "federated.raci.read")
    t0 = time.monotonic()
    audit_path = pathlib.Path(str(raci_cfg["audit_log"]))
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
                raise FederatedRaciError(
                    "audit_chain_tampered",
                    f"tampered federated RACI audit log at entry {count + 1}",
                )
            expected_prev = actual_sha
            count += 1
    usage = _enforce_io_budget(
        raci_cfg["io_budget"],
        reads=reads,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {"valid": True, "entries": count, "head_sha256": expected_prev, "io_usage": usage}


@activity.defn(name="evaluate_federated_raci_activity")
async def evaluate_federated_raci_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity validating and persisting the federated target group + country RACI pack."""
    return evaluate_and_store_raci_pack(
        payload["raci_cfg"],
        pack_id=str(payload["pack_id"]),
        stakeholders=dict(payload["stakeholders"]),
        rows=list(payload["rows"]),
        actor=payload.get("actor"),
    )


@workflow.defn(name="FederatedTargetRaciWorkflow")
class FederatedTargetRaciWorkflow:
    """Deterministic Temporal workflow orchestrating federated target RACI verification (ORCH-46)."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            evaluate_federated_raci_activity,
            payload,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
