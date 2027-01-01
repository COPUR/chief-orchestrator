# Architecture decision index

The index below tracks architectural decisions recorded in standalone ADR files and in code, config, commit messages, and design
docs; each row names its source so it can be checked. "Branch" means the decision is implemented only on that branch and is not
on `main`.

| # | Decision | Status | Source |
|---|---|---|---|
| 1 | All configuration is loaded, defaulted and validated by one loader (`config.py`); no secrets in config | Accepted, `main` | `src/orchestrator/config.py` header; `tests/unit/test_repo_hygiene.py` |
| 2 | Phase 0 is dry run only: no merge, no GUI send, no Kaneo write, no push | Accepted, `main` | `src/orchestrator/activities.py` header; `workflows.py` |
| 3 | Temporal choreography: workflows hold decisions, activities hold side effects; one queue per repo lane (`chief-<slug>`) | Accepted, `main` | `workflows.py`, `release_wf.py` |
| 4 | Release events are append-only and hash-chained (Postgres, trigger-enforced) with a deterministic export committed in each chief PR | Accepted, `main` | `events.py`, `export.py`, `docs/release-management.md` |
| 5 | Every iterative MVP must keep all earlier tests green; no test is deleted, skipped or weakened; the manifest lists every test id | Accepted, `main` | `regression/chief-orch.manifest`, `kpi.py` |
| 6 | Measured KPIs: real branch coverage with no exclusions (at least 85 %), 0 failed, 0 skipped, locked acceptance files verified | Accepted, `main` | `bin/measure.sh`, `kpi.py`, `acceptance.sha256` |
| 7 | Web GUI authN (local PBKDF2 in the keychain, later OIDC PKCE) and RBAC (`viewer`, `release-manager`) with CSRF | Accepted, `main` | `auth.py`, `web.py` |
| 8 | Only CRITICAL findings block a merge; HIGH is recorded and shown | Accepted (the owner, 9 Dec), `main` | `policy/den.yaml` |
| 9 | The acceptance tests get their own Temporal on a separate port; A2 restarts only that one | Accepted (the owner, 11:16), `main` | commits `dc15c38`, `1d038a9`; `compose.acceptance.yml`, `acctemporal.py` |
| 10 | The orchestrator's Kaneo access is assign-only, enforced by an operation allowlist, an expected-owner check and a hash-chained audit | Accepted (the owner, 10:31), branch `feature/kaneo-assign-only` | commit `54137cb` |
| 11 | Orchestration is platform-independent: container services, Temporal choreography only, OS code behind adapters (darwin, linux, container) | Accepted (the owner, 10:23), branch `feature/platform-services` | commit `3b83baa`; `docs/platform-independence.md` on that branch |
| 12 | launchd is an optional legacy adapter on darwin; only the approved `com.copur.chief-orch.*` jobs exist; no new launchd job | Accepted, branch `feature/launchd-workers` | commit `ae6754d` |
| 13 | Artifact cleanup is event-driven, always-on and modular; the nightly sweep is a safety net; unknown artifact types are flagged, not deleted; own queue `janitor` | Accepted (the owner, 10:16 to 10:30), branch `feature/disk-janitor` | commits `3245014`, `45effa9` |
| 14 | New HIGH or CRITICAL CVEs are found by a nightly rescan and routed to the owning chief as a fix order | Accepted (the owner, 08:08), branch `feature/shift-left-cve` | `policy/cve-rescan.yaml` on that branch |
| 15 | Agent identity and AAA: one Keycloak client per agent, short-lived tokens, deny-by-default RBAC, hash-chained IAM audit | Proposed (ELMS ADR-020), branch `feature/agent-aaa` | `docs/agent-aaa.md` on that branch |
| 16 | CI is free-only and local-first: free GitHub-hosted Linux when public, self-hosted runners when private | Accepted | `.github/workflows/ci.yml`; `tests/unit/test_repo_hygiene.py` |
| 17 | Architecture documentation may only name things that exist: a docs check ties every diagram to `inventory.yaml` and to code | Accepted | `tests/unit/test_docs_architecture.py` |
| 18 | Work enters through versioned ports: every input is a `SourcePort` adapter and every output (status write-back, reports) a `SinkPort` adapter, found through a plugin registry; adding one needs no core change and must pass the contract kit | Accepted (the owner, 13:45), branch `feature/multi-source-intake` | `intake/ports.py`, `intake/contract_kit.py`, `docs/architecture/adapters.md` |
| 19 | One canonical `WorkItem`; an item without Gherkin acceptance (parsed by the official parser) or without KPIs is `needs_refinement` and is never dispatched | Accepted (the owner, 13:38), branch `feature/multi-source-intake` | `intake/model.py`, `intake/gherkin_lint.py` |
| 20 | Intake runs on its own Temporal queue `intake`; it refuses chief, CVE, release and janitor queues and only records the chief hand-off in Phase 0 | Accepted, branch `feature/multi-source-intake` | `config.check_intake_queue`, `tests/unit/test_intake_queue_guard.py` |
| 21 | Chat and MCP intake: authenticated, RBAC per action (`intake.submit`, `intake.read`, `intake.admin`), hashed per-agent MCP tokens, explicit confirm before submit; stdlib MCP (JSON-RPC 2.0, stdio and streamable HTTP on loopback); deterministic template refiner, optional local Ollama, no paid API | Accepted, branch `feature/multi-source-intake` | `intake/chat.py`, `intake/mcp.py`, `intake/server.py` |
| 22 | Reports are built only from records (no estimates: a missing source is null with a reason), per audience with RBAC; email is a local draft only and never sent | Accepted (the owner, 13:45), branch `feature/multi-source-intake` | `reports/model.py`, `intake/adapters/local.py` |
| 23 | Scale and volume testing as a mandatory quality gate (four layers: PR static I/O & budgets, nightly/pre-release synthetic volume & fault injection, flag-gated 1%->10%->100% rollout with auto-rollback, read-only agent production access) | Accepted (2026-12-13), `main` | `docs/architecture/adr/ADR-0023-scale-and-volume-testing.md` (`ORCH-9`) |
