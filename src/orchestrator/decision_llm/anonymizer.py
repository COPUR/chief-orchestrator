"""ORCH-35 (EL-89): On-premise training-data anonymization, keyed pseudonymization, generalization & re-id/leak gate."""
from __future__ import annotations

import collections
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import pathlib
import re
import time

from . import masking, rbac

_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_CORP_HOST_RE = re.compile(r"\b[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.(?:internal|local|corp|lan)\b", re.I)
_HIGH_ENTROPY_RE = re.compile(r"\b[A-Za-z0-9_/-]{32,}\b")
_SECRET_FILE_RE = re.compile(
    r"(?:^|/)(?:\.env(?:\..*)?|.*(?:secret|credential|keychain|password|token|id_rsa).*|.*\.(?:pem|key|p12|pfx))$",
    re.I,
)


class AnonymizationBlockedError(RuntimeError):
    """Raised on any leak or re-identification rule finding (counts only, never raw values)."""


def filter_non_secret_paths(paths: list[str]) -> tuple[list[str], list[str]]:
    """Keep only safe relative non-secret file paths."""
    kept: list[str] = []
    excluded: list[str] = []
    for p in paths:
        norm = str(p or "").strip()
        if not norm or norm.startswith("/") or ".." in pathlib.PurePosixPath(norm).parts or _SECRET_FILE_RE.search(norm):
            excluded.append(norm)
        else:
            kept.append(norm)
    return kept, excluded


def pseudonymize_identifier(kind: str, value: str, *, key: bytes, key_version: str = "v1") -> str:
    """Deterministic HMAC-SHA256 keyed pseudonym with type prefix and key-version separation."""
    if not key:
        raise ValueError("local HMAC key material must be non-empty")
    msg = f"{key_version}:{kind}:{value}".encode("utf-8")
    digest = hmac.new(key, msg, hashlib.sha256).hexdigest()[:12]
    return f"{kind.upper()}_{digest}"


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts = collections.Counter(s)
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _generalize_timestamp(ts: str | None, granularity: str = "date") -> str:
    raw = str(ts or "").strip()
    if len(raw) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", raw):
        return raw[:7] if granularity == "month" else raw[:10]
    return "unknown"


