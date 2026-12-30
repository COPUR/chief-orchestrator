# Independent VM health monitoring

- Temporal Schedule **vm-health-monitor** runs **VmHealthMonitorWorkflow** every two hours,
  around the clock, on the live platform worker.
- systemd **vm-health-watchdog.timer** runs every ten minutes from a standalone copy.
  It checks Temporal, PostgreSQL and orchestrator workers and also detects a stale full monitor.

Both send Turkish alerts and recovery notifications to the owner's existing Telegram chat.
Healthy runs and unchanged incidents send nothing. They share persistent state, so the two
monitors do not send duplicate alerts.

Install the watchdog from the repository root after merging:

    sudo bash deploy/vm/health-monitor/install.sh SERVICE_USER

The Temporal Schedule is created automatically when the live platform worker starts.
No additional runtime dependency is required.

Manual checks:

    python -m orchestrator.health_monitor --dry-run
    sudo systemctl start vm-health-watchdog.service

State is stored under the service account's local state directory, in
vm-health-monitor/state.json. Optional local settings, including additional words to redact,
can be placed in /opt/agent-host/vm-health-watchdog/config.json.
