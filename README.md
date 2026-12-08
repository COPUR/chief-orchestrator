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
