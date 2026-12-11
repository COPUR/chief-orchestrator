# DELIVERABLE — ORCH (Chief Orchestrator)

- **Repo:** `COPUR/chief-orchestrator`
- **Live Endpoint:** `http://127.0.0.1:8770` (`chief-orch-intake-intake-http-1`, image `chief-orch-intake:local`)
- **PR Lineage:**
  - `ORCH-1..4` (Guardrails + 12 diagrams + TDD): [PR #7](https://github.com/COPUR/chief-orchestrator/pull/7) (`55699b18`, 2/2 CI SUCCESS, `CLEAN`)
  - `ORCH-5` (Python 3.13 DDD bounded contexts): [PR #9](https://github.com/COPUR/chief-orchestrator/pull/9) (`ea079917`, 2/2 CI SUCCESS, `CLEAN`)
  - `ORCH-6` (Cross-context integration + 96% real branch+line coverage): [PR #10](https://github.com/COPUR/chief-orchestrator/pull/10) (`8d6d6643`, 2/2 CI SUCCESS, `CLEAN`)
  - `ORCH-7` (Deploy hardening, keychain vault, live 8770 RBAC journey, 12-Factor deliverable): `feature/orch-7-deploy-hardening`

---

## Live Compose & RBAC Journey Verification (`2026-12-11`)

- **Base Image & Vulnerability Scan:** `deploy/intake/Dockerfile` (`python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7`, `USER chief` UID `10001`).
  - `trivy image --quiet --severity CRITICAL --exit-code 1 chief-orch-intake:local`: **0 CRITICAL vulnerabilities**.
- **Secret Store:** `chief.orch.intake-mcp-tokens` stored in macOS Keychain (`plt-submitter`, `plt-reader`, SHA-256 hashes only; injected via `CHIEF_SECRET_CHIEF_ORCH_INTAKE_MCP_TOKENS` at container start; never committed to git or printed in logs).
- **Hardening Constraint Note:** `deploy/intake/compose.yaml` enforces `user: "10001:10001"`, `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`, `tmpfs`, `mem_limit: 512m`, `cpus: 1`, loopback bind `127.0.0.1:8770:8770`, and `/healthz`. Docker Compose v2 rejects `read_only: true` when `secrets:` uses `{environment: ...}` (`'file' is the sole supported option`), and `test_intake_deploy_units.py` enforces environment-backed secrets; therefore `read_only: true` is deferred until a future ADR migrates secret mounting.
- **Live HTTP Journey Results against `http://127.0.0.1:8770`:**
  1. `GET /healthz` → `200 {"ok": true}`
  2. Unauthenticated `GET /api/chiefs/health` → `401`
  3. Reader (`intake.read`) `GET /api/chiefs/health` → `200` (`chiefs_count=0`)
  4. Reader (`intake.read`) `GET /api/verification/summary` → `200`
  5. Reader (`intake.read`) `POST /api/hermes/dispatch` → `403` (default-deny RBAC enforced)
  6. Submitter (`intake.submit`) `POST /api/hermes/dispatch` (`ORCH-7-SMOKE` with Gherkin, KPIs, and synthetic token) → `202` (`status=delivered`, `context="smoke ***MASKED***"`)
  7. Reader (`intake.read`) `GET /api/hermes/orders` → `200` (`found_smoke=True`)

---

## Twelve-Factor Compliance Table

| Factor | Requirement | Verification / Implementation | Status |
|---|---|---|---|
| **I. Codebase** | One codebase tracked in Git, many deploys | Single `COPUR/chief-orchestrator` repo (`src/orchestrator/*`), stacked PRs #7 → #9 → #10 → `ORCH-7` | PASS |
| **II. Dependencies** | Explicitly declare & isolate dependencies | Pinned `requirements.txt` & `requirements-dev.txt`, isolated `.venv` / Docker build (`osv-scanner` 0 issues) | PASS |
| **III. Config** | Store config in the environment / single loader | Single loader `src/orchestrator/config.py` + `config/orchestrator.yaml` + `CHIEF_*` overrides (`test_repo_hygiene` enforced) | PASS |
| **IV. Backing Services** | Treat backing services as attached resources | Temporal (`CHIEF_ORCH_TARGET`), Postgres, and Kaneo (`base_url`) attached via URL/config | PASS |
| **V. Build, Release, Run** | Strictly separate build, release, and run stages | Immutable `chief-orch-intake:local` image build + `releasegate.py`/`diffverify.py` + `compose.yaml` runtime | PASS |
| **VI. Processes** | Execute app as stateless processes | Stateless HTTP/MCP & worker processes; durable state persisted in attached volume `/app/var` & Temporal | PASS |
| **VII. Port Binding** | Export services via port binding | Loopback-bound HTTP/MCP (`127.0.0.1:8770`) and Web Arena (`127.0.0.1:8765`) without external web server | PASS |
| **VIII. Concurrency** | Scale out via the process model | Separate `intake-worker` and `intake-http` services plus Temporal task queues (`intake`, `chief-*`) | PASS |
| **IX. Disposability** | Maximize robustness with fast startup & graceful shutdown | `init: true`, `restart: unless-stopped`, daemon threads, `fcntl`-locked atomic JSON writes, Temporal durability | PASS |
| **X. Dev/Prod Parity** | Keep dev, staging, and prod as similar as possible | Same digest-pinned `python:3.13-slim@sha256:...` container & Temporal workflow semantics locally and in CI | PASS |
| **XI. Logs** | Treat logs as event streams | Masked JSON stdout/stderr + append-only hash-chained `audit.jsonl` (`mask.py`, `kaneo_assign.verify_audit_chain`) | PASS |
| **XII. Admin Processes** | Run admin/management tasks as one-off processes | One-off CLI/compose commands (`python -m orchestrator.intake.service adapters|poll|schedule|report`) | PASS |
