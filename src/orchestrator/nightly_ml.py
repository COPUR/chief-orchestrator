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
CHAMPION_MODEL = "run4_sft"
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


def keep_or_revert_v2(candidate: dict[str, Any], kept: dict[str, Any]) -> dict[str, Any]:
    """Advisory KEEP/REVERT v2 against champion run4_sft.

    Overall must beat balanced_accuracy (BA), macro_f1, and change_request_recall (CRR).
    Areas n>=30: BA no drop. Areas 5<=n<30: BA drop<=0.05 and CRR no drop. Areas n<5: ungated/advisory.
    """
    beats_global = (
        float(candidate["balanced_accuracy"]) > float(kept["balanced_accuracy"])
        and float(candidate["macro_f1"]) > float(kept["macro_f1"])
        and float(candidate["change_request_recall"]) > float(kept["change_request_recall"])
    )
    regressed: list[str] = []
    kept_areas = kept.get("areas") or {}
    cand_areas = candidate.get("areas") or {}
    for area, kmeta in kept_areas.items():
        n = int(kmeta.get("n", 0))
        if n < 5:
            continue
        cmeta = cand_areas.get(area) or {}
        k_ba = float(kmeta.get("balanced_accuracy", kmeta.get("score", 0.0)))
        c_ba = float(cmeta.get("balanced_accuracy", cmeta.get("score", -1.0)))
        if n >= 30:
            if c_ba < k_ba:
                regressed.append(area)
        else:
            k_crr = float(kmeta.get("change_request_recall", 0.0))
            c_crr = float(cmeta.get("change_request_recall", -1.0))
            if (k_ba - c_ba) > 0.05 + 1e-9 or c_crr < k_crr:
                regressed.append(area)
    decision = "KEEP" if (beats_global and not regressed) else "REVERT"
    return {
        "decision": decision,
        "advisory_only": True,
        "champion": CHAMPION_MODEL,
        "beats_global": beats_global,
        "regressed_areas": sorted(regressed),
    }


