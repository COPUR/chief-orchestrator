# ADR-0001: Single-Operator Scope for RULE-DB-14 and RULE-SEC-11

## Status
Accepted (27 Dec 2026)

## Context
`chief-orchestrator` is a single-operator control plane operated by the owner. It currently stores release and intake control records in the `chief_release` PostgreSQL schema without multi-tenant customer rows.

## Decision
1. **RULE-DB-14 (Row-Level Security & Role Separation):**
   - Current scope is single-operator (`chief_release`).
   - If any tenant-owned table is added in the future, it MUST enable `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY` with a fail-closed tenant policy before merge.
   - Database roles are separated immediately: a DDL owner role performs schema migrations, while the runtime application connects exclusively as a `NOSUPERUSER` `NOBYPASSRLS` DML role (see `deploy/db/chief_release_roles.sql`).
2. **RULE-SEC-11 (Tenant Header Isolation):**
   - Because `chief-orchestrator` is single-operator, any unsolicited or malformed `X-Tenant-Id` HTTP header is rejected fail-closed with HTTP `403` in `src/orchestrator/web.py` with `try ... finally` request-context cleanup.
