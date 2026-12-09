# Runner post-job hook (prepared, NOT installed)

`bin/runner-post-job.sh` is the CI-job-done lifecycle event for the Artifact Steward. It was written and tested
(`tests/functional/test_steward_runner_hook_functional.py`) but the runner configuration was **not changed**. Installing it is
a runner-config change for whoever owns `ci-runners` (needs Ali's OK per the runner rules).

What it does after every job, and nothing else:
1. Empties `$RUNNER_WORKDIR/_temp` and the job workspace, only under `RUNNER_WORKDIR`; refuses `/`, `$HOME`, missing or
   symlinked paths.
2. If `STEWARD_DIND=1`: prunes **inside the runner's own DinD daemon** (`docker system prune -af --filter until=24h` and
   dangling build cache). This is the going-forward DinD rule (Ali 9 Dec 2026 10:26): the one-time big prune was the
   Docker-restart run's job.
3. Deletes kind clusters named `*-<GITHUB_RUN_ID>` created by that job.
4. Writes a `ci_job_done` JSON event into `STEWARD_SPOOL_DIR`; the always-on StewardWatch picks it up (SpoolSource) and runs
   the CI-job rules (runner_work, dind_volumes, buildx_cache, kind).

## Install (for the runner owner)
For each runner container in `ci-runners` (actions/runner >= 2.300 supports job hooks):

```yaml
# ci-runners compose, per runner service
environment:
  ACTIONS_RUNNER_HOOK_JOB_COMPLETED: /hooks/runner-post-job.sh
  STEWARD_SPOOL_DIR: /steward-spool          # the same dir the steward reads: lifecycle events.ci_job_done.spool
  STEWARD_DIND: "1"                          # only on runners with a DinD sidecar (copur-runner-den)
  STEWARD_RUNNER_CONTAINER: copur-runner-den # name recorded in the event
volumes:
  - ${CHIEF_ORCH}/bin/runner-post-job.sh:/hooks/runner-post-job.sh:ro
  - ${CHIEF_ORCH}/var/steward/spool:/steward-spool
```
Then restart the runners one at a time while idle (drain first, per the restart runbook). Verify with one job: the spool gets a
`ci_job_done-*.json` file and the Disk tab shows a `ci_job_done` run.
