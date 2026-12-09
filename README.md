# chief-orchestrator (Phase 0: DEN spike, 9 Dec 2026)

Temporal (Docker) + native Python worker that drives a chief's Kaneo card through spec -> dispatch ->
PR/CI/architect watch -> TDD gate + Security + Policy child workflows -> merge decision -> Kaneo Done.
Phase 0 is DRY RUN ONLY: no merges, no GUI sends, no Kaneo writes, no pushes.

- `bin/up.sh [--setup]`  start Temporal (`chief-orch-temporal` 127.0.0.1:7233) + UI (http://127.0.0.1:8233, namespace `agentops`)
- `bin/worker.sh start|stop|kill|status`  native worker on task queue `chief-den` (nohup, not launchd, logs masked)
- `bin/canary.sh up|down`  Worker Versioning canary probes (v1/v2) for A6
- `PYTHONPATH=src .venv/bin/python -m orchestrator.cli list 'Chief="DEN"'`
- Tests: `PYTHONPATH=src .venv/bin/python -m pytest tests/unit tests/acceptance` (acceptance files are locked: chmod 444 + acceptance.sha256)

Secrets: Temporal DB password in keychain `chief.orch.temporal-db`; DEN PAT in keychain `chief.den.github-pat`. Never in git.

## Known issue: locked acceptance test A2 hijacks the shared `chief-den` queue (documented 9 Dec 2026, 09:55 Dubai)

- `tests/acceptance/test_phase0.py::test_a2_resume_after_worker_kill_and_temporal_restart` (locked by `acceptance.sha256`, not edited) uses the
  session fixture `worker` in `tests/acceptance/conftest.py`, which runs `bin/worker.sh start`, then `bin/worker.sh kill` and
  `docker restart chief-orch-temporal`.
- `orchestrator.worker` defaults to `CHIEF_QUEUE=chief-den`. So running the acceptance suite from ANY checkout (for example a worktree that has no
  `var/mirrors/den`) starts a worker that polls the shared `chief-den` queue and picks up DEN sweep tasks, which then fail.
- It also restarts the shared Temporal container, which interrupts every other worker connected to it.
- Until the locked test is changed by its owner: run the acceptance suite only from the main checkout, or export `CHIEF_QUEUE` to a private queue
  (for example `chief-den-shiftleft-test`) before running it. Other suites (unit, functional, integration) do not start workers.
- `bin/worker.sh` itself no longer uses `pgrep`: its pidfile holds the pid of the worker it started (`$!`), and stop/kill only act on a pid that is
  still `-m orchestrator.worker` (tests: `tests/functional/test_worker_pidfile.py`).
