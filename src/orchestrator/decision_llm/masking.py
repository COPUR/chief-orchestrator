"""Local PII & secret masking pipeline + post-mask scan + manifest export (no external upload)."""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import pathlib
import re

from .. import mask as _base_mask

MASKER_VERSION = "1.1.0"

_ROLE_PRESERVE = frozenset(
    {
        "engineering_lead",
        "business_architect",
        "data_architect",
        "application_architect",
        "technology_architect",
        "plt_chief",
        "den_chief",
        "con_chief",
        "opf_chief",
        "msf_chief",
        "cbdc_chief",
        "lend_chief",
    }
)

_NON_PERSON_ALLOWLIST = frozenset(
    {
        "Engineering Lead",
        "Business Architect",
        "Data Architect",
        "Application Architect",
        "Technology Architect",
        "Product Owner",
        "Open Finance",
        "Digital Dirham",
        "Docker Desktop",
        "GitHub Actions",
        "Colab Pro",
        "MacBook Pro",
        "Apple Silicon",
        "Java LTS",
        "Phase Zero",
        "Pull Request",
        "Model Slot",
        "Decision Layer",
        "Delta Net",
        "Qwen VL",
    }
)

_PERSON_NAME_RE = re.compile(r"\b([A-Z][a-z]{1,20}\s+[A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20})?)\b")

_SECRET_PATTERNS = [
    *_base_mask._PATTERNS,
    re.compile(r"(?i)cookie\s*:\s*([^\n;]+)"),
    re.compile(r"ya29\.[A-Za-z0-9_.-]+"),
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
]

_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "<SECRET>"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "<SECRET>"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "<SECRET>"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "<SECRET>"),
    (re.compile(r"cio_[A-Za-z0-9_-]{20,}"), "<SECRET>"),
    (re.compile(r"cgw_[A-Za-z0-9_-]{20,}"), "<SECRET>"),
    (re.compile(r"ATATT[A-Za-z0-9_=-]{20,}"), "<SECRET>"),
    (re.compile(r"figd_[A-Za-z0-9_-]{20,}"), "<SECRET>"),
    (re.compile(r"ya29\.[A-Za-z0-9_.-]+"), "<SECRET>"),
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "<SECRET>"),
    (re.compile(r"sk-[A-Za-z0-9]{16,}"), "<SECRET>"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{12,}"), r"\1<SECRET>"),
    (re.compile(r"(?i)(basic\s+)[A-Za-z0-9+/=]{12,}"), r"\1<SECRET>"),
    (re.compile(r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key)\s*[=:]\s*)\S+"), r"\1<SECRET>"),
    (re.compile(r"(?i)(cookie\s*:\s*)([^\n;]+)"), r"\1<SECRET>"),
    (re.compile(r"keychain:[A-Za-z0-9._-]+"), "<KEYCHAIN>"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<EMAIL>"),
    (re.compile(r"\+\d[\d\s-]{6,}\d"), "<PHONE>"),
    (re.compile(r"\b(?:ACCT|CUST|ACC|IBAN)-[A-Z0-9]{4,}\b", re.IGNORECASE), "<ACCOUNT_ID>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "<IP>"),
    (re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+(?:/[^\s,;'\"]*)?"), "<PATH>"),
    (re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:corp\.local|internal|local|example\.com|example\.org|example\.net)\b", re.IGNORECASE), "<HOST>"),
]

_RESIDUAL_PII_PATTERNS = [
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+"),
    re.compile(r"keychain:[A-Za-z0-9._-]+"),
]


class MaskingExportBlocked(RuntimeError):
    pass


def _mask_person_names(text: str) -> str:
    def _repl(m: re.Match) -> str:
        phrase = m.group(1)
        if phrase in _NON_PERSON_ALLOWLIST or phrase.lower().replace(" ", "_") in _ROLE_PRESERVE:
            return phrase
        return "<PERSON>"

    return _PERSON_NAME_RE.sub(_repl, text)


def mask_text(text: str) -> str:
    if not isinstance(text, str):
        text = str(text)
    out = text
    for pat, repl in _RULES:
        out = pat.sub(repl, out)
    return _mask_person_names(out)


def _walk_mask(val):
    if isinstance(val, str):
        return mask_text(val)
    if isinstance(val, list):
        return [_walk_mask(v) for v in val]
    if isinstance(val, dict):
        return {k: _walk_mask(v) for k, v in val.items()}
    return val


def scan_text(text: str) -> list[str]:
    findings = []
    for pat in (*_SECRET_PATTERNS, *_RESIDUAL_PII_PATTERNS):
        for m in pat.finditer(text):
            val = m.group(0)
            tail = m.group(m.lastindex) if m.lastindex else val
            # Allow only when the entire captured secret value is a clean placeholder
            if tail.strip() in ("<SECRET>", "***MASKED***"):
                continue
            if val.strip() in ("<SECRET>", "***MASKED***"):
                continue
            findings.append(pat.pattern)
            break
    return findings


def mask_record(record: dict) -> tuple[dict, dict]:
    masked = copy.deepcopy(record)
    for section in ("subject", "inputs", "advice", "decision", "rationale", "outcome", "confirmed_by"):
        if section in masked and masked[section] is not None:
            masked[section] = _walk_mask(masked[section])
    serialized = json.dumps(masked, sort_keys=True, ensure_ascii=False)
    findings = scan_text(serialized)
    scan_passed = len(findings) == 0
    masked["masking"] = {
        "masked": True,
        "masker_version": MASKER_VERSION,
        "scan_passed": scan_passed,
    }
    return masked, {"scan_passed": scan_passed, "findings": findings, "masker_version": MASKER_VERSION}


def scan_masked_records(records: list[dict]) -> list[dict]:
    issues = []
    for idx, rec in enumerate(records):
        serialized = json.dumps(rec, sort_keys=True, ensure_ascii=False)
        findings = scan_text(serialized)
        if findings:
            issues.append({"index": idx, "record_id": rec.get("record_id"), "findings": findings})
    return issues


def export_masked_dataset(records: list[dict], export_dir: str | pathlib.Path) -> dict:
    issues = scan_masked_records(records)
    if issues:
        raise MaskingExportBlocked(f"export blocked: {len(issues)} record(s) failed secret/PII scan")
    out_dir = pathlib.Path(export_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "masked_decisions.jsonl"
    content = "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in records)
    jsonl_path.write_text(content, encoding="utf-8")
    digest = hashlib.sha256(jsonl_path.read_bytes()).hexdigest()
    manifest = {
        "record_count": len(records),
        "masker_version": MASKER_VERSION,
        "sha256": digest,
        "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "jsonl_path": str(jsonl_path),
        "manifest_path": str(manifest_path),
        "manifest": manifest,
    }
