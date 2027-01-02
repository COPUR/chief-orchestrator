"""ORCH-45 ([DM-SOV 11/14]): Active-active in-country synchronous raw-data replication check.

Trace: ORCH-45 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-45
Gherkin: features/backlog/orch_45.feature

Confirms synchronous replication of raw data stays strictly inside each country's
configured active-active pair (`cfg["in_country_replication"]`):
- Replication topology is loaded exclusively from the single configuration loader.
- Fails closed whenever any replication target is outside the source country (including
  spoofed domestic country labels pointing to foreign or unregistered nodes/zones),
  uses asynchronous/non-quorum replication, lacks TLS in transit, exceeds the configured
  synchronous lag budget, loops to itself, or omits either direction of a country's
  active-active pair.
- Persists tamper-evident, deterministic SHA-256 local evidence packs and an append-only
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

EVIDENCE_SCHEMA_VERSION = "in-country-replication-evidence-v1"
GENESIS_HASH = "0" * 64
SYNCHRONOUS_MODES = frozenset({"synchronous", "sync_quorum"})
_SAFE_CHECK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_ISO_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")


class InCountryReplicationError(RuntimeError):
    """Fail-closed error raised on out-of-country targets, non-synchronous links, tamper, or budget breaches."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"in-country replication check failed ({self.reason_code})")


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


def _validate_check_id(check_id: str) -> str:
    val = str(check_id or "").strip()
    if not _SAFE_CHECK_ID_RE.match(val) or ".." in val:
        raise InCountryReplicationError("invalid_check_id", f"unsafe or empty check_id: {check_id!r}")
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
        raise InCountryReplicationError(
            "io_budget_exceeded",
            f"in-country replication check I/O budget exceeded: usage={usage} budget={dict(io_budget)}",
        )
    return usage


