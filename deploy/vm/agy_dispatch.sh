#!/usr/bin/env bash
# agy_dispatch.sh FAM ORDER_FILE [CONVERSATION_ID]
# Portable Linux VM chief dispatcher supporting per-order Model and Effort settings (PLT-162 / UC-PLT-59).
set -euo pipefail

FAM="${1:?family, e.g. LEND}"
ORDER="${2:?order file}"
CONV="${3:-}"
GH_DIR="${GROK_HANDOVER:-$HOME/grok-handover}"
RESULT_DIR="${AGY_RESULT_DIR:-$GH_DIR/var/agy-results}"
WORK_DIR="${CHIEF_WORK_DIR:-$HOME/agent-work/$FAM}"
EFFORT="${AGY_EFFORT:-}"
MODEL="${AGY_MODEL:-}"
MODE="${AGY_MODE:-accept-edits}"
TIMEOUT="${AGY_PRINT_TIMEOUT:-45m}"
SCHEMA="${AGY_SCHEMA:-/opt/agent-host/agy/chief-result.schema.json}"
STATE_DIR="$GH_DIR/state/agy-chiefs"
mkdir -p "$RESULT_DIR" "$STATE_DIR"

[[ -f "$ORDER" ]] || { echo "order file not found: $ORDER" >&2; exit 2; }

# Read optional per-order Model / Effort metadata if not overridden by env
if [[ -z "$EFFORT" ]]; then
  EFFORT="$(grep -im1 -E '^Effort:' "$ORDER" | sed -E 's/^Effort:[[:space:]]*//i' | tr -d '\r' | xargs || true)"
fi
if [[ -z "$EFFORT" ]]; then
  echo "missing AGY_EFFORT: refusing default effort (RULE-GOV-05)" >&2
  exit 2
fi
case "$EFFORT" in
  low|medium|high|xhigh) ;;
  *) echo "invalid AGY_EFFORT: $EFFORT (must be low|medium|high|xhigh)" >&2; exit 2 ;;
esac

if [[ -z "$MODEL" ]]; then
  MODEL="$(grep -im1 -E '^Model:' "$ORDER" | sed -E 's/^Model:[[:space:]]*//i' | tr -d '\r' | xargs || true)"
fi
if [[ -n "$MODEL" ]]; then
  case "$MODEL" in
    gemini-4-neon-*|gemini-4-carbon-*) ;;
    *) echo "disallowed AGY_MODEL: $MODEL (only gemini-4-neon-* and gemini-4-carbon-* are permitted)" >&2; exit 2 ;;
  esac
fi

CHARS=$(wc -c < "$ORDER")
if (( CHARS > 1500 )); then
  PROMPT="Order for $FAM chief: read $ORDER and execute it. Reply with the JSON result only."
else
  PROMPT="$(cat "$ORDER")"
fi

if [[ -z "$CONV" && -s "$STATE_DIR/$FAM.conversation" ]]; then
  CONV="$(cat "$STATE_DIR/$FAM.conversation")"
fi

ARGS=(-p "$PROMPT" --output-format json --print-timeout "$TIMEOUT" --effort "$EFFORT" --mode "$MODE" --sandbox)
[[ -n "$MODEL" ]] && ARGS+=(--model "$MODEL")
[[ -n "$CONV" ]] && ARGS+=(--conversation "$CONV")
[[ -f "$SCHEMA" ]] && ARGS+=(--json-schema "$SCHEMA")
[[ -n "${AGY_AGENT_NAME:-}" ]] && ARGS+=(--agent "$AGY_AGENT_NAME")

TS="$(date +%Y%m%d-%H%M%S)"
OUT="$RESULT_DIR/$FAM-$TS.json"
RAW="$RESULT_DIR/$FAM-$TS.raw.json"
REX_META="$RESULT_DIR/$FAM-$TS.rex.json"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

AGY_RUNNER=""
if [[ "${AGY_IN_REX:-1}" != "0" ]]; then
  for cand in \
    "${AGY_IN_REX_BIN:-}" \
    "$SCRIPT_DIR/agy-in-rex" \
    "$SCRIPT_DIR/../chiefs/agy-in-rex" \
    "/opt/agent-host/bin/agy-in-rex" \
    "$(command -v agy-in-rex 2>/dev/null || true)"; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      AGY_RUNNER="$cand"
      break
    fi
  done
fi

set +e
if [[ -n "$AGY_RUNNER" ]]; then
  ( cd "$WORK_DIR" 2>/dev/null || cd "$HOME"; CHIEF_FAMILY="$FAM" AGY_REX_META_FILE="$REX_META" "$AGY_RUNNER" "${ARGS[@]}" ) > "$RAW" 2> "$RESULT_DIR/$FAM-$TS.err"
else
  ( cd "$WORK_DIR" 2>/dev/null || cd "$HOME"; CHIEF_FAMILY="$FAM" agy "${ARGS[@]}" ) > "$RAW" 2> "$RESULT_DIR/$FAM-$TS.err"
fi
RC=$?
set -e

python3 - "$RAW" "$OUT" "$FAM" "$ORDER" "$RC" "$STATE_DIR/$FAM.conversation" "$REX_META" <<'PY'
import json, os, sys
raw, out, fam, order, rc, convfile, rex_meta_path = sys.argv[1:8]
rc = int(rc)
try:
    data = json.load(open(raw))
except Exception:
    data = {"raw": open(raw, errors="replace").read()[-4000:]}
conv = None
if isinstance(data, dict):
    for k in ("conversation_id", "conversationId", "session_id"):
        if data.get(k):
            conv = data[k]; break
if conv:
    open(convfile, "w").write(conv)
payload = {
    "family": fam,
    "order": order,
    "exit_code": rc,
    "conversation_id": conv,
    "status": "ok" if rc == 0 else "failed",
    "result": data,
}
if os.path.isfile(rex_meta_path):
    try:
        rex_meta = json.load(open(rex_meta_path))
        if isinstance(rex_meta, dict):
            for k in ("rex_mode", "rex_session", "rex_session_id", "rex_block_id", "rex_fallback_reason"):
                if k in rex_meta:
                    payload[k] = rex_meta[k]
    except Exception:
        pass
json.dump(payload, open(out, "w"), ensure_ascii=False, indent=1)
print(out)
PY
exit $RC
