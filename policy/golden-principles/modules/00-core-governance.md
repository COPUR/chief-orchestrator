---
id: golden-core
description: "Golden principles core (always loaded): severity policy, finding format, governance, secret/PII red lines, merge-gate blockers, ADR exception policy."
paths: []
always_apply: true
roles: [chief, business-architect, drafter, gate_a_checker, gate_b_reviewer, subagent_worker]
severity:
  RULE-META-01: STANDARD
  RULE-GOV-01: BLOCKER
  RULE-GOV-02: STANDARD
  RULE-GOV-03: BLOCKER
  RULE-GOV-04: BLOCKER
  RULE-SEC-01: BLOCKER
  RULE-GATE-01: BLOCKER
  RULE-GATE-02: BLOCKER
  RULE-GATE-03: BLOCKER
  RULE-GATE-04: BLOCKER
  RULE-IDEM-01: BLOCKER
  RULE-AUTHZ-RES-01: BLOCKER
  RULE-EPOCH-01: BLOCKER
  RULE-OPEN-01: BLOCKER
---
# Golden principles: core (Production Backend & Platform Ruleset v4.0, corrected)

## Severity and finding format (RULE-META-01)
- Report every finding as `[SEVERITY][RULE-ID] file:line message`.
- `[BLOCKER]`: security flaw, data/financial loss, race, leak, crash, or a gate rule below. Any open BLOCKER keeps the gate red.
- `[CRITICAL]`: scaling, latency, consistency risk. Needs a fix or an approved ADR (RULE-GOV-04).
- `[STANDARD]`: ergonomics and maintainability. Advisory.

## Governance
- `[BLOCKER][RULE-GOV-01]` Do not bypass framework security (Spring Security filter chain, ORM parameterization, CSRF/session). Run autonomous agent workloads sandboxed (gVisor/microVM), mTLS, short-lived setup tokens.
- `[STANDARD][RULE-GOV-02]` Spec-driven work: Spec -> Plan -> Build -> PR. Leave structural style checks to linters.
- `[BLOCKER][RULE-GOV-03]` (DEC-01) Spec -> Plan -> PR. Every change goes through a PR on an isolated branch; all automated gates must be green; approval is given by the orchestrator's Gate A and Gate B tasks (the owner delegated both on 25 Dec 2026 and receives reports only). Never commit directly to protected main or deploy directly to production.
- `[BLOCKER][RULE-GOV-04]` Exceptions only through the ADR template (Ek A). No exception for BLOCKER rules or for RULE-GATE-01..03.
- `[BLOCKER][RULE-SEC-01]` No hardcoded secrets in code, config or images. Never log PAN/CVV, passwords, reset URLs/tokens, Authorization headers or raw request bodies.

## Merge-gate blockers (DEC-08)
- `[BLOCKER][RULE-GATE-01]` Line coverage >= 85% bundle-wide AND per module.
- `[BLOCKER][RULE-GATE-02]` No test deleted, skipped, xfailed or weakened.
- `[BLOCKER][RULE-GATE-03]` Cumulative regression suite green: every MVP keeps all earlier journeys, unit, contract, smoke and P0 tests green.
- `[BLOCKER][RULE-GATE-04]` Every dependency version change carries a release-notes diff report (breaking defaults, deprecations, new features) plus adoption cards or a justified no-adoption record.

## Platform scope (DEC-02)
- Java 25 LTS only (never 26 or 27). Spring Boot version as pinned by each repo.

Domain modules load only when paths or role match: 10-db-jpa, 20-go-rust-async, 30-kafka-rabbitmq-redis, 40-security-oidc-k8s.

