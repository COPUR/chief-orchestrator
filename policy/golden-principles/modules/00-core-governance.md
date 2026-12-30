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
