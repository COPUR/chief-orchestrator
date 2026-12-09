# Architecture decision index

This repo has no separate ADR files yet. The decisions below are the ones recorded in code, config, commit messages and design
docs; each row names its source so it can be checked. Dates are Dubai time, 9 Dec 2026. "Branch" means the decision is
implemented only on that branch and is not on `main`.

| # | Decision | Status | Source |
|---|---|---|---|
| 1 | All configuration is loaded, defaulted and validated by one loader (`config.py`); no secrets in config | Accepted, `main` | `src/orchestrator/config.py` header; `tests/unit/test_repo_hygiene.py` |
| 2 | Phase 0 is dry run only: no merge, no GUI send, no Kaneo write, no push | Accepted, `main` | `src/orchestrator/activities.py` header; `workflows.py` |
| 3 | Temporal choreography: workflows hold decisions, activities hold side effects; one queue per repo lane (`chief-<slug>`) | Accepted, `main` | `workflows.py`, `release_wf.py` |
| 4 | Release events are append-only and hash-chained (Postgres, trigger-enforced) with a deterministic export committed in each chief PR | Accepted, `main` | `events.py`, `export.py`, `docs/release-management.md` |
| 5 | Every iterative MVP must keep all earlier tests green; no test is deleted, skipped or weakened; the manifest lists every test id | Accepted, `main` | `regression/chief-orch.manifest`, `kpi.py` |
| 6 | Measured KPIs: real branch coverage with no exclusions (at least 85 %), 0 failed, 0 skipped, locked acceptance files verified | Accepted, `main` | `bin/measure.sh`, `kpi.py`, `acceptance.sha256` |
| 7 | Web GUI authN (local PBKDF2 in the keychain, later OIDC PKCE) and RBAC (`viewer`, `release-manager`) with CSRF | Accepted, `main` | `auth.py`, `web.py` |
| 8 | Only CRITICAL findings block a merge; HIGH is recorded and shown | Accepted (Ali, 9 Dec), `main` | `policy/den.yaml` |
| 9 | The acceptance tests get their own Temporal on a separate port; A2 restarts only that one | Accepted (Ali, 11:16), `main` | commits `dc15c38`, `1d038a9`; `compose.acceptance.yml`, `acctemporal.py` |
| 10 | The orchestrator's Kaneo access is assign-only, enforced by an operation allowlist, an expected-owner check and a hash-chained audit | Accepted (Ali, 10:31), branch `feature/kaneo-assign-only` | commit `54137cb` |
| 11 | Orchestration is platform-independent: container services, Temporal choreography only, OS code behind adapters (darwin, linux, container) | Accepted (Ali, 10:23), branch `feature/platform-services` | commit `3b83baa`; `docs/platform-independence.md` on that branch |
| 12 | launchd is an optional legacy adapter on darwin; only the approved `com.copur.chief-orch.*` jobs exist; no new launchd job | Accepted, branch `feature/launchd-workers` | commit `ae6754d` |
| 13 | Artifact cleanup is event-driven, always-on and modular; the nightly sweep is a safety net; unknown artifact types are flagged, not deleted; own queue `janitor` | Accepted (Ali, 10:16 to 10:30), branch `feature/disk-janitor` | commits `3245014`, `45effa9` |
| 14 | New HIGH or CRITICAL CVEs are found by a nightly rescan and routed to the owning chief as a fix order | Accepted (Ali, 08:08), branch `feature/shift-left-cve` | `policy/cve-rescan.yaml` on that branch |
| 15 | Agent identity and AAA: one Keycloak client per agent, short-lived tokens, deny-by-default RBAC, hash-chained IAM audit | Proposed (ELMS ADR-020), branch `feature/agent-aaa` | `docs/agent-aaa.md` on that branch |
| 16 | CI is free-only and local-first: self-hosted runners, no hosted-runner workflow | Accepted | `.github/workflows/ci.yml`; `tests/unit/test_repo_hygiene.py` |
| 17 | Architecture documentation may only name things that exist: a docs check ties every diagram to `inventory.yaml` and to code | Accepted | `tests/unit/test_docs_architecture.py` |
