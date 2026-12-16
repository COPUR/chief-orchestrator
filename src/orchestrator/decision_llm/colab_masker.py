"""ORCH-23: Export selector (excluding secrets), Colab CPU masking runtime, and 0-leak gate."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import pathlib
import re

from . import masking, rbac


class MacMaskingForbiddenError(RuntimeError):
    """Raised if masking execution is attempted on a local Mac/darwin host."""


_DISALLOWED_RUNTIMES = frozenset({"mac", "mac_local", "darwin", "local", "localhost"})

_SECRET_FILE_MATCHERS: list[tuple[str, re.Pattern[str]]] = [
    ("gemini_md", re.compile(r"^GEMINI\.md$", re.I)),
    ("env_file", re.compile(r"^(?:\.env(?:\..*)?|.*tokens?\.env|.*\.env)$", re.I)),
    ("keychain", re.compile(r"keychain", re.I)),
    ("credential_file", re.compile(r"(?:credential|secret|token)", re.I)),
    ("key_material", re.compile(r"(?:\.(?:pem|key|p12|pfx)$|^id_(?:rsa|ed25519).*)", re.I)),
]

_EXTENDED_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "<SECRET>"),
    ("conn_str", re.compile(r"(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^\s\"']+", re.I), "<CONN_STR>"),
    ("token", re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{10,}"), r"\1<SECRET>"),
    ("token", re.compile(r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key)\s*[=:]\s*)\S+"), r"\1<SECRET>"),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b"), "<IBAN>"),
    ("national_id", re.compile(r"\b784-\d{4}-\d{7}-\d\b"), "<NATIONAL_ID>"),
    ("vin", re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b"), "<VIN>"),
    ("plate", re.compile(r"\b(?:DXB|AUH|SHJ)-[A-Z]-\d{3,6}\b"), "<PLATE>"),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<EMAIL>"),
    ("phone", re.compile(r"\+\d[\d\s-]{6,}\d"), "<PHONE>"),
    ("path", re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+(?:/[^\s,;'\"]*)?"), "<PATH>"),
]


def _classify_secret_file(filename: str) -> str | None:
    for kind, pat in _SECRET_FILE_MATCHERS:
        if pat.search(filename):
            return kind
    return None


def _mask_extended(text: str) -> str:
    out = text or ""
    for _kind, pat, repl in _EXTENDED_PATTERNS:
        out = pat.sub(repl, out)
    return masking.mask_text(out)


def _mask_value(val: object) -> object:
    if isinstance(val, str):
        return _mask_extended(val)
    if isinstance(val, list):
        return [_mask_value(v) for v in val]
    if isinstance(val, dict):
        return {k: _mask_value(v) for k, v in val.items()}
    return val


def scan_records(records: list[dict]) -> dict:
    """Scan records for leaks without returning any secret values."""
    by_type: dict[str, int] = {}
    by_area: dict[str, int] = {}
    matched_ids: set[str] = set()
    total = 0

    for idx, rec in enumerate(records):
        rid = str(rec.get("id") or f"row-{idx}")
        areas = list(rec.get("area_tags") or ["untagged"])
        blob = json.dumps({k: v for k, v in rec.items() if k not in ("secret_type",)}, ensure_ascii=False)
        row_leaked = False
        for kind, pat, _ in _EXTENDED_PATTERNS:
            hits = pat.findall(blob)
            if hits:
                cnt = len(hits)
                by_type[kind] = by_type.get(kind, 0) + cnt
                total += cnt
                row_leaked = True
        if row_leaked:
            matched_ids.add(rid)
            for a in areas:
                by_area[a] = by_area.get(a, 0) + 1

    return {
        "total_leaks": total,
        "by_type": by_type,
        "by_area": by_area,
        "recall_types": set(by_type),
        "matched_ids": matched_ids,
    }


def scanner_recall(records: list[dict]) -> float:
    """Compute recall against records that explicitly carry a non-'none' seeded secret_type."""
    seeded = [r for r in records if r.get("secret_type") and r.get("secret_type") != "none"]
    if not seeded:
        return 1.0
    matched = scan_records(seeded)["matched_ids"]
    hits = sum(1 for r in seeded if str(r.get("id")) in matched)
    return round(hits / len(seeded), 4)


def pack_export(cfg: dict, source_dir: str | pathlib.Path, *, actor: dict | None) -> dict:
    """Select and stream non-secret conversation files read-only into compressed JSONL.gz."""
    rbac.require_role(actor, "pipeline.mask")
    cm = cfg["decision_pipeline"]["colab_masking"]
    src = pathlib.Path(source_dir)
    export_dir = pathlib.Path(cm["export_dir"])
    export_dir.mkdir(parents=True, exist_ok=True)
    export_file = export_dir / "packed_export.jsonl.gz"
    tmp_file = export_file.with_suffix(export_file.suffix + ".tmp")

    excluded_by_type: dict[str, int] = {}
    included_files: list[str] = []
    reads = 0
    rows_written = 0

    with os.scandir(src) as it, gzip.open(tmp_file, "wt", encoding="utf-8") as out_fh:
        entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            secret_kind = _classify_secret_file(entry.name)
            if secret_kind is not None:
                excluded_by_type[secret_kind] = excluded_by_type.get(secret_kind, 0) + 1
                continue
            if not entry.name.endswith((".jsonl", ".json")):
                continue
            included_files.append(entry.name)
            reads += 1
            with open(entry.path, "r", encoding="utf-8") as in_fh:
                for line in in_fh:
                    s = line.strip()
                    if s:
                        out_fh.write(s + "\n")
                        rows_written += 1

    os.replace(tmp_file, export_file)
    sha256 = hashlib.sha256(export_file.read_bytes()).hexdigest()
    return {
        "status": "ok",
        "export_file": str(export_file),
        "sha256": sha256,
        "included_files": included_files,
        "excluded_by_type": excluded_by_type,
        "rows_written": rows_written,
        "io_metrics": {"reads": reads, "writes": 1, "network_calls": 0},
    }


def _read_jsonl_gz(path: pathlib.Path) -> list[dict]:
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _build_audit_sample(cfg: dict, records: list[dict]) -> dict:
    cm = cfg["decision_pipeline"]["colab_masking"]
    high_risk = set(cm["high_risk_areas"])
    hi_rate = float(cm["audit_sample_rate_high_risk"])
    lo_rate = float(cm["audit_sample_rate_default"])

    by_area: dict[str, list[dict]] = {}
    for rec in records:
        for area in (rec.get("area_tags") or ["untagged"]):
            by_area.setdefault(area, []).append(rec)

    sampled: list[dict] = []
    rates: dict[str, float] = {}
    for area, pool in by_area.items():
        rate = hi_rate if area in high_risk else lo_rate
        rates[area] = rate
        take = max(1, int(round(len(pool) * rate)))
        sampled.extend(pool[:take])

    return {"rates_by_area": rates, "sample_count": len(sampled)}


def verify_zero_leak_gate(cfg: dict, masked_path: str | pathlib.Path, *, actor: dict | None) -> dict:
    """Rescan masked output and block training if >=1 leak remains (no secret values emitted)."""
    rbac.require_role(actor, "pipeline.mask")
    mp = pathlib.Path(masked_path)
    records = _read_jsonl_gz(mp)
    scan = scan_records(records)
    sha256 = hashlib.sha256(mp.read_bytes()).hexdigest()
    if scan["total_leaks"] > 0:
        return {
            "status": "blocked",
            "trainable": False,
            "training_blocked": True,
            "leak_report": {
                "total_leaks": scan["total_leaks"],
                "by_type": scan["by_type"],
                "by_area": scan["by_area"],
            },
            "manifest": {"sha256": sha256},
        }
    return {
        "status": "ok",
        "trainable": True,
        "training_blocked": False,
        "leak_report": {"total_leaks": 0, "by_type": {}, "by_area": {}},
        "manifest": {"sha256": sha256},
    }


def run_colab_masking(cfg: dict, packed_export_path: str | pathlib.Path, *, actor: dict | None) -> dict:
    """Execute expanded PII/secret masking and 0-leak verification on Colab CPU runtime only."""
    rbac.require_role(actor, "pipeline.mask")
    cm = cfg["decision_pipeline"]["colab_masking"]
    runtime = str(cm.get("runtime") or "").lower()
    if runtime in _DISALLOWED_RUNTIMES:
        raise MacMaskingForbiddenError(f"masking is forbidden on Mac/local host runtime={runtime!r}")

    src_p = pathlib.Path(packed_export_path)
    raw_records = _read_jsonl_gz(src_p)
    masked_records = [_mask_value(r) for r in raw_records]

    out_dir = pathlib.Path(cm["export_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "masked_dataset.jsonl.gz"
    tmp_file = out_file.with_suffix(out_file.suffix + ".tmp")
    with gzip.open(tmp_file, "wt", encoding="utf-8") as fh:
        for row in masked_records:
            fh.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
    os.replace(tmp_file, out_file)

    gate = verify_zero_leak_gate(cfg, out_file, actor=actor)
    audit = _build_audit_sample(cfg, masked_records)

    return {
        "status": gate["status"],
        "runtime": runtime,
        "output_file": str(out_file),
        "trainable": gate["trainable"],
        "training_blocked": gate["training_blocked"],
        "leak_report": gate["leak_report"],
        "manifest": gate["manifest"],
        "audit_sample": audit,
        "metrics": {
            "post_mask_leaks": gate["leak_report"]["total_leaks"],
            "mac_masking_jobs": 0,
        },
        "io_metrics": {"reads": 2, "writes": 1, "network_calls": 0},
    }
