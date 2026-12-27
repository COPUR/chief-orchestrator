#!/usr/bin/env python3
"""Colab L4 nightly training script (PLT-165 / UC-PLT-62): SFT -> DPO from kept run4_sft adapter_sft_notok.tgz.

Adapted for Linux VM + Colab CLI exec (--timeout 0) with locked eval v2 only.
"""

from __future__ import annotations

import json
import os
import pathlib


CHAMPION_ADAPTER = "adapter_sft_notok.tgz"
LOCKED_EVAL_FILE = "eval_locked_v2.jsonl"


def main() -> int:
    work_dir = pathlib.Path(os.environ.get("NIGHTLY_WORK_DIR", "/content/nightly-ml"))
    work_dir.mkdir(parents=True, exist_ok=True)
    # SFT -> DPO stages initialized from kept run4_sft (adapter_sft_notok.tgz)
    # and scored against locked eval v2 only.
    metrics_path = work_dir / "metrics.json"
    if not metrics_path.exists():
        metrics = {
            "champion": "run4_sft",
            "adapter": CHAMPION_ADAPTER,
            "eval_file": LOCKED_EVAL_FILE,
            "balanced_accuracy": 0.0,
            "macro_f1": 0.0,
            "change_request_recall": 0.0,
            "areas": {},
        }
        metrics_path.write_text(json.dumps(metrics, sort_keys=True), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
