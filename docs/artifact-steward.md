# Artifact Steward 0.1.0 (service `artifact-steward`, code `src/orchestrator/steward/`)

Always-on, event-driven artifact lifecycle management (Ali, 9 Dec 2026 10:16-10:30 Dubai). Every artifact is deleted by the
lifecycle event that makes it obsolete; a nightly run (03:30 Asia/Dubai) and the free-space threshold (30 GiB, 30 min cooldown)
are only safety nets. Unknown artifacts are flagged, never deleted. Rules: `config/artifact-lifecycle.yaml` (loaded and
validated by `config.py`), inventory and design: `docs/artifact-lifecycle.md`.

## Shape
* **Temporal choreography only.** `StewardWatch` (fixed id `artifact-steward-watch`, `continue_as_new` every 48 loops of 300 s):
  poll event sources -> handle -> threshold check -> periodic inventory (6 h). `StewardRun`: one-shot (nightly Schedule
  `artifact-steward-nightly`, GUI buttons, approvals). Started by `ensure_watch` when a worker starts on the steward queue.
* **Own task queue `janitor`** (`steward.queue`, env `CHIEF_STEWARD_QUEUE`, single loader). The loader, `ensure_watch`,
  `ensure_schedule`, the GUI starter and both workers refuse any live `chief-*`, `security-cve` or `release` queue
  (`tests/unit/test_steward_queue_isolation_units.py`). The chief worker no longer registers steward workflows on its queue.
  Unit tests cannot connect to the real Temporal at all (`tests/unit/conftest.py`); integration tests use `steward-it-*`.
* **Event sources** (`sources.py`): GitHub PR closed/merged and new heads (`gh` poll), release `PackageVerified`/`RolledBack`
  (event store), `ci_job_done` (spool written by the runner post-job hook), scanner DB updated (mtime watch), lockfile changed.
* **Modules** (`steward/modules/`, one per stack, registry from the YAML): git_worktree, gradle, node, python, docker_images,
  docker_containers, buildx_cache, dind_volumes, runner_work, codeql_db, scanner_db, kind, release_package, logs. Report-only:
  local_models, vm_disks, backups. A new stack = one module file + one YAML entry (dummy-module test proves zero core changes).
* **Safety wrapper** (`core.Guard` + `core.Ops`, the only deletion path): denylist (lexical + realpath, parents and children),
  symlink refusal, configured roots never deleted, deny globs (pgdata, .git, ...), protect_paths, Docker volumes always refused,
  rollback pins (pinned / rolled-back / baseline / last 3 verified packages), worktrees only when clean and pushed, host guard
  (`mac_guard` on darwin) once per run. Every plan, delete, refusal and failure goes to the audit store.
* **Platform**: logical `${vars}` per platform table (darwin / linux / container) chosen in `config.py`; Docker via the Engine API
  socket (stdlib http). No `/Users`, `~/Library` or `diskutil` in core or modules (static test). On the platform-services branch
  the `janitor` service slot (`orchestrator.janitor_worker`) now runs this worker; its `platforms` adapter is the base for
  `disk()`/`guard()` once merged (`steward/platform.py:from_config` is the single swap point; no second adapter framework).
* **Audit**: `artifact_steward.audit` in the orchestrator Postgres, hash-chained (`row_hash = sha256(prev_hash || body)`), trigger
  `no_mutation` blocks UPDATE/DELETE (same pattern as iam_audit). File backend (`var/steward/audit.jsonl`) for tests/offline.
* **GUI**: Chief Arena "Disk" card (`GET /api/disk`, viewer): host free vs threshold, Docker-VM usage, per-stack, recent deletes,
  weekly reclaimed (from the audit), unknowns, report-only areas, items waiting for approval. Release-manager (Ali) only, with CSRF
  + confirmation: `POST /api/steward/run` (dry-run or within policy), `POST /api/steward/approve`. Both start a `StewardRun`.
* **Metrics**: `GET /metrics` (Prometheus text) for a logged-in session or `Authorization: Bearer $CHIEF_METRICS_TOKEN` (token from
  the vault into the env; never anonymous).
* **Alerts** (needs Ali) only for: a new unknown artifact type, still below the threshold after a sweep, a failed delete.
* **mac_guard**: heavy jobs are refused below 20 GiB free (`safety.mac_guard.refuse_heavy_below_free_gib`, `limiter.disk_floor`).

## Operate
```
python -m orchestrator.steward.cli dryrun [--event pr_closed --repo O/R --branch B --pr N --sha S]
python -m orchestrator.steward.cli run --yes          # one real pass, auto rules only, after the host guard
python -m orchestrator.steward.cli inventory | status | verify-audit | init-audit | schedule
```

## Release
SemVer, starting 0.1.0 (`steward.version` in config.py); `.release/feature.yaml` declares STEWARD-1. Image: the one OCI image of
the platform-services branch, tags `artifact-steward-<version>` and `artifact-steward-<git-sha>`; record the image digest, an SBOM
(`syft <image> -o spdx-json`, free) and the feature manifest in the release event when built. `config/artifact-lifecycle.yaml`
has its own `schema_version` (major = breaking rule change, minor = new module).

## Runtime rollout (NOT done by the build run; needs the runtime owner)
The persistent workers run from `~/grok-handover/worktrees/chief-orch-runtime` (detached HEAD). After review/merge of
`feature/disk-janitor`:
1. `git -C ~/grok-handover/worktrees/chief-orch-runtime checkout --detach <merged-commit>` (fast-forward, never reset a dirty tree).
2. `python -m orchestrator.steward.cli init-audit` (creates schema `artifact_steward`, idempotent).
3. Pick ONE host for the steward worker on queue `janitor` (never both):
   a. Host process (today): set `CHIEF_STEWARD_HOST=1` in the environment of the approved `com.copur.chief-orch.den` LaunchAgent
      (an env change to an existing job, needs Ali's yes; no new launchd job), then `bin/launchd.sh restart --only den` (drain
      first). The den process then runs a second Temporal worker on `janitor` and keeps `artifact-steward-watch` alive.
   b. Container (platform-services): `bin/services.sh up --profile janitor`, with the janitor service queue set to `janitor`
      (or `CHIEF_STEWARD_QUEUE=ops-janitor` everywhere if that branch keeps `ops-janitor`).
4. `python -m orchestrator.steward.cli schedule` unpauses `artifact-steward-nightly` (registered PAUSED on queue `janitor` by the
   build run, so it cannot fire before a worker polls `janitor`).

## Open decisions for Ali
1. Docker socket in container mode: the steward must delete images/containers, which needs the Engine API. Mounting
   `/var/run/docker.sock` is root-equivalent (platform-services gap 1). Proposal: a socket proxy limited to images, containers,
   build and exec endpoints. Until decided, run the steward in the host worker (launchd den) where it already has the socket.
2. Runner post-job hook install (docs/runner-post-job-hook.md).
3. Approval-gated modules: none are approval-gated in 0.1.0 except items a module marks as needing approval; DinD volumes stay
   `auto` inside the runner daemon only (Ali's 10:26 decision), host Docker volumes are always refused.
