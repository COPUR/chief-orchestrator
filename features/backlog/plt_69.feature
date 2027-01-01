@PLT-69 @EL-2 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-69 @UC-PLT-44 @PLT-FS-10 @PLT-F52 @kaneo-backlog
Feature: Api-Souq-Plus governed API, event, and MCP registry epic orchestration and guardrails (EL-2)
  As the platform owner
  I want the [EL-2 EPIC] Api-Souq-Plus architecture, 11-card dependency DAG (PLT-70..PLT-80), per-service shard routing, Kong human-review policy, scoped GitHub App token boundary, and pilot-first rollout guardrail codified and enforced
  So that manual Mac-bound registry refresh is replaced by a deterministic CI/CD-governed registry flow with zero cross-repo write PATs, zero monolithic PR contention, zero unapproved registry pushes, and human-held kong/** reviews.

  @happy @dag @guardrails
  Scenario: EL-2 dependency DAG, per-service shard proposal, Scalar portal selection, and kong/** human-review hold validate cleanly
    Given the single config loader provides "api_souq_plus_epic_env" for "PLT-69" with private registry "COPUR/Api-Souq-Plus", portal "scalar", max pilot repos 2, and default "owner_push_approved" false
    When "evaluate_child_card_readiness" evaluates the 11-card EL-2 dependency DAG ("1 + 3a -> 2,3 -> 4,5,6 -> 7 -> 8,9 -> 10")
    Then wave-0 foundations "PLT-70" (EL-2.1 ADR + Draft 2020-12 schema) and "PLT-80" (EL-2.3a brand collision check) are immediately runnable, while "PLT-72" (EL-2.3 registry repo) blocks until both "PLT-70" and "PLT-80" complete, and "PLT-79" (EL-2.10 retire LaunchAgent) blocks until "PLT-77" and "PLT-78" complete
    And once "owner_push_approved" is enabled, a per-service shard proposal under "sources/COPUR/EV_PnC_Consent_contracts/" with "REST", "event", or "MCP" contracts, "github_app_scoped" auth, and<=2 pilot repos passes validation while any "kong/**" path sets "requires_human_review" true

  @negative @fail-closed
  Scenario: Premature registry push before owner approval, monolithic shard paths, cross-repo write PATs, public API without contract, unauthenticated public Kong route, >2 pilot repos, or out-of-order child card fails closed
    Given the EL-2 Api-Souq-Plus epic governance policy is active for "PLT-69"
    When a proposal pushes to "COPUR/Api-Souq-Plus" while "owner_push_approved" is false, uses a cross-repo write PAT, writes outside "sources/<owner>/<repo>/" or "kong/", exposes a "public" or "partner" interface without a contract spec or without Kong authentication, rolls out to more than 2 pilot repos in wave 1, selects a non-Scalar portal or public registry visibility, or dispatches a child card before its DAG prerequisites are satisfied
    Then validation fails closed with explicit violation codes

  @idempotency
  Scenario: Re-evaluating EL-2 DAG readiness and shard proposals is deterministic and side-effect free
    Given identical completed child card sets and shard sync proposals
    When "evaluate_child_card_readiness" and "evaluate_shard_sync_proposal" run repeatedly
    Then every run produces identical verdicts and mutates zero files

  @documentation @anonymity
  Scenario: Canonical EL-2 Api-Souq-Plus epic blueprint covers all 11 child cards, baseline counts (12/771/329/23), consensus toolchains, and strict anonymity
    Given the canonical blueprint "docs/adoption/plt-69-api-souq-plus-governed-registry-epic.md"
    When "validate_asp_epic_markdown" checks all 11 child cards ("PLT-70".."PLT-80"), workflow ID "/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/governed-registry-epic/v01/orchestrate-asp-registry", baseline inventory metrics, and personal-identity hygiene
    Then validation succeeds with zero missing sections and zero personal identity leaks
