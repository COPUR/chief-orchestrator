# Agent identity & AAA (feature/agent-aaa)

Status: implemented on this branch; Keycloak-side decisions are in ELMS ADR-020 "Agent identity & AAA" (Proposed).
Code: `src/orchestrator/aaa/`. Settings: `config/aaa.yaml`, read ONLY by `aaa/settings.py` (single AAA loader).

## Identity model
- Separate Keycloak platform realm `agents` (machine identities only; customer/CBDC realms stay untouched).
- One confidential service-account client per agent: `agent-<chief>`, `agent-<chief>-<subagent>` (dev, reviewer),
  `agent-bdat-<architect>`, `worker-<chief>`, `ci-<chief>`, `release-dashboard-svc` (41 today, derived from
  `config/orchestrator.yaml` repos, so a new repo gets its identities automatically).
- Client auth `private_key_jwt` (PS256). Private keys only in the macOS keychain (`agent.<client_id>.private-key`);
  Keycloak fetches the public JWKS from `${CBDC_AGENTS_JWKS_BASE_URL}/<client_id>.jwks.json`. No client secrets exist.
- Access tokens <= 300 s (validated), no refresh tokens. Roles are realm roles `<kind>:<target>:<action>`;
  wildcard targets only for read/review (validated in code and tests).
- On-behalf-of Ali: RFC 8693 token exchange enabled only on `agent-<chief>`; accepted only if `sub`=ali,
  `azp`=the agent, `act.sub` (when present)=the agent, issuer matches and lifespan <= 300 s (`identity.verify_delegation`).
- Realm JSON is generated, never hand-edited: `python -m orchestrator.aaa realm`.

## RBAC (deny by default)
`authz.require(identity, action, resource)` writes allow/deny to the audit store and raises `Denied`; if the audit
cannot be written it fails closed. write => review => read.

## Audit store: Kaneo Postgres `agent-squads-postgres-1`, database `iam_audit`, schema `iam_audit`
Roles: `iam_audit_owner` (NOLOGIN, owns objects), `iam_audit_writer` (app path: INSERT+SELECT), `iam_audit_reader`
(SELECT). `kaneo` superuser is used only by `provision` and `purge`.

| column | type | notes |
|---|---|---|
| seq | bigint PK | assigned by the chain trigger under an advisory lock |
| event_id | uuid unique | |
| ts | timestamptz | UTC |
| actor_type | text | human / agent / worker / ci / service |
| actor_id, on_behalf_of | text | |
| credential_id | text | key id / keychain service name, never a secret |
| credential_fingerprint | text | `sha256:<64 hex>` of key id or token jti (CHECK constraint) |
| auth_method | text | private_key_jwt / token-exchange / keychain / oidc / keycloak-admin |
| action, resource | text | e.g. `authz.write`, `repo:daily-ev-news-agent` |
| decision | text | allow / deny (CHECK) |
| reason | text | redacted |
| source | text | keycloak / keychain / github / temporal / dashboard (CHECK) |
| trace_id, client_ip, host | text | |
| metadata | jsonb | redacted, capped (2 KiB) |
| prev_hash, row_hash | text | row_hash = sha256(prev_hash ‖ body) |
| body | text | canonical JSON of the event (what is hashed) |

Append-only: no UPDATE/DELETE grants + row triggers blocking UPDATE/DELETE and a statement trigger blocking TRUNCATE
(they also stop the superuser). Insert trigger rejects any row whose prev_hash/row_hash do not extend the head.
Retention: `audit.retention_days` (400) via `python -m orchestrator.aaa purge` (SECURITY DEFINER, deletes only the
oldest expired prefix and moves the chain anchor so verification still passes).
Verify: `python -m orchestrator.aaa verify` -> `{"ok": true, "count": N, "head": ..., "columns_consistent": true}`.

