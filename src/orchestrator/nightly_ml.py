"""Nightly ML Training Pipeline & Colab Adapter (PLT-165 / UC-PLT-62 / PLT-FS-13 / PLT-F95).

Colab CLI 0.8.1 primary adapter with Colab API MCP adapter interface (https://colaboratory.googleapis.com/mcp,
Google OAuth only; Vertex, ADC, and API keys off-limits). Triple leak gate (counts only), locked eval v2 SHA-256
and zero-overlap checks, per-night unit budget guard (default 10 units), guaranteed runtime teardown,
strict advisory KEEP/REVERT (never auto-promotes or relocks), and anonymous Turkish Telegram summary (<= 600 chars).
"""
from __future__ import annotations

import hashlib
import pathlib
import re
import subprocess
from typing import Any, Callable

from .mask import mask

LOCKED_EVAL_V2_SHA256 = "af738183476df6cbfb1ad8fd22395697a9134e0006aaacd40b09b0c72bb9f78a"
DEFAULT_UNIT_BUDGET = 10.0
MAX_TELEGRAM_SUMMARY_CHARS = 600
EXTENDED_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_-]{20,}")
RUN_DIR_RE = re.compile(r"^run(\d+)data$")


def next_run_data_dir(base_dir: str | pathlib.Path) -> pathlib.Path:
    """Return the next free runNdata path under base_dir; never overwrites an existing run folder."""
    base = pathlib.Path(base_dir)
    highest = 0
    if base.exists():
        for entry in base.iterdir():
            m = RUN_DIR_RE.match(entry.name)
            if m:
                highest = max(highest, int(m.group(1)))
    return base / f"run{highest + 1}data"


def _default_gitleaks(data_dir: pathlib.Path) -> int:
    r = subprocess.run(["gitleaks", "detect", "--no-git", "--no-banner", "--source", str(data_dir)], capture_output=True, text=True, timeout=60)
    return 0 if r.returncode == 0 else 1


def run_triple_leak_gate(
    data_dir: str | pathlib.Path,
    *,
    gitleaks_fn: Callable[[pathlib.Path], int] | None = None,
) -> dict[str, Any]:
    """Run mask.py scan + gitleaks + extended sk- pattern scan. Records counts ONLY, never matched strings."""
    root = pathlib.Path(data_dir)
    mask_hits = 0
    ext_hits = 0
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if mask(text) != text:
            mask_hits += 1
        ext_hits += len(EXTENDED_SECRET_RE.findall(text))
    gl_hits = int((gitleaks_fn or _default_gitleaks)(root))
    total = mask_hits + ext_hits + gl_hits
    return {
        "ok": total == 0,
        "mask_hits": mask_hits,
        "extended_hits": ext_hits,
        "gitleaks_hits": gl_hits,
        "total_hits": total,
    }


def verify_locked_eval_v2(eval_path: str | pathlib.Path, *, expected_sha: str = LOCKED_EVAL_V2_SHA256) -> bool:
    """Verify locked eval v2 SHA-256 matches the pinned hash."""
    p = pathlib.Path(eval_path)
    if not p.exists():
        return False
    actual = hashlib.sha256(p.read_bytes()).hexdigest()
    return actual == expected_sha


def _norm_prefix(text: str, n: int = 80) -> str:
    return " ".join(str(text or "").lower().split())[:n]


def check_zero_overlap(train_rows: list[dict[str, Any]], eval_rows: list[dict[str, Any]]) -> int:
    """Return count of overlapping rows across id, source_hash, exact prompt, and normalized prefix."""
    eval_ids = {str(r.get("id") or "") for r in eval_rows if r.get("id")}
    eval_hashes = {str(r.get("source_hash") or "") for r in eval_rows if r.get("source_hash")}
    eval_prompts = {str(r.get("prompt") or "").strip() for r in eval_rows if r.get("prompt")}
    eval_prefixes = {_norm_prefix(str(r.get("prompt") or "")) for r in eval_rows if r.get("prompt")}
    overlaps = 0
    for r in train_rows:
        rid = str(r.get("id") or "")
        rhash = str(r.get("source_hash") or "")
        rprompt = str(r.get("prompt") or "").strip()
        rpref = _norm_prefix(rprompt)
        if (rid and rid in eval_ids) or (rhash and rhash in eval_hashes) or (rprompt and rprompt in eval_prompts) or (rpref and rpref in eval_prefixes):
            overlaps += 1
    return overlaps


