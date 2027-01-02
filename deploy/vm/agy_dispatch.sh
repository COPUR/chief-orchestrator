#!/usr/bin/env bash
# agy_dispatch.sh FAM ORDER_FILE [CONVERSATION_ID]
# Portable Linux VM chief dispatcher supporting per-order Model and Effort settings (PLT-162 / UC-PLT-59).
# ISOLATED_AGY_DISPATCH_V1
# CHIEF_CONVERSATION_ROTATION_V1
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

HANDOFF_SUMMARY="${CHIEF_HANDOFF_SUMMARY:-}"
unset CHIEF_HANDOFF_SUMMARY
if [[ "${CHIEF_ROTATION_FRESH:-}" == "1" ]]; then
  CONV=""
  ROTATED="${CHIEF_ROTATED_CONVERSATION:-}"
  if [[ -n "$ROTATED" && -f "$STATE_DIR/$FAM.conversation" && "$(cat "$STATE_DIR/$FAM.conversation")" == "$ROTATED" ]]; then
    rm -f "$STATE_DIR/$FAM.conversation"
  fi
elif [[ -z "$CONV" && -s "$STATE_DIR/$FAM.conversation" ]]; then
  CONV="$(cat "$STATE_DIR/$FAM.conversation")"
fi
unset CHIEF_ROTATION_FRESH CHIEF_ROTATED_CONVERSATION

# A reused family conversation keeps the command working directory of the isolated workspace in which it
# was created. Once that workspace has been cleaned up, later dispatches in the conversation fail
# ("no such directory") and the chief reports blocked. Before resuming, check that the conversation's
# original workspace still exists; otherwise drop the pointer and start a fresh conversation.
CONV_WS_MAP="$STATE_DIR/$FAM.conversation-workspaces.json"
if [[ -n "$CONV" ]]; then
  CONV_WS="$(python3 - "$CONV_WS_MAP" "$CONV" "$RESULT_DIR" "$FAM" <<'PY'
import glob, json, os, sys
map_path, conv, result_dir, fam = sys.argv[1:5]
ws = ""
try:
    data = json.load(open(map_path))
    if isinstance(data, dict):
        ws = str(data.get(conv) or "")
except (OSError, ValueError):
    pass
if not ws:
    # Fall back to dispatch results: the workspace of the first dispatch that used this conversation.
    for path in sorted(glob.glob(os.path.join(result_dir, fam + "-*.json")), key=os.path.getmtime):
        if path.endswith(".raw.json"):
            continue
        try:
            rec = json.load(open(path))
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("conversation_id") == conv and rec.get("workspace"):
            ws = str(rec["workspace"])
            break
print(ws)
PY
)"
  if [[ -n "$CONV_WS" && ! -d "$CONV_WS" ]]; then
    echo "agy_dispatch: conversation $CONV workspace no longer exists; starting a fresh conversation for $FAM" >&2
    if [[ -f "$STATE_DIR/$FAM.conversation" && "$(cat "$STATE_DIR/$FAM.conversation")" == "$CONV" ]]; then
      mv -f "$STATE_DIR/$FAM.conversation" "$STATE_DIR/$FAM.conversation.stale-workspace-$(date +%Y%m%d-%H%M%S)"
    fi
    CONV=""
  fi
fi

ARGS=(-p "$PROMPT" --output-format json --print-timeout "$TIMEOUT" --mode "$MODE" --sandbox)
# agy 1.6.6 rejects --effort for models whose name already encodes the effort tier (e.g. gemini-4-neon-xhigh).
# Effort stays mandatory and validated above (fail closed); only the CLI flag is omitted in that case.
case "$MODEL" in
  *-"$EFFORT") ;;
  *) ARGS+=(--effort "$EFFORT") ;;
esac
[[ -n "$MODEL" ]] && ARGS+=(--model "$MODEL")
[[ -n "$CONV" ]] && ARGS+=(--conversation "$CONV")
[[ -f "$SCHEMA" ]] && ARGS+=(--json-schema "$SCHEMA")
[[ -n "${AGY_AGENT_NAME:-}" ]] && ARGS+=(--agent "$AGY_AGENT_NAME")

TS="$(date +%Y%m%d-%H%M%S)"
OUT="$RESULT_DIR/$FAM-$TS.json"
RAW="$RESULT_DIR/$FAM-$TS.raw.json"