## Ingestion
| source | how | status |
|---|---|---|
| temporal | `AaaWorkerInterceptor` (worker.py) + client/workflow header propagation | working (audit mode) |
| keychain | `aaa.credentials.get_secret` / `python -m orchestrator.aaa secret --as <id> --service <svc>` | working; activities.py `_gh_env` still calls `security` directly (switch pending, other worker's file) |
| github | `aaa.ghaudit.audited(...)` logs authz + attempt + result | working; call sites in activities.py pending (other worker's file) |
| dashboard | `aaa.wiring.install_decisions()` registers on `orchestrator.decisions` seam | working; one-line call in web.py start-up pending |
| keycloak | `aaa.keycloak_ingest.poll` (user + admin events API) | mapping tested; live polling pending until realm `agents` runs |

## Enforcement switch
`temporal_enforce: false` = audit mode: missing/insufficient identities are recorded as `deny` with reason
`not enforced: ...` and the call proceeds. Today the Temporal header is self-asserted by the caller; flip to `true`
once callers present Keycloak-issued agent tokens that the interceptor verifies (ADR-020 step 3).

## Operations
- Provision (idempotent): `PYTHONPATH=src .venv/bin/python -m orchestrator.aaa provision`
- Tests never write to the production store (`tests/conftest.py` forces a temp file store; PG ITs use throwaway
  `iam_audit_t*` schemas and drop them).
- Regression manifest: `regression/agent-aaa.manifest`.

# Per-chief fine-grained PATs (create in GitHub > Settings > Developer settings > Fine-grained tokens)

Resource owner: COPUR. Expiration: 90 days. Repository access: Only select repositories (exactly one row below).
Store each token ONLY in the macOS keychain: `security add-generic-password -U -a COPUR -s <service> -w` (prompted, never on the command line).

| Chief | Keychain service | Repository | Permissions |
|---|---|---|---|
| DEN | chief.den.github-pat | COPUR/daily-ev-news-agent | Contents: Read and write; Pull requests: Read and write; Issues: Read and write; Actions: Read-only; Checks: Read-only; Commit statuses: Read-only; Metadata: Read-only (mandatory) |
| CON | chief.con.github-pat | COPUR/EV_PnC_Consent_decision | Contents: Read and write; Pull requests: Read and write; Issues: Read and write; Actions: Read-only; Checks: Read-only; Commit statuses: Read-only; Metadata: Read-only (mandatory) |
| OPF | chief.opf.github-pat | COPUR/OPF_Agentive_Platform_V4 | Contents: Read and write; Pull requests: Read and write; Issues: Read and write; Actions: Read-only; Checks: Read-only; Commit statuses: Read-only; Metadata: Read-only (mandatory) |
| MSF | chief.msf.github-pat | COPUR/MasruFi_Framework | Contents: Read and write; Pull requests: Read and write; Issues: Read and write; Actions: Read-only; Checks: Read-only; Commit statuses: Read-only; Metadata: Read-only (mandatory) |
| LEND | chief.lend.github-pat | COPUR/enhanced-loan-management | Contents: Read and write; Pull requests: Read and write; Issues: Read and write; Actions: Read-only; Checks: Read-only; Commit statuses: Read-only; Metadata: Read-only (mandatory) |
| CBDC | chief.cbdc.github-pat | COPUR/enterprise-loan-management-system | Contents: Read and write; Pull requests: Read and write; Issues: Read and write; Actions: Read-only; Checks: Read-only; Commit statuses: Read-only; Metadata: Read-only (mandatory) |
| PLT | chief.plt.github-pat | COPUR/n8n-mcp | Contents: Read and write; Pull requests: Read and write; Issues: Read and write; Actions: Read-only; Checks: Read-only; Commit statuses: Read-only; Metadata: Read-only (mandatory) |

Not granted: Administration, Secrets, Variables, Environments, Webhooks, Workflows (no CI file edits), Members.
BDAT architects, sub-agents, workers and CI do NOT get their own PAT: they act through the chief's token only after the AAA RBAC check, and every use is audited (keychain + github sources).
Target state: one GitHub App per chief (same permissions, installation limited to that repo, 1-hour tokens).