def index_topology(rep_cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Validate runtime policy flags and index configured per-country active-active pairs."""
    if (
        rep_cfg.get("enabled") is not True
        or rep_cfg.get("require_synchronous_mode") is not True
        or rep_cfg.get("forbid_cross_country_raw_replication") is not True
    ):
        raise InCountryReplicationError(
            "replication_policy_disabled",
            "in_country_replication policy flags must all stay enabled",
        )

    pairs = rep_cfg.get("country_pairs")
    if not isinstance(pairs, list) or not pairs:
        raise InCountryReplicationError("invalid_topology_config", "country_pairs must be a non-empty list")

    countries: dict[str, dict[str, Any]] = {}
    node_to_country: dict[str, str] = {}
    zone_to_country: dict[str, str] = {}
    canonical_pairs: list[dict[str, Any]] = []

    for pair in pairs:
        cc = str(pair.get("country") or "").strip()
        sa = dict(pair["site_a"])
        sb = dict(pair["site_b"])
        allowed_zones = [str(z).strip() for z in pair.get("allowed_zones") or []]
        node_a = str(sa["node_id"]).strip()
        node_b = str(sb["node_id"]).strip()
        zone_a = str(sa["zone"]).strip()
        zone_b = str(sb["zone"]).strip()
        if str(sa.get("country") or "").strip() != cc or str(sb.get("country") or "").strip() != cc:
            raise InCountryReplicationError(
                "cross_country_replication_target",
                f"configured active-active site country mismatch inside country {cc!r}",
            )
        countries[cc] = {
            "country": cc,
            "site_a_node": node_a,
            "site_a_zone": zone_a,
            "site_b_node": node_b,
            "site_b_zone": zone_b,
            "pair_nodes": frozenset({node_a, node_b}),
            "allowed_zones": frozenset(allowed_zones),
            "expected_directions": frozenset({(node_a, node_b), (node_b, node_a)}),
        }
        node_to_country[node_a] = cc
        node_to_country[node_b] = cc
        for z in allowed_zones:
            zone_to_country[z] = cc
        canonical_pairs.append(
            {
                "allowed_zones": sorted(allowed_zones),
                "country": cc,
                "site_a": {"country": cc, "node_id": node_a, "zone": zone_a},
                "site_b": {"country": cc, "node_id": node_b, "zone": zone_b},
            }
        )

    canonical_pairs.sort(key=lambda item: item["country"])
    return {
        "countries": countries,
        "node_to_country": node_to_country,
        "zone_to_country": zone_to_country,
        "canonical_pairs": canonical_pairs,
        "topology_sha256": _sha256_canonical(canonical_pairs),
    }


def evaluate_replication_topology_and_links(
    rep_cfg: Mapping[str, Any],
    *,
    replication_links: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Verify every raw-data replication link stays synchronous and inside its country's active-active pair."""
    topo = index_topology(rep_cfg)
    if not isinstance(replication_links, Sequence) or len(replication_links) == 0:
        raise InCountryReplicationError("empty_replication_links", "replication_links must be a non-empty sequence")

    allowed_modes = {str(m).strip() for m in (rep_cfg.get("allowed_replication_modes") or [])}
    max_lag_ms = float(rep_cfg.get("max_sync_lag_ms", 50))
    countries = topo["countries"]
    node_to_country = topo["node_to_country"]
    zone_to_country = topo["zone_to_country"]

    observed_directions: dict[str, set[tuple[str, str]]] = {cc: set() for cc in countries}
    normalized_links: list[dict[str, Any]] = []

    for raw_link in replication_links:
        link_id = _mask(str(raw_link.get("link_id") or "").strip())
        data_cls = str(raw_link.get("data_classification") or "").strip()
        if not link_id or data_cls != "raw_data":
            raise InCountryReplicationError(
                "invalid_link_metadata",
                f"replication link requires non-empty link_id and data_classification='raw_data': {link_id!r}",
            )

        src_cc = str(raw_link.get("source_country") or "").strip().upper()
        tgt_cc = str(raw_link.get("target_country") or "").strip().upper()
        src_node = str(raw_link.get("source_node_id") or "").strip()
        tgt_node = str(raw_link.get("target_node_id") or "").strip()
        src_zone = str(raw_link.get("source_zone") or "").strip()
        tgt_zone = str(raw_link.get("target_zone") or "").strip()

        if not _ISO_COUNTRY_RE.match(src_cc) or src_cc not in countries:
            raise InCountryReplicationError(
                "unconfigured_country",
                f"link {link_id!r} source_country {src_cc!r} is not in configured country_pairs",
            )

        if tgt_cc != src_cc:
            raise InCountryReplicationError(
                "cross_country_replication_target",
                f"link {link_id!r} replicates raw data outside country {src_cc!r} to {tgt_cc!r}",
            )

        # Detect spoofed domestic target_country pointing to another configured country's node or zone
        tgt_node_owner = node_to_country.get(tgt_node)
        tgt_zone_owner = zone_to_country.get(tgt_zone)
        if (tgt_node_owner is not None and tgt_node_owner != src_cc) or (
            tgt_zone_owner is not None and tgt_zone_owner != src_cc
        ):
            raise InCountryReplicationError(
                "cross_country_replication_target",
                f"link {link_id!r} target ({tgt_node!r}, {tgt_zone!r}) belongs to another country outside {src_cc!r}",
            )

        country_spec = countries[src_cc]
        if tgt_node not in country_spec["pair_nodes"] or tgt_zone not in country_spec["allowed_zones"]:
            raise InCountryReplicationError(
                "outside_country_active_active_pair",
                f"link {link_id!r} target ({tgt_node!r}, {tgt_zone!r}) is outside {src_cc!r} active-active pair",
            )

        if src_node not in country_spec["pair_nodes"] or src_zone not in country_spec["allowed_zones"]:
            raise InCountryReplicationError(
                "outside_country_active_active_pair",
                f"link {link_id!r} source ({src_node!r}, {src_zone!r}) is outside {src_cc!r} active-active pair",
            )

        if src_node == tgt_node:
            raise InCountryReplicationError(
                "self_loop_not_active_active",
                f"link {link_id!r} replicates {src_node!r} to itself instead of its active-active peer",
            )

        mode = str(raw_link.get("replication_mode") or "").strip()
        ack_quorum = raw_link.get("ack_quorum")
        if mode not in allowed_modes or mode not in SYNCHRONOUS_MODES or ack_quorum is not True:
            raise InCountryReplicationError(
                "asynchronous_raw_replication_forbidden",
                f"link {link_id!r} must use synchronous quorum replication, got mode={mode!r} ack_quorum={ack_quorum!r}",
            )

        if raw_link.get("tls_in_transit") is not True:
            raise InCountryReplicationError(
                "unencrypted_replication_link",
                f"link {link_id!r} must enforce tls_in_transit=True",
            )

        lag = raw_link.get("replication_lag_ms")
        if isinstance(lag, bool) or not isinstance(lag, (int, float)) or float(lag) < 0 or float(lag) > max_lag_ms:
            raise InCountryReplicationError(
                "sync_lag_budget_exceeded",
                f"link {link_id!r} replication_lag_ms={lag!r} exceeds configured budget {max_lag_ms}ms",
            )

        direction = (src_node, tgt_node)
        if direction in observed_directions[src_cc]:
            raise InCountryReplicationError(
                "duplicate_replication_link",
                f"duplicate active-active replication link for {src_cc!r} direction {direction}",
            )
        observed_directions[src_cc].add(direction)

        normalized_links.append(
            {
                "ack_quorum": True,
                "country": src_cc,
                "data_classification": "raw_data",
                "link_id": link_id,
                "replication_lag_ms": round(float(lag), 3),
                "replication_mode": mode,
                "source_node_id": src_node,
                "source_zone": src_zone,
                "target_node_id": tgt_node,
                "target_zone": tgt_zone,
                "tls_in_transit": True,
            }
        )

    per_country_status: dict[str, dict[str, Any]] = {}
    for cc in sorted(countries):
        spec = countries[cc]
        if observed_directions[cc] != spec["expected_directions"]:
            raise InCountryReplicationError(
                "incomplete_active_active_pair",
                f"country {cc!r} active-active pair requires bidirectional synchronous links {sorted(spec['expected_directions'])}",
            )
        per_country_status[cc] = {
            "bidirectional_active_active": True,
            "in_country_only": True,
            "site_a_node": spec["site_a_node"],
            "site_b_node": spec["site_b_node"],
            "verified_directions": [f"{a}->{b}" for a, b in sorted(observed_directions[cc])],
        }

    normalized_links.sort(key=lambda item: (item["country"], item["source_node_id"], item["target_node_id"]))
    return {
        "all_synchronous": True,
        "countries_verified": sorted(countries),
        "cross_country_targets_detected": 0,
        "links": normalized_links,
        "links_sha256": _sha256_canonical(normalized_links),
        "links_verified": len(normalized_links),
        "per_country_status": per_country_status,
        "topology_sha256": topo["topology_sha256"],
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


def verify_and_store_replication_evidence(
    rep_cfg: Mapping[str, Any],
    *,
    check_id: str,
    replication_links: Sequence[Mapping[str, Any]],
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Verify in-country active-active synchronous replication and store tamper-evident local evidence."""
    rbac.require_role(dict(actor) if actor else None, "replication.sovereignty.check")
    t0 = time.monotonic()
    clean_id = _validate_check_id(check_id)
    evaluation = evaluate_replication_topology_and_links(rep_cfg, replication_links=replication_links)

    reads = 0
    writes = 0
    evidence_path = pathlib.Path(str(rep_cfg["evidence_dir"])) / clean_id / "replication_evidence.json"

    if evidence_path.is_file():
        reads += 1
        existing = json.loads(evidence_path.read_text(encoding="utf-8"))
        if (
            existing.get("topology_sha256") == evaluation["topology_sha256"]
            and existing.get("links_sha256") == evaluation["links_sha256"]
        ):
            usage = _enforce_io_budget(
                rep_cfg["io_budget"],
                reads=reads,
                writes=0,
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
            replay = dict(existing)
            replay["idempotent_replay"] = True
            replay["io_usage"] = usage
            return replay
        raise InCountryReplicationError(
            "conflicting_check_id_payload",
            f"check_id {clean_id!r} already exists with different topology or link digests",
        )

    actor_role = _mask(str((actor or {}).get("role") or "unknown"))
    evidence_body: dict[str, Any] = {
        "actor_role": actor_role,
        "all_synchronous": evaluation["all_synchronous"],
        "check_id": clean_id,
        "countries_verified": evaluation["countries_verified"],
        "cross_country_targets_detected": 0,
        "evidence_path": str(evidence_path),
        "links": evaluation["links"],
        "links_sha256": evaluation["links_sha256"],
        "links_verified": evaluation["links_verified"],
        "per_country_status": evaluation["per_country_status"],
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "status": "verified_in_country",
        "topology_sha256": evaluation["topology_sha256"],
    }
    evidence_sha = _sha256_canonical(evidence_body)
    stored_doc = {**evidence_body, "evidence_sha256": evidence_sha}
    _atomic_write_bytes(evidence_path, _canonical_bytes(stored_doc))
    writes += 1

    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(rep_cfg["audit_log"])),
        payload={
            "actor_role": actor_role,
            "check_id": clean_id,
            "countries_verified": evaluation["countries_verified"],
            "cross_country_targets_detected": 0,
            "event": "in_country_replication_verified",
            "evidence_sha256": evidence_sha,
            "links_sha256": evaluation["links_sha256"],
            "links_verified": evaluation["links_verified"],
            "timestamp_utc": _utc_now_iso(),
            "topology_sha256": evaluation["topology_sha256"],
        },
    )
    reads += audit_reads
    writes += audit_writes

    usage = _enforce_io_budget(
        rep_cfg["io_budget"],
        reads=reads,
        writes=writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    result = dict(stored_doc)
    result["idempotent_replay"] = False
    result["io_usage"] = usage
    return result


def read_replication_evidence(
    rep_cfg: Mapping[str, Any],
    *,
    check_id: str,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read and integrity-verify a stored in-country replication evidence pack within I/O budget."""
    rbac.require_role(dict(actor) if actor else None, "replication.sovereignty.read")
    t0 = time.monotonic()
    clean_id = _validate_check_id(check_id)
    evidence_path = pathlib.Path(str(rep_cfg["evidence_dir"])) / clean_id / "replication_evidence.json"
    if not evidence_path.is_file():
        raise InCountryReplicationError("evidence_not_found", f"evidence pack not found for {clean_id!r}")

    doc = json.loads(evidence_path.read_text(encoding="utf-8"))
    recorded_sha = str(doc.get("evidence_sha256") or "")
    body = {k: v for k, v in doc.items() if k != "evidence_sha256"}
    if not hmac.compare_digest(recorded_sha, _sha256_canonical(body)):
        raise InCountryReplicationError(
            "evidence_tampered",
            f"stored replication evidence digest mismatch for {clean_id!r}",
        )
    usage = _enforce_io_budget(
        rep_cfg["io_budget"],
        reads=1,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    out = dict(doc)
    out["io_usage"] = usage
    return out


def verify_audit_chain(rep_cfg: Mapping[str, Any], *, actor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Stream-verify the local in-country replication audit log hash chain within I/O budget."""
    rbac.require_role(dict(actor) if actor else None, "replication.sovereignty.read")
    t0 = time.monotonic()
    audit_path = pathlib.Path(str(rep_cfg["audit_log"]))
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
                raise InCountryReplicationError(
                    "audit_chain_tampered",
                    f"tampered in-country replication audit log at entry {count + 1}",
                )
            expected_prev = actual_sha
            count += 1
    usage = _enforce_io_budget(
        rep_cfg["io_budget"],
        reads=reads,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {"valid": True, "entries": count, "head_sha256": expected_prev, "io_usage": usage}


@activity.defn(name="verify_in_country_replication_activity")
async def verify_in_country_replication_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity verifying active-active in-country synchronous raw-data replication."""
    return verify_and_store_replication_evidence(
        payload["rep_cfg"],
        check_id=str(payload["check_id"]),
        replication_links=list(payload["replication_links"]),
        actor=payload.get("actor"),
    )


@workflow.defn(name="InCountryReplicationCheckWorkflow")
class InCountryReplicationCheckWorkflow:
    """Deterministic Temporal workflow orchestrating active-active in-country replication checks (ORCH-45)."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            verify_in_country_replication_activity,
            payload,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