# Every dispatch gets an independent clone. CHIEF_WORK_DIR only identifies a possible source checkout.
ISOLATION="$(cd "$(dirname "$0")" && pwd)/agy_isolated_workspace.py"
[[ -f "$ISOLATION" ]] || { echo "isolated dispatch helper missing: refusing dispatch" >&2; exit 2; }
DISPATCH_META="$(python3 "$ISOLATION" prepare "$FAM" "$ORDER")" || { echo "cannot prepare isolated dispatch workspace" >&2; exit 2; }
finish_isolation() {
  python3 "$ISOLATION" finish "$DISPATCH_META" >&2 || true
}
trap finish_isolation EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
python3 "$ISOLATION" guard "$DISPATCH_META"
WORK_DIR="$(python3 "$ISOLATION" get "$DISPATCH_META" workspace)"
RUN_DIR="$(python3 "$ISOLATION" get "$DISPATCH_META" run)"
ISOLATED_BRANCH="$(python3 "$ISOLATION" get "$DISPATCH_META" branch)"
RECOVERED="$(python3 "$ISOLATION" get "$DISPATCH_META" recovered)"

ISOLATION_NOTE="Your isolated Git workspace is $WORK_DIR (branch $ISOLATED_BRANCH). Run all repository commands and edits there, even if the order or an earlier conversation mentions a shared checkout. Do not modify shared family checkouts under $HOME/agent-work or the orchestrator runtime. For another repository, clone it beside this workspace inside $RUN_DIR."
if [[ -n "$RECOVERED" ]]; then
  ISOLATION_NOTE="$ISOLATION_NOTE Previous unpublished work: $RECOVERED."
fi
ARGS[1]="$PROMPT"$'\n\n'"$ISOLATION_NOTE"
if [[ -n "$HANDOFF_SUMMARY" ]]; then
  ARGS[1]="${ARGS[1]}"$'\n\n'"$HANDOFF_SUMMARY"
fi

run_agy() {
  set +e
  (
    cd "$WORK_DIR" || exit 2
    export PATH="$RUN_DIR/bin:$PATH"
    export CHIEF_WORK_DIR="$WORK_DIR" CHIEF_DISPATCH_WORKSPACE="$WORK_DIR"
    CHIEF_FAMILY="$FAM" agy "${ARGS[@]}"
  ) > "$RAW" 2> "$RESULT_DIR/$FAM-$TS.err"
  RC=$?
  set -e
}
run_agy
# A stored family conversation that agy no longer knows fails every later dispatch of that family
# ("conversation ... not found"). Drop the stale pointer and start one fresh conversation instead.
STALE_CONV=""
if (( RC != 0 )) && [[ -n "$CONV" ]] && grep -q "conversation .* not found" "$RAW" "$RESULT_DIR/$FAM-$TS.err" 2>/dev/null; then
  STALE_CONV="$CONV"
  FRESH=()
  skip=0
  for (( i=0; i<${#ARGS[@]}; i++ )); do
    if (( skip )); then skip=0; continue; fi
    if [[ "${ARGS[$i]}" == "--conversation" ]]; then skip=1; continue; fi
    FRESH+=("${ARGS[$i]}")
  done
  ARGS=("${FRESH[@]}")
  CONV=""
  if [[ -f "$STATE_DIR/$FAM.conversation" && "$(cat "$STATE_DIR/$FAM.conversation")" == "$STALE_CONV" ]]; then
    rm -f "$STATE_DIR/$FAM.conversation"
  fi
  run_agy
fi
if [[ ! -e "$RAW" ]]; then : > "$RAW"; fi

python3 - "$RAW" "$OUT" "$FAM" "$ORDER" "$RC" "$STATE_DIR/$FAM.conversation" "$WORK_DIR" "$STALE_CONV" "$CONV" "$CONV_WS_MAP" <<'PY'
import json, os, sys
raw, out, fam, order, rc, convfile, workspace = sys.argv[1:8]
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
stale = sys.argv[8] if len(sys.argv) > 8 else ""
if conv and not (stale and conv == stale and rc != 0):
    open(convfile, "w").write(conv)
# Remember the workspace in which each conversation was created (its command working directory).
resumed = sys.argv[9] if len(sys.argv) > 9 else ""
map_path = sys.argv[10] if len(sys.argv) > 10 else ""
if conv and map_path and not (resumed and resumed == conv):
    try:
        mapping = json.load(open(map_path))
        if not isinstance(mapping, dict):
            mapping = {}
    except (OSError, ValueError):
        mapping = {}
    mapping.setdefault(conv, workspace)
    tmp = map_path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(mapping, fh, sort_keys=True)
    os.replace(tmp, map_path)
json.dump({"family": fam, "order": order, "exit_code": rc, "conversation_id": conv,
           "workspace": workspace,
           "status": "ok" if rc == 0 else "failed", "result": data}, open(out, "w"), ensure_ascii=False, indent=1)
print(out)
PY
exit $RC
