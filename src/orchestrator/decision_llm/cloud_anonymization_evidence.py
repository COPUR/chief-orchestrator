"""ORCH-42 ([DM-SOV 8/14]): Evidence pack for the cloud anonymization run & article-claim gate.

Trace: ORCH-42 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-42
Gherkin: features/backlog/orch_42.feature

Evaluates and records verifiable evidence from real run records, train logs, upload
scripts, and EL-86 / EL-122 artifacts across all six mandatory sovereignty controls:
  1. secret_file_exclusion
  2. exact_uploaded_file_list
  3. transport_security
  4. runtime_teardown
  5. no_data_left_behind
  6. owner_only_access

Every control is marked strictly `evidenced` or `not_evidenced` (failing closed on
missing proof artifacts, malformed SHA-256 digests, or unknown controls), persisted as
a masked, idempotent JSON pack plus a hash-chained local audit trail within the
configured zero-network I/O budget, and paired with `gate_article_claims()` so articles
and external reports are updated ONLY where concrete evidence exists.
"""

from __future__ import annotations

import datetime as dt
from datetime import timedelta
import hashlib
import hmac
import json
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

SCHEMA_VERSION = "cloud-anonymization-evidence-pack-v1"
GENESIS_HASH = "0" * 64
REQUIRED_CONTROLS = (
    "secret_file_exclusion",
    "exact_uploaded_file_list",
    "transport_security",
    "runtime_teardown",
    "no_data_left_behind",
    "owner_only_access",
)
VALID_CONTROL_STATUSES = frozenset({"evidenced", "not_evidenced"})
VALID_CLAIM_STATES = frozenset({"active_in_run", "roadmap_or_not_evidenced"})
_SAFE_PACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class CloudAnonymizationEvidenceError(RuntimeError):
    """Fail-closed error raised on fabricated evidence, missing controls, unproven article claims, or budget breaches."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"cloud anonymization evidence error ({self.reason_code})")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_canonical(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _validate_pack_id(pack_id: str) -> str:
    val = str(pack_id or "").strip()
    if not _SAFE_PACK_ID_RE.match(val) or ".." in val:
        raise CloudAnonymizationEvidenceError("invalid_pack_id", f"unsafe or empty pack_id: {pack_id!r}")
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
        raise CloudAnonymizationEvidenceError(
            "io_budget_exceeded",
            f"cloud anonymization evidence I/O budget exceeded: usage={usage} budget={dict(io_budget)}",
        )
    return usage


def _validate_artifact(control_id: str, raw_artifact: Any) -> dict[str, Any]:
    if not isinstance(raw_artifact, Mapping):
        raise CloudAnonymizationEvidenceError(
            "invalid_artifact_shape",
            f"control {control_id!r} artifact must be a mapping",
        )
    source = _mask(str(raw_artifact.get("source") or "").strip())
    excerpt = _mask(str(raw_artifact.get("proof_excerpt") or "").strip())
    if len(source) < 3 or len(excerpt) < 4:
        raise CloudAnonymizationEvidenceError(
            "incomplete_artifact_citation",
            f"control {control_id!r} artifact requires non-empty 'source' and 'proof_excerpt'",
        )
    out: dict[str, Any] = {
        "source": source,
        "proof_excerpt": excerpt,
    }
    raw_sha = raw_artifact.get("sha256")
    if raw_sha is not None and str(raw_sha).strip() != "":
        sha_val = str(raw_sha).strip().lower()
        if not _SHA256_HEX_RE.match(sha_val):
            raise CloudAnonymizationEvidenceError(
                "invalid_artifact_sha256",
                f"control {control_id!r} artifact sha256 must be a 64-hex lowercase digest, got {raw_sha!r}",
            )
        out["sha256"] = sha_val
    return out


def validate_controls_bundle(
    controls: Mapping[str, Any],
    *,
    required_controls: Sequence[str] = REQUIRED_CONTROLS,
) -> dict[str, dict[str, Any]]:
    """Validate all 6 canonical controls fail-closed; forbid 'evidenced' without proof artifacts."""
    if not isinstance(controls, Mapping):
        raise CloudAnonymizationEvidenceError("invalid_controls_bundle", "controls must be a mapping")

    req_tuple = tuple(str(c) for c in required_controls)
    missing = [c for c in req_tuple if c not in controls]
    if missing:
        raise CloudAnonymizationEvidenceError(
            "missing_required_controls",
            f"missing required DM-SOV 8/14 controls: {missing}",
        )
    unknown = sorted(set(controls.keys()) - set(req_tuple))
    if unknown:
        raise CloudAnonymizationEvidenceError(
            "unknown_controls",
            f"unexpected non-canonical controls in evidence pack: {unknown}",
        )

    validated: dict[str, dict[str, Any]] = {}
    for cid in req_tuple:
        entry = controls[cid]
        if not isinstance(entry, Mapping):
            raise CloudAnonymizationEvidenceError("invalid_control_entry", f"control {cid!r} must be a mapping")
        status = str(entry.get("status") or "").strip().lower()
        if status not in VALID_CONTROL_STATUSES:
            raise CloudAnonymizationEvidenceError(
                "invalid_control_status",
                f"control {cid!r} status must be 'evidenced' or 'not_evidenced', got {entry.get('status')!r}",
            )
        summary = _mask(str(entry.get("finding_summary") or "").strip())
        if len(summary) < 8:
            raise CloudAnonymizationEvidenceError(
                "missing_finding_summary",
                f"control {cid!r} requires a non-empty finding_summary",
            )
        raw_artifacts = entry.get("artifacts")
        if not isinstance(raw_artifacts, list):
            raise CloudAnonymizationEvidenceError(
                "invalid_artifacts_list",
                f"control {cid!r} 'artifacts' must be a list",
            )
        artifacts = [_validate_artifact(cid, item) for item in raw_artifacts]
        if status == "evidenced" and len(artifacts) == 0:
            raise CloudAnonymizationEvidenceError(
                "missing_evidence_artifacts",
                f"control {cid!r} is marked 'evidenced' but provides zero proof artifacts",
            )
        gap_note = _mask(str(entry.get("gap_note") or "").strip())
        if status == "not_evidenced" and len(gap_note) < 4:
            raise CloudAnonymizationEvidenceError(
                "missing_gap_note",
                f"control {cid!r} is marked 'not_evidenced' and must record an explicit gap_note",
            )
        validated[cid] = {
            "status": status,
            "finding_summary": summary,
            "gap_note": gap_note,
            "artifacts": artifacts,
            "article_update_allowed": status == "evidenced",
        }
    return validated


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


def verify_audit_chain(evidence_cfg: Mapping[str, Any], *, actor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Stream-verify the local cloud anonymization evidence audit log hash chain within I/O budget."""
    rbac.require_role(dict(actor) if actor else None, "cloud.evidence.read")
    t0 = time.monotonic()
    audit_path = pathlib.Path(str(evidence_cfg["audit_log"]))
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
                raise CloudAnonymizationEvidenceError(
                    "audit_chain_tampered",
                    f"tampered cloud evidence audit log at entry {count + 1}",
                )
            expected_prev = actual_sha
            count += 1
    usage = _enforce_io_budget(
        evidence_cfg["io_budget"],
        reads=reads,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {"valid": True, "entries": count, "head_sha256": expected_prev, "io_usage": usage}


def evaluate_and_record_evidence_pack(
    evidence_cfg: Mapping[str, Any],
    *,
    pack_id: str,
    run_label: str,
    controls: Mapping[str, Any],
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Validate 6-control cloud anonymization evidence and persist an idempotent hash-chained local pack."""
    actor_dict = dict(actor) if actor else None
    rbac.require_role(actor_dict, "cloud.evidence.record")
    t0 = time.monotonic()

    safe_id = _validate_pack_id(pack_id)
    label = _mask(str(run_label or "").strip())
    if not label:
        raise CloudAnonymizationEvidenceError("invalid_run_label", "run_label must be non-empty")

    req_controls = list(evidence_cfg.get("required_controls") or REQUIRED_CONTROLS)
    validated_controls = validate_controls_bundle(controls, required_controls=req_controls)

    evidenced_ids = [cid for cid, c in validated_controls.items() if c["status"] == "evidenced"]
    not_evidenced_ids = [cid for cid, c in validated_controls.items() if c["status"] == "not_evidenced"]

    inputs_sha256 = _sha256_canonical(
        {
            "pack_id": safe_id,
            "run_label": label,
            "required_controls": req_controls,
            "controls": validated_controls,
        }
    )

    packs_dir = pathlib.Path(str(evidence_cfg["packs_dir"]))
    pack_path = packs_dir / f"{safe_id}.json"
    reads = 0
    writes = 0

    if pack_path.is_file():
        reads += 1
        existing = json.loads(pack_path.read_text(encoding="utf-8"))
        if existing.get("inputs_sha256") != inputs_sha256:
            raise CloudAnonymizationEvidenceError(
                "pack_id_conflict",
                f"evidence pack {safe_id!r} already exists with different control evidence inputs",
            )
        usage = _enforce_io_budget(
            evidence_cfg["io_budget"],
            reads=reads,
            writes=0,
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )
        return {**existing, "idempotent_replay": True, "io_usage": usage}

    core_pack = {
        "schema_version": SCHEMA_VERSION,
        "pack_id": safe_id,
        "run_label": label,
        "inputs_sha256": inputs_sha256,
        "controls": validated_controls,
        "summary": {
            "total_controls": len(validated_controls),
            "evidenced_count": len(evidenced_ids),
            "not_evidenced_count": len(not_evidenced_ids),
            "evidenced_controls": evidenced_ids,
            "not_evidenced_controls": not_evidenced_ids,
            "article_updates_permitted_for": evidenced_ids,
            "article_updates_blocked_for": not_evidenced_ids,
        },
    }
    pack_sha256 = _sha256_canonical(core_pack)
    persisted = {
        **core_pack,
        "pack_sha256": pack_sha256,
        "recorded_by": _mask(str((actor_dict or {}).get("user") or "unknown")),
        "recorded_by_role": str((actor_dict or {}).get("role") or "unknown"),
        "recorded_at_utc": _utc_now_iso(),
    }

    audit_path = pathlib.Path(str(evidence_cfg["audit_log"]))
    projected_reads = reads + (1 if audit_path.is_file() else 0)
    projected_writes = 2
    _enforce_io_budget(
        evidence_cfg["io_budget"],
        reads=projected_reads,
        writes=projected_writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )

    packs_dir.mkdir(parents=True, exist_ok=True)
    tmp_file = packs_dir / f".{safe_id}.json.tmp"
    tmp_file.write_text(json.dumps(persisted, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_file.replace(pack_path)
    writes += 1

    a_reads, a_writes = _append_audit_entry(
        audit_path,
        payload={
            "event": "cloud_evidence_pack_recorded",
            "pack_id": safe_id,
            "run_label": label,
            "evidenced_count": len(evidenced_ids),
            "not_evidenced_count": len(not_evidenced_ids),
            "pack_sha256": pack_sha256,
            "actor": persisted["recorded_by"],
            "role": persisted["recorded_by_role"],
            "timestamp_utc": persisted["recorded_at_utc"],
        },
    )
    reads += a_reads
    writes += a_writes

    usage = _enforce_io_budget(
        evidence_cfg["io_budget"],
        reads=reads,
        writes=writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {**persisted, "idempotent_replay": False, "io_usage": usage}


def read_evidence_pack(
    evidence_cfg: Mapping[str, Any],
    *,
    pack_id: str,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read a recorded cloud anonymization evidence pack behind RBAC within the I/O budget."""
    rbac.require_role(dict(actor) if actor else None, "cloud.evidence.read")
    t0 = time.monotonic()
    safe_id = _validate_pack_id(pack_id)
    pack_path = pathlib.Path(str(evidence_cfg["packs_dir"])) / f"{safe_id}.json"
    if not pack_path.is_file():
        raise CloudAnonymizationEvidenceError("pack_not_found", f"evidence pack {safe_id!r} not found")
    data = json.loads(pack_path.read_text(encoding="utf-8"))
    usage = _enforce_io_budget(
        evidence_cfg["io_budget"],
        reads=1,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {**data, "io_usage": usage}


def gate_article_claims(
    evidence_pack: Mapping[str, Any],
    *,
    proposed_claims: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Enforce the DM-SOV 8/14 article rule: update articles as active ONLY where status == 'evidenced'."""
    controls = evidence_pack.get("controls")
    if not isinstance(controls, Mapping):
        raise CloudAnonymizationEvidenceError("invalid_pack", "evidence_pack missing 'controls' mapping")

    evidenced_active: list[str] = []
    roadmap_claims: list[str] = []
    for item in proposed_claims:
        if not isinstance(item, Mapping):
            raise CloudAnonymizationEvidenceError("invalid_claim_entry", "each proposed claim must be a mapping")
        cid = str(item.get("control_id") or "").strip()
        if cid not in controls:
            raise CloudAnonymizationEvidenceError(
                "unknown_control_claim",
                f"article claim references unknown control {cid!r}",
            )
        state = str(item.get("claim_state") or "").strip().lower()
        if state not in VALID_CLAIM_STATES:
            raise CloudAnonymizationEvidenceError(
                "invalid_claim_state",
                f"claim_state must be one of {sorted(VALID_CLAIM_STATES)}, got {item.get('claim_state')!r}",
            )
        ctrl = controls[cid]
        if state == "active_in_run":
            if ctrl.get("status") != "evidenced" or not bool(ctrl.get("article_update_allowed")):
                raise CloudAnonymizationEvidenceError(
                    "unproven_article_claim",
                    f"article cannot claim {cid!r} as active_in_run while control status is {ctrl.get('status')!r}",
                )
            evidenced_active.append(cid)
        else:
            roadmap_claims.append(cid)

    return {
        "allowed": True,
        "pack_id": str(evidence_pack.get("pack_id") or ""),
        "pack_sha256": str(evidence_pack.get("pack_sha256") or ""),
        "evidenced_active_claims": evidenced_active,
        "roadmap_or_not_evidenced_claims": roadmap_claims,
    }


@activity.defn
def record_cloud_anonymization_evidence_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity recording a DM-SOV 8/14 cloud anonymization evidence pack."""
    return evaluate_and_record_evidence_pack(
        payload["evidence_cfg"],
        pack_id=payload["pack_id"],
        run_label=payload["run_label"],
        controls=payload["controls"],
        actor=payload.get("actor"),
    )


@workflow.defn
class CloudAnonymizationEvidenceWorkflow:
    """Deterministic Temporal workflow producing a verified cloud anonymization evidence pack."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            record_cloud_anonymization_evidence_activity,
            payload,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )


def repo_verified_run_evidence_baselines() -> dict[str, dict[str, dict[str, Any]]]:
    """Return the audited evidence baselines from actual EL-86 and EL-122 / PLT-165 run records."""
    return {
        "el86_run3_cloud_masking_as_ran": {
            "secret_file_exclusion": {
                "status": "evidenced",
                "finding_summary": (
                    "EL-86 run3 export.sh filtered out .env, token/secret/credential/keychain/password names and "
                    "*.pem/*.key/*.p12/*.pfx/*.keystore/*.jks before archiving el86-export.tar.gz, and mask.py "
                    "(colab-mask-0.1) enforced SECRET_FILE regex during both extract and iter_files."
                ),
                "gap_note": "",
                "artifacts": [
                    {
                        "source": "colab-pipeline/run3/export.sh:34",
                        "proof_excerpt": "find brain -path '*/.system_generated/logs/transcript_full.jsonl' -type f | grep -viE '(^|/)(\\.env|.*(token|secret|credential|keychain|password).*|.*\\.(pem|key|p12|pfx|keystore|jks))$' > list.txt",
                    },
                    {
                        "source": "colab-pipeline/orch17-pipeline/mask.py:19-25,210-237",
                        "proof_excerpt": "SECRET_FILE regex excludes .env*, GEMINI.md, oauth_creds.json, google_accounts.json, mcp_config.json, token/secret/credential/keychain/password, and keystores; EL-89 audit recorded run3 skipped=0.",
                    },
                ],
            },
            "exact_uploaded_file_list": {
                "status": "not_evidenced",
                "finding_summary": (
                    "In EL-86 run3, launch1.py computed sha256(el86-export.tar.gz) on Colab after concatenating "
                    "part_a?, and mask.py wrote MANIFEST.json after masking, but neither list.txt nor an outer "
                    "signed pre-upload file manifest of the raw archive contents was retained in run artifacts."
                ),
                "gap_note": (
                    "No retained pre-upload SHA-256 manifest of list.txt or part_a? upload commands exists for EL-86 "
                    "run3 (addressed for later runs by ORCH-36 signed export manifest and IN.SHA256SUMS)."
                ),
                "artifacts": [
                    {
                        "source": "colab-pipeline/run3/launch1.py:5-6",
                        "proof_excerpt": "cat /content/part_a? > /content/el86-export.tar.gz && rm -f /content/part_a?; print(sha256) — archive hash printed on runtime only without retained per-file upload manifest.",
                    }
                ],
            },
            "transport_security": {
                "status": "evidenced",
                "finding_summary": (
                    "All uploads, remote exec calls, and artifact downloads used google-colab-cli 0.8.1 over HTTPS/TLS "
                    "endpoints only (https://colab.research.google.com, https://colab.pa.googleapis.com, "
                    "https://colaboratory.googleapis.com); client-side envelope encryption with owner-held keys was not active."
                ),
                "gap_note": "",
                "artifacts": [
                    {
                        "source": "google-colab-cli==0.8.1 colab_cli/client.py:Prod",
                        "proof_excerpt": "domain='https://colab.research.google.com', api='https://colab.pa.googleapis.com', public_api='https://colaboratory.googleapis.com' over requests HTTPS TLS.",
                    }
                ],
            },
            "runtime_teardown": {
                "status": "not_evidenced",
                "finding_summary": (
                    "EL-86 run3 launch1.py, launch2.py, launch3.py, and run_stage1.py started detached background "
                    "nohup jobs on /content without an automated 'colab stop' trap or recorded session-termination timestamp."
                ),
                "gap_note": (
                    "EL-89 read-only audit explicitly recorded 'Runtime wiped after pull-back: NOT VERIFIED'; no "
                    "colab stop log exists for EL-86 run3 (later closed in EL-122 run5 driver.log and ORCH-39)."
                ),
                "artifacts": [
                    {
                        "source": "orders/anon-el89/order-PLT-anonymization.md:33",
                        "proof_excerpt": "Runtime wiped after pull-back | NOT VERIFIED | No wipe step was found in the reviewed scripts.",
                    }
                ],
            },
            "no_data_left_behind": {
                "status": "not_evidenced",
                "finding_summary": (
                    "EL-86 run3 unpacked raw transcripts into /content/work/raw and masked outputs into /content/work/masked* "
                    "on the rented Colab runtime and never executed a post-pullback overwrite/delete + zero-file verification."
                ),
                "gap_note": (
                    "Zero-residual-file verification was absent in EL-86 run3; '/content/work/raw' remained until "
                    "provider VM reclamation (remediated prospectively in code by ORCH-39 runtime_teardown.py)."
                ),
                "artifacts": [
                    {
                        "source": "colab-pipeline/run3/run_stage1.py:18-42",
                        "proof_excerpt": "Extracts /content/el86-export.tar.gz to /content/work/raw and archives stage1_out.tgz and masked3.tar.gz with no post-download deletion of /content/work.",
                    }
                ],
            },
            "owner_only_access": {
                "status": "not_evidenced",
                "finding_summary": (
                    "While Colab CLI sessions authenticate via the single user OAuth keyring token on the host, "
                    "EL-86 run3 captured no machine-verifiable runtime IAM sharing snapshot, approved-region check, "
                    "or MFA attestation record."
                ),
                "gap_note": (
                    "No persisted runtime IAM/sharing=owner_only or MFA attestation artifact exists for EL-86 run3 "
                    "(addressed prospectively by ORCH-38 runtime_sovereignty.py)."
                ),
                "artifacts": [
                    {
                        "source": "orders/colab-vm-handover-20261224.md:14-18,35-43",
                        "proof_excerpt": "Documents single-owner interactive OAuth sign-in flow and user-only keyring file, but no per-run cloud IAM/sharing or MFA audit record was logged during EL-86.",
                    }
                ],
            },
        },
        "el122_run5_and_nightly_l4_hardened": {
            "secret_file_exclusion": {
                "status": "evidenced",
                "finding_summary": (
                    "Pre-upload local preparation (run4_prep.py / nightly_prep.py + nightly_ml.py build_upload_bundle) "
                    "runs SECRET_FILE exclusion plus the local triple leak gate (mask.py scan, gitleaks, extended/name_rules) "
                    "before creating in.tgz or calling colab new."
                ),
                "gap_note": "",
                "artifacts": [
                    {
                        "source": "src/orchestrator/nightly_ml.py:865-975",
                        "proof_excerpt": "build_upload_bundle stages only whitelisted scripts, locked eval, rule_v2, champion adapter, and masked train_sft.jsonl/dpo.jsonl, aborting before colab new on any leak.",
                    },
                    {
                        "source": "colab-data/run4data/build_stats.json",
                        "proof_excerpt": "mask_selftest=PASS, maskpy_scan_findings=0, overlap_total=0, eval_unchanged=true.",
                        "sha256": "f5a9a9a7f0d8d31cc980337db3e30da696aaef12b02f9b12be8e4df2bd355bfe",
                    },
                ],
            },
            "exact_uploaded_file_list": {
                "status": "evidenced",
                "finding_summary": (
                    "EL-122 run5 driver.log and nightly-runs/*/bundle/IN.SHA256SUMS + data/SHA256SUMS record the exact "
                    "uploaded parts (r5part_00..r5part_10 / in.part000..in.part011), archive SHA-256, and inner file digests."
                ),
                "gap_note": "",
                "artifacts": [
                    {
                        "source": "colab-data/run5-out/driver.log",
                        "proof_excerpt": "Logs exact '[colab] Uploaded parts/r5part_00 .. parts/r5part_10' and launch5.py verifies sha256 32ad4e76762d55d4361fc2568c8cb44886acf4a6bedd9d7b04130f10c93344da of run5_in.tgz.",
                        "sha256": "c4e1c89cb932056537cfcf0bc9fee307caffdb0a6b7a499ad01d5eb7c51cd141",
                    },
                    {
                        "source": "colab-data/nightly-runs/20261231T220006Z/bundle/IN.SHA256SUMS",
                        "proof_excerpt": "Lists exact SHA-256 for in.tgz (d045a45f...) and all 12 uploaded chunks in.part000..in.part011.",
                    },
                ],
            },
            "transport_security": {
                "status": "evidenced",
                "finding_summary": (
                    "colab-cli 0.8.1 enforces HTTPS/TLS transport to colab.research.google.com, colab.pa.googleapis.com, "
                    "and colaboratory.googleapis.com for session allocation, chunk upload, status polling, and artifact download."
                ),
                "gap_note": "",
                "artifacts": [
                    {
                        "source": "google-colab-cli==0.8.1 colab_cli/client.py:Prod",
                        "proof_excerpt": "HTTPS-only endpoints enforced in Prod dataclass for all colab upload/exec/download/stop operations.",
                    },
                    {
                        "source": "colab-data/run5-out/train.log",
                        "proof_excerpt": "Verified intact transfer and execution of run5 on NVIDIA L4 (2026-12-24T07:46:22Z..08:29:43Z DONE).",
                        "sha256": "51a0368c66b975ad81b59fe0099fd2e7ae04abe33d1a8ccc7cd09ff9fafdcc0c",
                    },
                ],
            },
            "runtime_teardown": {
                "status": "evidenced",
                "finding_summary": (
                    "EL-122 run5 driver.log proves automatic 'colab stop -s el122-run5' termination immediately after "
                    "artifact download, reducing active assignments from 1 to 0 (Usage rate: 0.00/hr); nightly.sh and "
                    "nightly_ml.py enforce EXIT trap and finally-block session stop."
                ),
                "gap_note": "",
                "artifacts": [
                    {
                        "source": "colab-data/run5-out/driver.log",
                        "proof_excerpt": "[colab] Stopping session 'el122-run5'... [colab] Session terminated. 2026-12-24T08:32:07Z units_after: Active assignments: 0.",
                        "sha256": "c4e1c89cb932056537cfcf0bc9fee307caffdb0a6b7a499ad01d5eb7c51cd141",
                    },
                    {
                        "source": "deploy/vm/nightly-ml/nightly.sh:45-64",
                        "proof_excerpt": "trap cleanup EXIT calls 'colab stop --session ${RUNTIME_ID}' for opened or attempting sessions.",
                    },
                ],
            },
            "no_data_left_behind": {
                "status": "not_evidenced",
                "finding_summary": (
                    "Although 'colab stop' terminated the ephemeral Colab VM container (Active assignments: 0), "
                    "the historical run5 / nightly scripts did not execute an in-session file shred + zero-remaining-files "
                    "listing on /content prior to 'colab stop', nor does the cloud provider emit a storage-sanitization certificate."
                ),
                "gap_note": (
                    "Container termination is evidenced, but explicit pre-stop zero-file deletion proof on /content "
                    "was not captured in run5 logs (enforced by ORCH-39 runtime_teardown.py once wired into live runs)."
                ),
                "artifacts": [
                    {
                        "source": "colab-data/run5-bundle/run5_driver.sh:34-39",
                        "proof_excerpt": "Downloads train.log, results.json, eval_out.tgz, adapter_run5.tgz, train5.nohup and calls release ('colab stop') without an explicit remote rm/zero-file listing step.",
                    }
                ],
            },
            "owner_only_access": {
                "status": "not_evidenced",
                "finding_summary": (
                    "Host keyring permissions restrict the local OAuth token to the single VM user (0600) and Drive "
                    "upload defaults to dry-run (NIGHTLY_ML_DRY_RUN_DRIVE=1), but historical run logs do not contain "
                    "a machine-verified cloud IAM ACL, region attestation, or MFA proof from the remote Colab service."
                ),
                "gap_note": (
                    "Local single-user token custody is documented, but remote runtime IAM sharing=owner_only + MFA "
                    "attestation was not logged per run prior to ORCH-38 runtime_sovereignty.py enforcement."
                ),
                "artifacts": [
                    {
                        "source": "orders/colab-vm-handover-20261224.md:14-18",
                        "proof_excerpt": "OAuth token stored in user-only ~/.local/share/python_keyring/keyring_pass.cfg; no remote cloud IAM/MFA attestation log captured in run5-out.",
                    }
                ],
            },
        },
    }
