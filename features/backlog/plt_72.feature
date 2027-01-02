@PLT-72 @EL-2.3 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-72 @UC-PLT-44 @PLT-FS-10 @PLT-F54 @kaneo-backlog
Feature: Api-Souq-Plus private registry repository ruleset, CODEOWNERS, scoped GitHub App, and bot-PR approval policy (EL-2.3)
  As the platform owner
  I want the private COPUR/Api-Souq-Plus registry repository governance package (ruleset, CODEOWNERS, strict-pinning/forbid-python ci-auditor, scoped GitHub App installation check, bot-PR auto-merge vs human-hold policy, and PLT-80 brand collision sign-off) codified and gated behind explicit owner push approval
  So that zero push occurs to COPUR/Api-Souq-Plus before owner approval, zero PAT secrets exist in producer repos, catalog-only per-service shard PRs from the sync App are not stuck on hold while kong/**, schemas/**, public exposure, and breaking transitions always hold for human review.

  @happy @ruleset @codeowners @bot-pr-policy
  Scenario: Governance generators render compliant ruleset, CODEOWNERS, and scoped GitHub App manifest while bot-PR evaluator approves catalog-only shard diffs and holds kong/** diffs
    Given the single config loader provides "asp_registry_repo_gov_env" for "PLT-72" with PLT-80 brand collision sign-off enabled, sync bot "asp-registry-sync[bot]", merger "cicd-agent[bot]", and owner push approval defaulting to false
    When "render_main_ruleset", "render_codeowners", and "render_scoped_github_app_spec" generate the target governance artifacts
    Then the main ruleset enforces pull requests, forbids force-pushes and deletions, and requires all 5 checks ("audit / gitleaks", "audit / repository audit", "review / verdict", "ci-approver", "registry / validate-and-build")
    And CODEOWNERS protects "/kong/**", "/.github/**", and "/schemas/**" for platform and security owners
    And "evaluate_bot_registry_pr" approves a catalog-only per-service shard PR ("sources/COPUR/EV_PnC_Consent_contracts/api-manifest.yaml") from "asp-registry-sync[bot]" with distinct merger "cicd-agent[bot]", while holding any PR touching "kong/**", "schemas/**", ".github/**", "exposure=public" transitions, or breaking changes for human review

  @negative @fail-closed
  Scenario: Pushing to registry before owner approval, missing PLT-80 collision sign-off, non-zero gitleaks, producer PAT secrets, multi-repo write App installation, or identical opener/merger fails closed
    Given the PLT-72 registry repository governance policy is active
    When "evaluate_registry_push_readiness" runs before owner push approval, without PLT-80 collision sign-off, with non-zero gitleaks findings, when a producer repository carries a write PAT secret, when the sync GitHub App has write installation outside the private registry repo, or when opener and merger identities are identical
    Then validation fails closed with explicit violation codes and authorizes zero pushes to the private registry repository

  @idempotency
  Scenario: Re-rendering ruleset, CODEOWNERS, scoped GitHub App manifest, and evaluating bot-PR verdicts is deterministic and side-effect free
    Given identical PLT-72 policy configurations and bot-PR change sets
    When governance generators and "evaluate_bot_registry_pr" execute repeatedly
    Then every run produces byte-identical governance artifacts and identical approval/hold verdicts

  @documentation @anonymity
  Scenario: Canonical PLT-72 registry governance and PLT-80 collision sign-off dossier passes completeness and strict anonymity checks
    Given the canonical governance dossier "docs/adoption/plt-72-asp-registry-repo-governance.md"
    When "validate_asp_repo_gov_markdown" checks required ruleset checks, CODEOWNERS paths, scoped GitHub App permissions, bot-PR separation of duties, PLT-80 collision report attachment, workflow ID "/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/registry-repo-ruleset-app/v01/configure-asp-repo", and personal-identity hygiene
    Then validation succeeds with zero missing sections and zero personal identity leaks
