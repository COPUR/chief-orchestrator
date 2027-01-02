# ADR-0023: Scale and volume testing as a mandatory quality gate

- **Status:** Accepted
- **Date:** 2026-12-13
- **Card:** `ORCH-9` (Order 1 of 8)
- **Owner:** PLT orchestrator chief
- **Traceability:** `UC-ORCH-BACKLOG` / `ORCH-FS-BACKLOG` / `ORCH-F-9` · `features/backlog/orch_9.feature`

## Context

Functional correctness gates—Gherkin-first red-first TDD, >= 85% real branch/line coverage, contract verification, and security/anonymity scanning—answer *"is the code correct on a small test fixture?"*, but they do **not** answer *"does the code hold up under production data volume, cardinality skew, and live traffic?"*.

A past production incident demonstrated this gap at severe cost: a cache-management flaw inside a banking system feature passed every unit, integration, and acceptance test on small datasets, yet failed catastrophically once exposed to real production data volume and concurrency. The outage nearly cost the banking license and was remediated in production only just before the 48-hour regulatory threshold.

To prevent any service orchestrated across our product families from shipping code that is functionally green on toy fixtures while hiding O(N) file-system scans, N+1 queries, unbounded result sets, or tail-latency regressions at scale, scale and volume testing must be promoted from an optional late-stage check to a mandatory, multi-layered quality gate.

## Decision

Scale and volume testing is enforced across **four mandatory layers** for every service serving real traffic or data. Each layer balances fast feedback and free-only CI economics against realistic production load verification.

### Layer 1: Every PR (cheap, hard gates)

1. **Static I/O rules and architecture tests enforced in CI** (never checklist-only):
   - Ban file-system scans (globbing, directory listings, directory walks) on request or hot paths.
   - Ban database queries or remote network calls inside loops (N+1 anti-patterns).
   - Ban unbounded result sets (every list query must be paginated or strictly bounded).
   - Ban synchronous blocking I/O in tight loops.
   - Enforce via stack-native static rules and architecture tests (for example Python AST static I/O rules and Java 25 LTS ArchUnit suites).
2. **Per-endpoint and per-job I/O budget tests**:
   - Assert maximum database queries per request (via datasource proxy or ORM statistics), maximum local file and network calls, and a latency budget on a seeded mid-size dataset.
   - A budget breach fails the PR build even when every functional test passes.
3. **Single config loader and ratchet discipline**:
   - All I/O budgets live in each repository's single configuration loader or versioned budget policy file—never hardcoded inside tests.
   - Never delete, skip, or weaken a budget test to get green; raising any budget requires an explicit written justification in the PR description.

### Layer 2: Nightly and pre-release (heavy production-scale suites)

1. **Production-scale synthetic data generation**:
   - Maintain reproducible, seeded synthetic data generators per product family with realistic table cardinality, child-record fan-out, and skewed hot keys. Real customer data is strictly prohibited.
2. **Volume, load, spike, and soak execution**:
   - Run k6, Gatling, or equivalent suites against the seeded production-scale dataset nightly, on release candidates, and on demand (kept off per-PR CI to preserve free, cheap CI execution).
3. **Baseline comparison and monotonic ratchet**:
   - Compare every run against the stored baseline and fail on > 10% p95 latency regression, any rise in error rate, or growth in per-request disk or network I/O.
   - Ratchet the stored baseline forward only when the new run is equal or better.
4. **Fault injection and host resource safety**:
   - Inject degraded-dependency faults (slow disk, slow network, timeouts via Toxiproxy or equivalent) under production-like CPU, memory, and disk caps.
   - Run heavy suites only in bounded containers or dedicated hosts, verify free disk before launch, and clean up synthetic datasets and artifacts automatically via lifecycle events.

### Layer 3: Release (staged rollout with automatic rollback)

1. **Feature flag and kill switch**: Every new feature ships behind a configuration flag with an instant kill switch.
2. **Temporal-driven staged rollout**: Advance traffic progressively (`1% -> 10% -> 100%`, or dark-launch / shadow traffic first) through the release workflow.
3. **Automated SLO-driven rollback**: Monitor latency, error rate, disk and network I/O, and resource saturation at every rollout stage; on SLO breach, the workflow disables the flag and rolls back automatically without waiting for human intervention, then alerts the owner.
4. **Mandatory rollback prerequisite**: A verified rollback path is required before any release; releases without one are blocked fail-closed.

### Layer 4: Agent permissions and proactive scope

1. **Read-only production access for agents**: Agents never modify production directly and receive read-only telemetry and logs only.
2. **No gate bypasses for urgent fixes**: Urgent fixes may take a fast lane, never a gate bypass; every fix requires a failing-first regression test, an I/O budget check, and human approval for production release.
3. **Explicit proactive scope boundary**: This ADR establishes proactive scale testing and release safety. AI-driven incident management and automated post-mortem analysis remain future planned capabilities and must not be described as live in documentation or external materials until implemented and verified.

## Consequences

### Positive

- Catches N+1 queries, unbounded scans, and hot-path I/O amplification at PR time before code merges to `main`.
- Surfaces cardinality-driven, cache-management, and tail-latency failures on realistic synthetic volumes before production exposure.
- Ensures production rollouts are reversible within seconds via feature flags and automated SLO rollback rather than manual firefighting under regulatory time pressure.
- Keeps per-PR CI fast and free by separating lightweight Layer 1 checks from nightly/pre-release Layer 2 volume runs.

### Trade-offs and Costs

- Teams must maintain seeded synthetic data generators, I/O budget configurations in the single loader, and baseline metrics alongside application code.
- Introducing Layer 1 static rules on existing repositories requires baselining legacy violations so pre-existing debt is tracked while all new violations block immediately.
- Every Definition of Done now requires Layer 1 gates green, Layer 2 volume coverage (or an explicit tracked card prior to release), and a Layer 3 feature flag with a verified rollback path.

### Follow-on Implementation Program

This ADR is card `1 of 8` in the scale-and-volume testing program, implemented in subsequent cards including static I/O rules and architecture tests (`ORCH-11`), per-endpoint I/O budget harnesses (`ORCH-12`), and seeded production-scale synthetic data generators (`ORCH-13`).