def _bucket_count(value: int | float | None, bucket_size: int = 10) -> str | None:
    if value is None:
        return None
    n = max(0, int(value))
    lo = (n // bucket_size) * bucket_size
    return f"{lo}-{lo + bucket_size - 1}"


def _scrub_value(val, *, key: bytes, key_version: str, known_owners: set[str]):
    if isinstance(val, dict):
        return {k: _scrub_value(v, key=key, key_version=key_version, known_owners=known_owners) for k, v in val.items()}
    if isinstance(val, list):
        return [_scrub_value(v, key=key, key_version=key_version, known_owners=known_owners) for v in val]
    if not isinstance(val, str):
        return val
    txt = _UUID_RE.sub(lambda m: pseudonymize_identifier("UUID", m.group(0), key=key, key_version=key_version), val)
    for owner in known_owners:
        if owner and owner in txt:
            txt = txt.replace(owner, pseudonymize_identifier("PERSON", owner, key=key, key_version=key_version))
    txt = _CORP_HOST_RE.sub(lambda m: pseudonymize_identifier("HOST", m.group(0), key=key, key_version=key_version), txt)
    txt = masking.mask_text(txt)
    return txt


def _minimize_and_anonymize_record(rec: dict, *, cfg_anon: dict, hmac_key: bytes) -> dict:
    ver = str(cfg_anon["key_version"])
    gran = str(cfg_anon["timestamp_granularity"])
    bsize = int(cfg_anon["count_bucket_size"])
    allow = set(cfg_anon["allowlist_fields"])
    known_owners = {str(rec.get(k)) for k in ("owner", "author", "actor") if rec.get(k)}

    transformed = dict(rec)
    if rec.get("record_id"):
        transformed["record_id"] = pseudonymize_identifier("REC", str(rec["record_id"]), key=hmac_key, key_version=ver)
    if rec.get("conversation_id"):
        transformed["conversation_id"] = pseudonymize_identifier("CONV", str(rec["conversation_id"]), key=hmac_key, key_version=ver)
    if "created_at" in rec or "decision_date" in allow:
        transformed["decision_date"] = _generalize_timestamp(rec.get("created_at") or rec.get("decision_date"), gran)
    if "step_count" in rec:
        transformed["step_count_bucket"] = _bucket_count(rec.get("step_count"), bsize)
    if not cfg_anon.get("keep_coverage_exact", True) and "coverage_pct" in rec:
        transformed["coverage_pct"] = _bucket_count(rec.get("coverage_pct"), bsize)

    minimized: dict = {}
    for field in cfg_anon["allowlist_fields"]:
        if field in transformed:
            minimized[field] = _scrub_value(
                transformed[field],
                key=hmac_key,
                key_version=ver,
                known_owners=known_owners,
            )
    return minimized


def _scan_leaks_and_reid(rows: list[dict], *, hmac_key: bytes, min_k: int) -> dict[str, int]:
    counts: collections.Counter[str] = collections.Counter()
    key_txt = hmac_key.decode("utf-8", errors="ignore")
    qi_counts: collections.Counter[tuple[str, str, str]] = collections.Counter()

    for r in rows:
        serialized = json.dumps(r, sort_keys=True, ensure_ascii=False)
        for pat in masking.scan_text(serialized):
            counts["residual_pattern_leak"] += 1
        if _UUID_RE.search(serialized):
            counts["raw_uuid_leak"] += 1
        if key_txt and len(key_txt) >= 6 and key_txt in serialized:
            counts["hmac_key_leak"] += 1
        for m in _HIGH_ENTROPY_RE.finditer(serialized):
            tok = m.group(0)
            if not re.match(r"^(?:PERSON|CONV|REC|UUID|HOST|REPO)_[0-9a-f]{12}$", tok) and _shannon_entropy(tok) >= 4.2:
                counts["high_entropy_token_leak"] += 1
        qi = (str(r.get("decision_type") or ""), str(r.get("area") or ""), str(r.get("decision_date") or ""))
        qi_counts[qi] += 1

    if min_k > 1 and rows:
        for _, c in qi_counts.items():
            if c < min_k:
                counts["k_anonymity_violation"] += 1
    return dict(counts)


def _atomic_write(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def anonymize_and_gate_bundle(
    cfg: dict,
    *,
    actor: dict | None,
    records: list[dict],
    hmac_key: bytes,
    export_dir: str | pathlib.Path | None = None,
) -> dict:
    """Run all anonymization strategies on-premise BEFORE export and block unless combined findings == 0."""
    rbac.require_role(actor, "pipeline.mask")
    t0 = time.monotonic()
    an = cfg["anonymization"]
    if not an.get("on_premise_only", True):
        raise ValueError("anonymization must remain on_premise_only=True")

    rows = [_minimize_and_anonymize_record(r, cfg_anon=an, hmac_key=hmac_key) for r in records]
    findings_by_rule = _scan_leaks_and_reid(rows, hmac_key=hmac_key, min_k=int(an["min_k_anonymity"]))
    reid_count = int(findings_by_rule.get("k_anonymity_violation", 0) + findings_by_rule.get("raw_uuid_leak", 0))
    leak_count = sum(v for k, v in findings_by_rule.items() if k not in ("k_anonymity_violation", "raw_uuid_leak"))
    if findings_by_rule:
        summary = ", ".join(f"{k}={v}" for k, v in sorted(findings_by_rule.items()))
        raise AnonymizationBlockedError(f"anonymization gate blocked export ({summary})")

    out_dir = pathlib.Path(export_dir or an["export_dir"])
    jsonl_text = "\n".join(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows) + ("\n" if rows else "")
    jsonl_path = out_dir / "anonymized.jsonl"
    _atomic_write(jsonl_path, jsonl_text)
    sha = hashlib.sha256(jsonl_text.encode("utf-8")).hexdigest()
    manifest = {
        "schema": "anonymized-export-v1",
        "key_version": str(an["key_version"]),
        "on_premise_only": True,
        "record_count": len(rows),
        "leak_count": 0,
        "reid_count": 0,
        "sha256": sha,
    }
    _atomic_write(out_dir / "manifest.json", json.dumps(manifest, sort_keys=True))

    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "status": "ready",
        "export_dir": str(out_dir),
        "sha256": sha,
        "record_count": len(rows),
        "leak_count": leak_count,
        "reid_count": reid_count,
        "io_usage": {"reads": 1, "writes": 2, "latency_ms": latency_ms},
    }


def record_runtime_wipe(log_path: str | pathlib.Path, *, run_id: str, session_id: str, removed_paths: list[str]) -> dict:
    """Append verified remote-runtime deletion record after artifact pull-back."""
    lp = pathlib.Path(log_path)
    entry = {
        "run_id": str(run_id),
        "session_id": str(session_id),
        "wiped": True,
        "removed_count": len(removed_paths),
        "removed_paths": list(removed_paths),
        "wiped_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    existing = lp.read_text(encoding="utf-8") if lp.exists() else ""
    _atomic_write(lp, existing + json.dumps(entry, sort_keys=True) + "\n")
    return entry
