#!/usr/bin/env bash
# setup-agy-in-rex.sh - install deploy/chiefs/agy-in-rex and route /opt/agent-host/bin/agy_dispatch.sh through it.
# EL-127 (Ali, 24 Dec 2026 14:32 TSI: "agy seflere buradan baglansin"). Idempotent. Restarts no worker:
# agy_dispatch.sh is replaced atomically (rename), so a dispatch already running keeps its old copy, and the
# next dispatch of every family picks up the new one.
#
# Usage (inside the VM): sudo bash deploy/chiefs/setup-agy-in-rex.sh [install|status|uninstall]
set -euo pipefail
CMD="${1:-install}"
HERE="$(cd "$(dirname "$0")" && pwd)"
BIN="${AGY_BIN_DIR:-/opt/agent-host/bin}"
SRC="${AGY_IN_REX_SRC:-$HERE/agy-in-rex}"
DISPATCH="$BIN/agy_dispatch.sh"
WRAPPER="$BIN/agy-in-rex"
BAK="$DISPATCH.bak-before-agy-in-rex"
OLD='CHIEF_FAMILY="$FAM" agy "${ARGS[@]}"'
NEW='CHIEF_FAMILY="$FAM" agy-in-rex "${ARGS[@]}"'

SUDO=""
if [ ! -w "$BIN" ]; then SUDO="sudo"; fi

routed() { grep -qF "$NEW" "$DISPATCH" || grep -qF 'AGY_IN_REX_BIN' "$DISPATCH"; }

case "$CMD" in
  install)
    $SUDO install -m 0755 "$SRC" "$WRAPPER.new" && $SUDO mv -f "$WRAPPER.new" "$WRAPPER"
    if routed; then
      echo "dispatch already routed through agy-in-rex"
    else
      grep -qF "$OLD" "$DISPATCH" || { echo "agy call not found in $DISPATCH" >&2; exit 3; }
      [ -e "$BAK" ] || $SUDO cp -p "$DISPATCH" "$BAK"
      tmp="$(mktemp "$BIN/.agy_dispatch.XXXXXX")"
      OLD="$OLD" NEW="$NEW" python3 - "$DISPATCH" "$tmp" <<'PY'
import os, sys
src, dst = sys.argv[1], sys.argv[2]
text = open(src).read()
open(dst, "w").write(text.replace(os.environ["OLD"], os.environ["NEW"], 1))
PY
      bash -n "$tmp"
      $SUDO chown --reference="$DISPATCH" "$tmp" 2>/dev/null || true
      $SUDO chmod 0755 "$tmp"
      $SUDO mv -f "$tmp" "$DISPATCH"
      echo "dispatch routed through agy-in-rex"
    fi
    ;&
  status)
    echo "wrapper: $([ -x "$WRAPPER" ] && echo installed || echo missing)"
    echo "dispatch: $(routed && echo 'via agy-in-rex' || echo 'direct agy')"
    ;;
  uninstall)
    if [ -e "$BAK" ]; then $SUDO cp -p "$BAK" "$DISPATCH.restore" && $SUDO mv -f "$DISPATCH.restore" "$DISPATCH"; echo "dispatch restored from $BAK"; fi
    ;;
  *) echo "usage: $0 install|status|uninstall" >&2; exit 2;;
esac