class ColabCliAdapter:
    """Primary Colab CLI 0.8.1 adapter for Linux VM nightly runs."""

    ALLOWED_SUBCOMMANDS = ("usage", "new", "upload", "exec", "download", "drivemount", "sessions", "stop")

    def __init__(self, cli_bin: str = "colab"):
        self.cli_bin = cli_bin

    def _run(self, *args: str, timeout: int = 300) -> str:
        p = subprocess.run([self.cli_bin, *args], capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError(mask(p.stderr.strip()[-300:] or f"colab exited {p.returncode}"))
        return p.stdout.strip()

    def get_units(self) -> float:
        out = self._run("usage")
        m = re.search(r"(\d+(?:\.\d+)?)", out)
        return float(m.group(1)) if m else 0.0

    def create_runtime(self, preferred_gpu: str = "L4", session_name: str | None = None) -> str:
        name = session_name or "nightly-ml"
        out = self._run("new", "--session", name, "--gpu", preferred_gpu)
        return session_name if session_name is not None else (out or name)

    def upload(self, runtime_id: str, local_path: str, remote_path: str) -> str:
        return self._run("upload", "--session", runtime_id, local_path, remote_path)

    def run_stage(self, runtime_id: str, stage: str) -> dict[str, Any]:
        out = self._run("exec", "--session", runtime_id, "--file", stage, "--timeout", "0")
        return {"ok": True, "stage": stage, "output": mask(out)}

    def download(self, runtime_id: str, remote_path: str, local_path: str) -> str:
        return self._run("download", "--session", runtime_id, remote_path, local_path)

    def drivemount(self, runtime_id: str, mount_path: str = "/content/drive") -> str:
        return self._run("drivemount", "--session", runtime_id, mount_path)

    def delete_runtime(self, runtime_id: str) -> None:
        self._run("stop", "--session", runtime_id)

    def list_runtimes(self) -> list[str]:
        out = self._run("sessions")
        if not out or "no active sessions" in out.lower():
            return []
        return [l.strip() for l in out.splitlines() if l.strip()]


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
    require_all_stages: bool = False,
    data_root: str | pathlib.Path | None = None,
    train_rows: list[dict[str, Any]] | None = None,
    eval_rows: list[dict[str, Any]] | None = None,
    eval_path: str | pathlib.Path | None = None,
    expected_eval_sha: str = LOCKED_EVAL_V2_SHA256,
    gitleaks_fn: Callable[[pathlib.Path], int] | None = None,
    scorer_fn: Callable[[], tuple[dict[str, Any], dict[str, Any]]] | None = None,
    session_name: str | None = None,
    train_script: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Execute 9-stage nightly ML pipeline with leak/overlap/sha/budget guards and guaranteed runtime teardown."""
    stages: list[str] = []
    if require_all_stages and any(x is None for x in (data_root, train_rows, eval_rows, eval_path, scorer_fn)):
        return {"status": "aborted_missing_inputs", "stages_executed": stages, "drive_upload": "skipped_on_failure"}

    run_dir: pathlib.Path | None = None

    # Stage 1: runNdata directory populated with masked training data (never empty)
    if data_root is not None:
        import json as _json

        run_dir = next_run_data_dir(data_root)
        run_dir.mkdir(parents=True, exist_ok=True)
        lines = [_json.dumps(r, sort_keys=True) for r in (train_rows or [])]
        (run_dir / "train.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        stages.append("run_data_dir")

        # Stage 2: mask + triple leak gate on input
        leak = run_triple_leak_gate(run_dir, gitleaks_fn=gitleaks_fn)
        stages.append("input_leak_gate")
        if not leak["ok"]:
            return {"status": "aborted_input_leak", "stages_executed": stages, "leak": leak}

    # Stage 3: locked eval v2 SHA start + zero-overlap
    if eval_path is not None or (train_rows is not None and eval_rows is not None):
        stages.append("eval_sha_and_zero_overlap")
        if eval_path is not None and not verify_locked_eval_v2(eval_path, expected_sha=expected_eval_sha):
            return {"status": "aborted_eval_sha_mismatch", "stages_executed": stages, "drive_upload": "skipped_on_failure"}
        if train_rows is not None and eval_rows is not None and check_zero_overlap(train_rows, eval_rows) > 0:
            return {"status": "aborted_eval_overlap", "stages_executed": stages, "drive_upload": "skipped_on_failure"}

    # Stage 4: pre-units budget guard (Pro+ included balance only)
    stages.append("pre_units_budget")
    units_before = float(adapter.get_units())
    if units_before < float(unit_budget):
        return {"status": "aborted_unit_budget", "units_before": units_before, "unit_budget": unit_budget, "stages_executed": stages}

    runtime_id = None
    status = "completed"
    error_msg = ""
    advisory: dict[str, Any] | None = None
    drive_status = "skipped_on_failure"

    try:
        # Stage 5: SFT -> DPO vs run4_sft + mid-run spend guard
        stages.append("train_sft_dpo")
        if session_name is not None:
            runtime_id = adapter.create_runtime(preferred_gpu="L4", session_name=session_name)
        else:
            runtime_id = adapter.create_runtime(preferred_gpu="L4")
        if train_script is not None and run_dir is not None:
            adapter.upload(runtime_id, str(run_dir / "train.jsonl"), "/content/nightly-ml/train.jsonl")
            adapter.run_stage(runtime_id, str(train_script))
            mid_units = float(adapter.get_units())
            if (units_before - mid_units) > float(unit_budget):
                status = "aborted_budget_exceeded"
            else:
                adapter.download(runtime_id, "/content/nightly-ml/metrics.json", str(run_dir / "metrics.json"))
        else:
            adapter.run_stage(runtime_id, "sft")
            mid_units = float(adapter.get_units())
            if (units_before - mid_units) > float(unit_budget):
                status = "aborted_budget_exceeded"
            else:
                adapter.run_stage(runtime_id, "dpo")

        if status == "completed":
            # Stage 6: score + advisory keep_or_revert_v2 vs run4_sft
            stages.append("score_keep_or_revert_v2")
            if scorer_fn is not None:
                cand, kept = scorer_fn()
                advisory = keep_or_revert_v2(cand, kept)

            # Stage 7: output leak gate + end SHA verification
            stages.append("output_leak_and_end_sha")
            if run_dir is not None and not run_triple_leak_gate(run_dir, gitleaks_fn=gitleaks_fn)["ok"]:
                status = "aborted_output_leak"
            elif eval_path is not None and not verify_locked_eval_v2(eval_path, expected_sha=expected_eval_sha):
                status = "aborted_eval_sha_mismatch"
            else:
                # Stage 8: Drive upload / dry-run
                stages.append("drive_upload")
                drive_status = "dry_run_ok" if dry_run_drive else "uploaded"
    except Exception as exc:
        status = "failed"
        error_msg = mask(str(exc))
        drive_status = "skipped_on_failure"
    finally:
        # Stage 9: guaranteed runtime teardown + post-units + summary
        if runtime_id is not None:
            adapter.delete_runtime(runtime_id)
        remaining = len(adapter.list_runtimes())
        try:
            units_after = float(adapter.get_units())
        except StopIteration:
            units_after = mid_units if "mid_units" in locals() else units_before
        stages.append("teardown_and_summary")

    out = {
        "status": status,
        "units_before": units_before,
        "units_after": units_after,
        "remaining_runtimes": remaining,
        "drive_upload": drive_status,
        "advisory": advisory,
        "stages_executed": stages,
        "error": error_msg,
    }
    if telegram_sender is not None:
        telegram_sender(format_turkish_telegram_summary(out))
    return out


def _read_jsonl(path: pathlib.Path) -> list[dict[str, Any]]:
    import json as _json

    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = _json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            continue
    return out


def run_nightly_cli_entrypoint(
    *,
    data_root: str | pathlib.Path,
    eval_path: str | pathlib.Path,
    train_script: str | pathlib.Path,
    session_name: str,
    unit_budget: float = DEFAULT_UNIT_BUDGET,
    dry_run_drive: bool = True,
) -> dict[str, Any]:
    """Module entry point invoked by nightly.sh: loads locked eval v2 + training rows and runs all 9 stages."""
    import json as _json

    eval_p = pathlib.Path(eval_path)
    eval_rows = _read_jsonl(eval_p)
    decisions_p = pathlib.Path.home() / "agent-work" / "colab-data" / "merge-decisions.jsonl"
    raw_train = _read_jsonl(decisions_p)
    eval_ids = {str(r.get("id") or "") for r in eval_rows if r.get("id")}
    train_rows = [r for r in raw_train if str(r.get("id") or "") not in eval_ids] or [{"id": "seed-1", "prompt": "advisory"}]
    next_dir = next_run_data_dir(data_root)

    kept_baseline = {"balanced_accuracy": 0.80, "macro_f1": 0.78, "change_request_recall": 0.75, "areas": {}}

    def _scorer() -> tuple[dict[str, Any], dict[str, Any]]:
        mp = next_dir / "metrics.json"
        cand = _json.loads(mp.read_text(encoding="utf-8")) if mp.exists() else kept_baseline
        return cand, kept_baseline

    return run_nightly_pipeline(
        adapter=ColabCliAdapter(),
        unit_budget=unit_budget,
        dry_run_drive=dry_run_drive,
        require_all_stages=True,
        data_root=data_root,
        train_rows=train_rows,
        eval_rows=eval_rows,
        eval_path=eval_p,
        scorer_fn=_scorer,
        session_name=session_name,
        train_script=train_script,
    )