- **[BLOCKER][RULE-GOV-05] Autonomous Fail-Closed Model & Effort Routing (DEC-16):** Every agent dispatch MUST be preceded by a logged, justified routing decision computed autonomously inside the orchestrator (no external bot in the loop) evaluating the full model-attribute set, persisted in Temporal workflow state, memo, and visibility search attributes (`RoutingTier`, `RoutingModel`, `RoutingBand`, `RoutingEffort`, `RoutingThinking`), recorded in append-only `agent_economics` (`prompt_sha256`, zero PII/prompt body), reconciled via Temporal Schedule `routing-reconcile` (15m, `SKIP`), and failing closed on missing/invalid attributes or Temporal visibility outage (no silent fallback to `low`). Cross-ref: `policies/modules/model-effort-routing.md`, `policies/modules/rework-escalation.md` (`EL-170`).

## Distributed correctness and authorization (DEC-17, DEC-18, DEC-19)
- `[BLOCKER][RULE-IDEM-01]` (DEC-17) Universal Idempotency: Every command, job, workflow start, agent turn and external side effect carries a caller-supplied idempotency key, stored atomically with the state change under a unique constraint; a replay returns the original result, and a conflicting payload under the same key is rejected. External side effects use the Transactional Outbox (RULE-BIAN-03) and pass the same key to the receiver. Handlers must be safe under at-least-once delivery. This generalizes RULE-BIAN-04 and RULE-DIST-04 beyond banking to orchestration, agents and infrastructure. Verification: a replay test is required for every new handler, verifying that a repeated request with the same key returns the original result without repeating the side effect, and that the same key with a conflicting payload is rejected.
- `[BLOCKER][RULE-AUTHZ-RES-01]` (DEC-18) Resource-Based Access Control: Every protected thing is a named resource with a stable identifier and type (family/namespace, repo, flow, job, tool, approval, secret reference). Permissions are policy-as-data tuples (principal or role, action, resource or resource pattern), versioned in the repo. Access is denied by default. Agents and services are principals with least privilege; read-only is the default for diagnostics. Every allow or deny decision is audited (RULE-SEC-10). Method-level checks (RULE-SEC-06) must resolve through this policy, never through ad hoc role strings. Verification: a policy test matrix in CI covering allowed access for each granted role, denied access for missing or insufficient permissions, and rejection of write actions by read-only diagnostic principals.
- `[BLOCKER][RULE-EPOCH-01]` (DEC-19) Epochs and Fencing Tokens: Every lease, ownership or leadership claim (card-to-feed ownership, worker leases, job leases, leader election, deploy locks) and every config or policy generation carries a monotonically increasing epoch. Every write or side effect guarded by that claim presents the epoch, and storage rejects stale epochs (a conditional update on epoch, or a fencing token check at the resource). Events carry the epoch of their producer. Restarts and deploys bump the epoch; wall-clock time is never used for ordering or ownership decisions. Rationale: the incidents on 30 Dec 2026 in which two feeds launched the same card, a stale T2 run overtook the correct T3 run, and a stale deploy watcher targeted an old revision. Verification: a stale-epoch write test verifying that a write carrying the current epoch succeeds and a write carrying a stale epoch is rejected without changing state.

## Engine portability and open system (DEC-20)
- `[BLOCKER][RULE-OPEN-01]` (DEC-20) Engine Portability and Open System: Orchestration, workflow and AI-agent code must stay Temporal-compatible but never Temporal-dependent. Domain code talks only to engine-neutral ports: flow runtime, job and task queue, timers and schedules, execution history, visibility, event bus, lease with epoch, cache and rate limit, agent session, and LLM/tool calls. Each infrastructure product (Temporal, PostgreSQL, MongoDB, Kafka, Redis) sits behind an adapter module. The source of truth is our own execution history and event log in durable stores (PostgreSQL or MongoDB); Redis is never the source of truth for state, leases or ownership (RULE-EPOCH-01). Every runtime enforces RULE-IDEM-01, RULE-AUTHZ-RES-01 and RULE-EPOCH-01. Verification: import or ArchUnit checks forbid vendor SDK imports outside adapters, and a shared conformance test suite runs green against at least two runtimes in CI.