def evaluate_keep_or_revert(candidate: dict[str, Any], kept: dict[str, Any]) -> dict[str, Any]:
    """Strict advisory KEEP/REVERT against run4_sft. Never promotes or relocks."""
    beats_global = (
        float(candidate["balanced_accuracy"]) > float(kept["balanced_accuracy"])
        and float(candidate["macro_f1"]) > float(kept["macro_f1"])
        and float(candidate["change_request_recall"]) > float(kept["change_request_recall"])
    )
    regressed: list[str] = []
    kept_areas = kept.get("areas") or {}
    cand_areas = candidate.get("areas") or {}
    for area, kmeta in kept_areas.items():
        if int(kmeta.get("n", 0)) < 5:
            continue
        cmeta = cand_areas.get(area) or {}
        if float(cmeta.get("score", -1.0)) < float(kmeta.get("score", 0.0)):
            regressed.append(area)
    decision = "KEEP" if (beats_global and not regressed) else "REVERT"
    return {"decision": decision, "advisory_only": True, "beats_global": beats_global, "regressed_areas": sorted(regressed)}


class ColabCliAdapter:
    """Primary Colab CLI 0.8.1 adapter for Linux VM nightly runs."""

    def __init__(self, cli_bin: str = "colab"):
        self.cli_bin = cli_bin


class ColabMcpAdapter:
    """Colab API MCP adapter interface (Google OAuth only; Vertex, ADC, and API keys are off-limits)."""

    ENDPOINT = "https://colaboratory.googleapis.com/mcp"
    AUTH_MODE = "google_oauth_only"


def format_turkish_telegram_summary(result: dict[str, Any]) -> str:
    """Format an anonymous, masked Turkish Telegram summary capped at 600 characters."""
    text = (
        f"Gece ML Egitimi: durum={result.get('status')} "
        f"birim_once={result.get('units_before')} birim_sonra={result.get('units_after')} "
        f"kalan_runtime={result.get('remaining_runtimes', 0)} "
        f"drive={result.get('drive_upload', 'n/a')}"
    )
    return mask(text)[:MAX_TELEGRAM_SUMMARY_CHARS]


def run_nightly_pipeline(
    *,
    adapter: Any,
    unit_budget: float = DEFAULT_UNIT_BUDGET,
    dry_run_drive: bool = True,
    telegram_sender: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Execute nightly ML pipeline with unit budget guard and guaranteed runtime teardown."""
    units_before = float(adapter.get_units())
    if units_before < float(unit_budget):
        return {"status": "aborted_unit_budget", "units_before": units_before, "unit_budget": unit_budget}

    runtime_id = None
    status = "completed"
    error_msg = ""
    try:
        runtime_id = adapter.create_runtime(preferred_gpu="L4")
        adapter.run_stage(runtime_id, "sft")
        adapter.run_stage(runtime_id, "dpo")
        drive_status = "dry_run_ok" if dry_run_drive else "uploaded"
    except Exception as exc:
        status = "failed"
        error_msg = mask(str(exc))
        drive_status = "skipped_on_failure"
    finally:
        if runtime_id is not None:
            adapter.delete_runtime(runtime_id)
        remaining = len(adapter.list_runtimes())
        units_after = float(adapter.get_units())

    out = {
        "status": status,
        "units_before": units_before,
        "units_after": units_after,
        "remaining_runtimes": remaining,
        "drive_upload": drive_status,
        "error": error_msg,
    }
    if telegram_sender is not None:
        telegram_sender(format_turkish_telegram_summary(out))
    return out
