#!/usr/bin/env bash
# Nightly ML training pipeline (PLT-165 / UC-PLT-62 / PLT-FS-13 / PLT-F95).
# Portable Linux VM script using Colab CLI 0.8.1 adapter with overlap lock, unit budget guard,
# triple leak gate, locked eval v2 integrity check, and guaranteed runtime teardown trap.
set -euo pipefail

LOCK_FILE="${NIGHTLY_ML_LOCK:-/tmp/nightly-ml-training.lock}"
exec 9>"$LOCK_FILE"
flock -n 9 || { echo "nightly-ml-training already running; skipping overlap"; exit 0; }

UNIT_BUDGET="${NIGHTLY_ML_UNIT_BUDGET:-10}"
DRY_RUN_DRIVE="${NIGHTLY_ML_DRY_RUN_DRIVE:-1}"
EVAL_V2="${LOCKED_EVAL_V2:-$HOME/agent-work/colab-data/locked-eval/eval_locked_v2.jsonl}"
EVAL_SHA="af738183476df6cbfb1ad8fd22395697a9134e0006aaacd40b09b0c72bb9f78a"
RUNTIME_ID=""

cleanup() {
  if [[ -n "$RUNTIME_ID" ]]; then
    colab runtime delete "$RUNTIME_ID" || true
  fi
}
trap cleanup EXIT

echo "[nightly-ml] unit_budget=$UNIT_BUDGET dry_run_drive=$DRY_RUN_DRIVE eval_sha=$EVAL_SHA"
