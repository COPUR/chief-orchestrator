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

## Planned deployments

Restart the orchestrator only through the recorded deployment command, after merging and
updating the runtime:

    /opt/agent-host/vm-health-watchdog/restart-orchestrator.sh

Pass --lock-held if the caller already holds /run/chief-orch-deploy.lock.
The command refuses to restart while an agent session is running, restarts only running
chief-orch services, and records the start and end of the deployment in deploy-windows.json
beside the monitoring state. Normal starts inside that window do not count as repeated
restarts. Crashes and restarts outside the window still do.
Unregistered-activity errors recorded before the latest successful deployment are ignored.

## Disk maintenance

vm-den-cache.timer checks the isolated DEN CI Docker daemon every two minutes.
When its images and build cache exceed 3 GiB and the runner is idle, unused build cache
and unused images inside that daemon are removed. Busy runners are left alone and checked
again later. Containers and volumes are never removed. A running job can temporarily exceed
the limit; cleanup happens after the job finishes.

Before reporting less than 10 GiB free, the monitor attempts to free space from regenerable
caches: the idle DEN CI cache, host Docker build cache and dangling images, package download
caches, and temporary test files older than six hours. It does not delete source checkouts,
backups, exports, databases or Docker volumes. It alerts only if free space remains low.
Dry runs do not delete anything.

The installer also adds the same 3 GiB check to the DEN runner's job-completed hook.
This handles back-to-back jobs that leave almost no idle time between them.
