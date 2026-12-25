"""Local deterministic DSM-6 masking quality audit (PLT-166 / UC-PLT-63 / PLT-FS-14 / PLT-F96).

Zero network egress: imports NO HTTP, socket, RPC, cloud SDK, or LLM client.
Compares raw vs masked logs strictly in memory and writes counts-only audit.json
into a chmod 700 directory. Verifies locked eval v2 SHA-256 before and after,
and runs the triple leak gate (mask.py + gitleaks + extended sk- scan) on audit.json.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import random
import re
import subprocess
from typing import Any, Callable

from .mask import mask

LOCKED_EVAL_V2_SHA256 = "af738183476df6cbfb1ad8fd22395697a9134e0006aaacd40b09b0c72bb9f78a"
EXTENDED_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_-]{20,}")
MASK_TOKENS = ("<PLATE>", "<CARD>", "<PHONE>")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PLATE_RAW_RE = re.compile(r"\b\d{2}[A-Z]{1,3}\d{2,4}\b")
CARD_RAW_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
PHONE_RAW_RE = re.compile(r"\+?\d{10,15}\b")


class LockedEvalMismatchError(RuntimeError):
    """Raised when locked eval v2 SHA-256 does not match the pinned checksum."""


class TripleGateError(RuntimeError):
    """Raised when audit.json fails the triple leak gate."""


def verify_locked_eval(eval_path: str | pathlib.Path, expected_sha: str = LOCKED_EVAL_V2_SHA256) -> bool:
    p = pathlib.Path(eval_path)
    if not p.exists():
        return False
    return hashlib.sha256(p.read_bytes()).hexdigest() == expected_sha


def pair_log_files(raw_dir: str | pathlib.Path, masked_dir: str | pathlib.Path) -> tuple[list[tuple[pathlib.Path, pathlib.Path]], int]:
    """Pair raw and masked .log files by identical filename; ignore MANIFEST.json and count unpaired raw files."""
    rdir = pathlib.Path(raw_dir)
    mdir = pathlib.Path(masked_dir)
    raw_logs = {p.name: p for p in sorted(rdir.glob("*.log")) if p.is_file()}
    masked_logs = {p.name: p for p in sorted(mdir.glob("*.log")) if p.is_file() and p.name != "MANIFEST.json"}
    pairs = [(raw_logs[name], masked_logs[name]) for name in sorted(raw_logs.keys() & masked_logs.keys())]
    unpaired_raw = len(raw_logs.keys() - masked_logs.keys())
    return pairs, unpaired_raw


def sample_records(
    pairs: list[tuple[pathlib.Path, pathlib.Path]],
    *,
    seed: int = 42,
    sample_size: int = 200,
) -> list[tuple[str, str]]:
    """Deterministically sample ~sample_size (raw_line, masked_line) pairs stratified by PLATE/CARD/PHONE + random."""
    rng = random.Random(seed)
    strata: dict[str, list[tuple[str, str]]] = {t: [] for t in MASK_TOKENS}
    other: list[tuple[str, str]] = []
    for raw_p, masked_p in pairs:
        r_lines = raw_p.read_text(encoding="utf-8", errors="replace").splitlines()
        m_lines = masked_p.read_text(encoding="utf-8", errors="replace").splitlines()
        for r_ln, m_ln in zip(r_lines, m_lines):
            placed = False
            for tok in MASK_TOKENS:
                if tok in m_ln:
                    strata[tok].append((r_ln, m_ln))
                    placed = True
                    break
            if not placed:
                other.append((r_ln, m_ln))

    per_bucket = max(1, sample_size // 4)
    chosen: list[tuple[str, str]] = []
    for tok in MASK_TOKENS:
        bucket = strata[tok]
        chosen.extend(rng.sample(bucket, min(len(bucket), per_bucket)))
    rem = max(0, sample_size - len(chosen))
    chosen.extend(rng.sample(other, min(len(other), rem)))
    return chosen


def _default_gitleaks(path: pathlib.Path) -> int:
    r = subprocess.run(["gitleaks", "detect", "--no-git", "--no-banner", "--source", str(path)], capture_output=True, text=True, timeout=60)
    return 0 if r.returncode == 0 else 1


def triple_gate_audit_json(
    audit_path: pathlib.Path,
    *,
    gitleaks_fn: Callable[[pathlib.Path], int] | None = None,
) -> dict[str, Any]:
    """Run mask.py scan + gitleaks + extended sk- scan on audit.json. Counts only."""
    text = audit_path.read_text(encoding="utf-8")
    mask_hits = 0 if mask(text) == text else 1
    ext_hits = len(EXTENDED_SECRET_RE.findall(text))
    gl_hits = int((gitleaks_fn or _default_gitleaks)(audit_path))
    total = mask_hits + ext_hits + gl_hits
    return {"ok": total == 0, "mask_hits": mask_hits, "extended_hits": ext_hits, "gitleaks_hits": gl_hits, "total_hits": total}


def run_masking_audit(
    *,
    raw_dir: str | pathlib.Path,
    masked_dir: str | pathlib.Path,
    audit_dir: str | pathlib.Path,
    eval_path: str | pathlib.Path,
    expected_eval_sha: str = LOCKED_EVAL_V2_SHA256,
    seed: int = 42,
    sample_size: int = 200,
    gitleaks_fn: Callable[[pathlib.Path], int] | None = None,
) -> dict[str, Any]:
    """Run deterministic in-memory raw-vs-masked audit and write counts-only audit.json into chmod 700 dir."""
    if not verify_locked_eval(eval_path, expected_eval_sha):
        raise LockedEvalMismatchError("locked eval v2 SHA-256 mismatch before audit")

    pairs, unpaired_raw = pair_log_files(raw_dir, masked_dir)
    samples = sample_records(pairs, seed=seed, sample_size=sample_size)

    tp = {"PLATE": 0, "CARD": 0, "PHONE": 0}
    total_masked = {"PLATE": 0, "CARD": 0, "PHONE": 0}
    real_pii_leaks = 0

    for raw_ln, masked_ln in samples:
        if "<PLATE>" in masked_ln:
            total_masked["PLATE"] += 1
            if PLATE_RAW_RE.search(raw_ln):
                tp["PLATE"] += 1
        if "<CARD>" in masked_ln:
            total_masked["CARD"] += 1
            if CARD_RAW_RE.search(raw_ln):
                tp["CARD"] += 1
        if "<PHONE>" in masked_ln:
            total_masked["PHONE"] += 1
            if PHONE_RAW_RE.search(raw_ln):
                tp["PHONE"] += 1
        if EMAIL_RE.search(masked_ln) or EXTENDED_SECRET_RE.search(masked_ln) or mask(masked_ln) != masked_ln:
            real_pii_leaks += 1

    precision = {
        k: round(tp[k] / total_masked[k], 4) if total_masked[k] > 0 else 1.0
        for k in ("PLATE", "CARD", "PHONE")
    }
    recommendation = "quarantine" if real_pii_leaks > 0 else "fix the masker"

    if not verify_locked_eval(eval_path, expected_eval_sha):
        raise LockedEvalMismatchError("locked eval v2 SHA-256 mismatch after audit")

    out_dir = pathlib.Path(audit_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    audit_file = out_dir / "audit.json"

    result = {
        "seed": seed,
        "paired_files": len(pairs),
        "unpaired_raw_files": unpaired_raw,
        "sampled_records": len(samples),
        "masked_counts": total_masked,
        "precision": precision,
        "real_pii_leak_count": real_pii_leaks,
        "recommendation": recommendation,
        "locked_eval_verified": True,
    }
    audit_file.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    gate = triple_gate_audit_json(audit_file, gitleaks_fn=gitleaks_fn)
    if not gate["ok"]:
        audit_file.unlink(missing_ok=True)
        raise TripleGateError(f"audit.json failed triple leak gate (hits={gate['total_hits']})")
    result["triple_gate"] = gate
    audit_file.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return result
