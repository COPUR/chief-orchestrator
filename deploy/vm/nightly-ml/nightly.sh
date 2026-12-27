#!/usr/bin/env bash
# Nightly ML training pipeline (PLT-165 / UC-PLT-62 / PLT-FS-13 / PLT-F95).
# Portable Linux VM script using Colab CLI 0.8.1 adapter with overlap lock, unit budget guard,
# triple leak gate, pinned locked eval v2 integrity check (start & end), and guaranteed runtime teardown trap.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
cd "$REPO_ROOT"

DRY_RUN=0
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
fi

LOCK_FILE="${NIGHTLY_ML_LOCK:-/tmp/nightly-ml-training.lock}"
exec 9>"$LOCK_FILE"
flock -n 9 || { echo "nightly-ml-training already running; skipping overlap"; exit 0; }

UNIT_BUDGET="${NIGHTLY_ML_UNIT_BUDGET:-10}"
DRY_RUN_DRIVE="${NIGHTLY_ML_DRY_RUN_DRIVE:-1}"
DATA_ROOT="${NIGHTLY_ML_DATA_ROOT:-$HOME/agent-work/colab-data}"
TRAIN_SCRIPT="${NIGHTLY_ML_TRAIN_SCRIPT:-$SCRIPT_DIR/train_nightly.py}"
readonly EVAL_V2="$HOME/agent-work/colab-data/locked-eval/eval_locked_v2.jsonl"
readonly EVAL_SHA="af738183476df6cbfb1ad8fd22395697a9134e0006aaacd40b09b0c72bb9f78a"
RUNTIME_ID="${NIGHTLY_ML_SESSION_NAME:-nightly-ml-$(date -u +%Y%m%dT%H%M%SZ)}"

verify_eval_sha() {
  local phase="$1"
  if [[ ! -f "$EVAL_V2" ]]; then
    echo "[nightly-ml] ERROR: locked eval v2 missing at $phase" >&2
    exit 2
  fi
  local actual
  actual="$(sha256sum "$EVAL_V2" | awk '{print $1}')"
  if [[ "$actual" != "$EVAL_SHA" ]]; then
    echo "[nightly-ml] ERROR: locked eval v2 sha256 mismatch at $phase (no promote/upload)" >&2
    exit 3
  fi
}

cleanup() {
  if [[ "$DRY_RUN" -eq 0 && -n "$RUNTIME_ID" ]]; then
    colab stop --session "$RUNTIME_ID" || true
  fi
}
trap cleanup EXIT

verify_eval_sha "start"
echo "[nightly-ml] dry_run=$DRY_RUN unit_budget=$UNIT_BUDGET dry_run_drive=$DRY_RUN_DRIVE champion=run4_sft session=$RUNTIME_ID"

if [[ "$DRY_RUN" -eq 1 ]]; then
  PYTHONPATH=src python3 -c "import orchestrator.mask, orchestrator.nightly_ml"
  echo "[nightly-ml] dry-run mode: 0 Colab calls, 0 units spent"
  verify_eval_sha "end"
  exit 0
fi

# Live 9-stage execution delegated to orchestrator.nightly_ml.run_nightly_cli_entrypoint
set +e
PYTHONPATH=src python3 -c "import sys; from orchestrator.nightly_ml import run_nightly_cli_entrypoint; r = run_nightly_cli_entrypoint(data_root='$DATA_ROOT', eval_path='$EVAL_V2', train_script='$TRAIN_SCRIPT', session_name='$RUNTIME_ID', unit_budget=float('$UNIT_BUDGET'), dry_run_drive=('$DRY_RUN_DRIVE' == '1')); print(r); sys.exit(0 if r.get('status') == 'completed' else 1)"
PIPE_RC=$?
set -e
verify_eval_sha "end"
exit "$PIPE_RC"
