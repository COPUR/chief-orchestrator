#!/usr/bin/env bash
# Nightly ML training pipeline (PLT-165 / UC-PLT-62 / PLT-FS-13 / PLT-F95).
# Portable Linux VM script using Colab CLI 0.8.1 adapter with overlap lock, unit budget guard,
# triple leak gate, pinned locked eval v2 integrity check (start & end), and guaranteed runtime teardown trap.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -d "$SCRIPT_DIR/src" ]]; then
  WORK_ROOT="$SCRIPT_DIR"
else
  WORK_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
fi
cd "$WORK_ROOT"

DRY_RUN=0
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
fi

LOCK_FILE="${NIGHTLY_ML_LOCK:-/tmp/nightly-ml-training.lock}"
exec 9>"$LOCK_FILE"
flock -n 9 || { echo "nightly-ml-training already running; skipping overlap"; exit 0; }

UNIT_BUDGET="${NIGHTLY_ML_UNIT_BUDGET:-10}"
DRY_RUN_DRIVE="${NIGHTLY_ML_DRY_RUN_DRIVE:-1}"
readonly EVAL_V2="$HOME/agent-work/colab-data/eval_v2m/final/eval_locked_v2m.jsonl"
readonly EVAL_SHA="47c0ebdd5ea95a290222e6d092ea8c571f1e0de206409da629fcc2c97740fb45"
RUNTIME_ID="${NIGHTLY_ML_SESSION_NAME:-nightly-$(date -u +%m%d)}"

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

SESSION_STATE_DIR=""
if [[ "${DRY_RUN}" -eq 0 ]]; then
  SESSION_STATE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nightly-ml-session.XXXXXX")"
fi

cleanup() {
  local state="" sessions=""
  if [[ "${DRY_RUN}" -eq 0 && -n "${RUNTIME_ID}" && -f "$SESSION_STATE_DIR/state" ]]; then
    state="$(cat "$SESSION_STATE_DIR/state")" || state="opened"
    if [[ "$state" == "opened" ]]; then
      colab stop --session "${RUNTIME_ID}" || true
    elif [[ "$state" == "attempting" ]]; then
      # Creation failed or was interrupted; stop only if this run's session exists.
      if sessions="$(colab sessions 2>/dev/null)"; then
        if grep -qF -- "[$RUNTIME_ID] " <<<"$sessions"; then
          colab stop --session "${RUNTIME_ID}" || true
        fi
      else
        colab stop --session "${RUNTIME_ID}" || true
      fi
    fi
  fi
  if [[ -n "$SESSION_STATE_DIR" ]]; then
    rm -rf -- "$SESSION_STATE_DIR"
  fi
}
trap cleanup EXIT

verify_eval_sha "start"
echo "[nightly-ml] dry_run=$DRY_RUN unit_budget=$UNIT_BUDGET dry_run_drive=$DRY_RUN_DRIVE session=$RUNTIME_ID"

if [[ "$DRY_RUN" -eq 1 ]]; then
  PYTHONPATH=src python3 -c "import orchestrator.mask, orchestrator.nightly_ml"
  echo "[nightly-ml] dry-run mode: 0 Colab calls, 0 units spent"
  verify_eval_sha "end"
  exit 0
fi

set +e
PYTHONPATH=src python3 -c "import sys; from orchestrator.nightly_ml import run_nightly_cli_entrypoint; r = run_nightly_cli_entrypoint(scripts_dir='$SCRIPT_DIR', eval_path='$EVAL_V2', session_name='$RUNTIME_ID', unit_budget=float('$UNIT_BUDGET'), dry_run_drive=('$DRY_RUN_DRIVE' == '1'), session_state_path='$SESSION_STATE_DIR/state'); print(r); sys.exit(0 if r.get('status') in ('completed', 'skipped_night') else 1)"
PIPE_RC=$?
set -e
verify_eval_sha "end"
exit "$PIPE_RC"
