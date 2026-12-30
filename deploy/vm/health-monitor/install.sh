#!/usr/bin/env bash
# Install the independent watchdog. Run as root with the service account name.
set -euo pipefail
if [[ $(id -u) -ne 0 || $# -ne 1 ]]; then
  echo "usage: sudo install.sh SERVICE_USER" >&2
  exit 2
fi
SERVICE_USER=$1
SERVICE_HOME=$(getent passwd "$SERVICE_USER" | cut -d: -f6)
if [[ -z "$SERVICE_HOME" ]]; then echo "unknown service user" >&2; exit 2; fi
SERVICE_GROUP=$(id -gn "$SERVICE_USER")
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../.." && pwd)
DEST=/opt/agent-host/vm-health-watchdog
install -d -m 755 "$DEST"
install -m 755 "$ROOT/src/orchestrator/health_monitor.py" "$DEST/health_monitor.py"
install -m 644 "$ROOT/src/orchestrator/telegram_send.py" "$DEST/telegram_send.py"
sed -e "s|SERVICE_USER|$SERVICE_USER|g" -e "s|SERVICE_HOME|$SERVICE_HOME|g" \
  "$HERE/vm-health-watchdog.service" > /etc/systemd/system/vm-health-watchdog.service
chmod 644 /etc/systemd/system/vm-health-watchdog.service
install -m 644 "$HERE/vm-health-watchdog.timer" /etc/systemd/system/vm-health-watchdog.timer

sed -e "s|SERVICE_USER|$SERVICE_USER|g" -e "s|SERVICE_HOME|$SERVICE_HOME|g" \
  "$HERE/vm-den-cache.service" > /etc/systemd/system/vm-den-cache.service
chmod 644 /etc/systemd/system/vm-den-cache.service
install -m 644 "$HERE/vm-den-cache.timer" /etc/systemd/system/vm-den-cache.timer
install -m 755 "$HERE/restart-orchestrator.sh" "$DEST/restart-orchestrator.sh"

SERVICE_STATE="$SERVICE_HOME/.local/state/vm-health-monitor"
install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$SERVICE_STATE"
runuser -u "$SERVICE_USER" -- env HOME="$SERVICE_HOME" PYTHONDONTWRITEBYTECODE=1 \
  python3 - "$DEST/health_monitor.py" <<'PY'
import importlib.util, sys, time, pathlib
spec = importlib.util.spec_from_file_location("vm_health_watchdog", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
d = pathlib.Path(m.defaults()["state_dir"])
with m.locked(d / "state.lock"):
    p = d / "state.json"
    s = m.load_state(p)
    if "installed_at" not in s:
        s["installed_at"] = time.time()
        m.save_state(p, s)
PY
HOOK=/opt/agent-host/ci-runners/job-completed-cleanup.sh
if [[ -f "$HOOK" ]]; then
  # Rewrite in place so existing single-file container bind mounts see the update.
  python3 - "$HOOK" "$HERE/den-cache-hook.sh" <<'HOOKPY'
import pathlib, subprocess, sys
path, fragment = map(pathlib.Path, sys.argv[1:])
text = path.read_text()
begin = "# BEGIN vm-health-monitor DEN cache limit"
end = "# END vm-health-monitor DEN cache limit"
new = fragment.read_text().strip() + "\n"
if begin in text or end in text:
    if text.count(begin) != 1 or text.count(end) != 1:
        raise SystemExit("unexpected DEN cache hook markers")
    left, rest = text.split(begin, 1)
    _, right = rest.split(end, 1)
    updated = left + new.rstrip("\n") + right
else:
    lines = text.splitlines(keepends=True)
    index = len(lines) - 1 if lines and lines[-1].strip() == "exit 0" else len(lines)
    updated = "".join(lines[:index]) + "\n" + new + "".join(lines[index:])
subprocess.run(["bash", "-n"], input=updated, text=True, check=True)
with path.open("w") as f:
    f.write(updated)
HOOKPY
fi
systemctl daemon-reload
systemctl enable --now vm-health-watchdog.timer vm-den-cache.timer
