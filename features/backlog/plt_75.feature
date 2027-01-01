@PLT-75 @EL-2.6 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-75 @UC-PLT-46 @PLT-FS-10 @PLT-F57 @kaneo-backlog
Feature: Producer-to-registry sync on merge and release tag via dispatch model, per-service PRs, OpenAPI 3.1 normalization, and scoped GitHub App without cross-repo PATs (EL-2.6)
  As the platform and CI/CD DevSecOps owner
  I want pushes to main and release tags in producer repositories to trigger idempotent per-service shard imports (sources/<owner>/<repo>/) via a GitHub App scoped solely to the private registry repository (with zero cross-repo write PATs, zero pull_request_target triggers, Swagger 2.0 / OpenAPI 3.0 to OpenAPI 3.1.0 normalization, non-destructive version publication with highest-stable-main latest alias and breaking-change changelogs, README PoV/Swagger/ASP badge sync, and explicit downstream portal/Kong workflow dispatch, all gated behind explicit owner push approval)
  So that each pilot merge produces one clean isolated per-service PR within the 5-minute SLA, concurrent merges across different producer repos never conflict, re-running on the same SHA and specs produces zero spurious diffs and never moves latest or rewrites history, and zero write-capable PAT secrets exist in producer repositories.

  @happy @dispatch-sync @openapi-3.1 @release-tag @readme-badge
  Scenario: Producer main push and release tag normalize Swagger 2.0 / OpenAPI 3.0 to OpenAPI 3.1.0, preserve prior versions, retarget latest to highest stable main version, update README badge, and open isolated per-service PRs
    Given the single config loader provides "asp_producer_sync_env" for "PLT-75" with SLA 300 seconds, sync bot "asp-registry-sync[bot]", owner push approval defaulting to false, and workflow pattern "/plt/asp-catalog-ingestion/api-souq-plus-registry/mvp-1/producer-merge-sync-pr/v01/sync-producer-on-merge"
    And producer repository "COPUR/EV_PnC_Consent_contracts" pushes commit SHA1 on "refs/heads/main" with a Swagger 2.0 ("swagger: 2.0") contract at version "1.0.0", followed by commit SHA2 on "refs/heads/main" at version "2.0.0" with an oasdiff breaking changelog, followed by release tag "refs/tags/v2.0.0" at SHA2, while a second producer "COPUR/EV_PNC_payments" concurrently merges on "refs/heads/main" with an OpenAPI 3.0.3 spec
    When "apply_producer_sync_event" processes each event into its isolated per-service shard "sources/<owner>/<repo>/"
    Then Swagger 2.0 and OpenAPI 3.0.3 specifications are normalized deterministically to OpenAPI "3.1.0", prior version "1.0.0" is preserved alongside "2.0.0" with its breaking changelog, "latestVersion" resolves to "2.0.0" (ignoring pre-release tags such as "2.1.0-rc.1"), the README ASP registration block and badge reflect version "2.0.0" and SHA2, and concurrent producer PR branches ("asp-sync/COPUR/EV_PnC_Consent_contracts" vs "asp-sync/COPUR/EV_PNC_payments") touch disjoint paths with zero conflict

  @negative @fail-closed
  Scenario: pull_request_target triggers, producer write PAT secrets, non-main/non-release refs, non-40-hex commit SHAs, unapproved live registry writes, or README PoV/registration drift fail closed
    Given the PLT-75 producer-to-registry sync policy is active with owner push approval defaulting to false
    When "apply_producer_sync_event" or "validate_sync_workflow_security" encounters a workflow using "pull_request_target", a producer repository carrying a cross-repo write PAT secret, an unmerged feature-branch push ("refs/heads/feat/wip"), a malformed commit SHA, an attempt to execute live GitHub push before owner approval, a missing PoV Section 1 or drifted Sections 2-3 in README, or a disabled policy
    Then validation fails closed with explicit violation codes and authorizes zero live pushes or cross-repo writes

  @idempotency
  Scenario: Re-importing the same commit SHA and contract specs on push to main or release tag produces zero spurious diff and never rewrites history or moves latest
    Given a per-service shard already synced at commit SHA2 and version "2.0.0"
    When "apply_producer_sync_event" runs again for the exact same commit SHA2 (via duplicate main dispatch or release tag "refs/tags/v2.0.0" pointing to SHA2)
    Then "noop" is true, the serialized shard bytes and contract blobs are byte-identical, "latestVersion" stays "2.0.0", and version history is untouched

  @workflows @documentation @anonymity
  Scenario: SHA-pinned producer and registry workflow templates enforce zero PATs, explicit downstream CD dispatch, and zero pull_request_target while canonical PLT-75 dossier passes strict anonymity checks
    Given "render_producer_notify_workflow_yaml()" and "render_registry_receiver_workflow_yaml(policy)" generate the SHA-pinned producer and registry sync workflows (staged behind owner push approval) and "docs/adoption/plt-75-asp-producer-to-registry-sync.md" documents the EL-2.6 specification
    When "validate_sync_workflow_security" inspects both workflows and "validate_asp_producer_sync_markdown" checks required acceptance criteria, workflow ID, and personal-identity hygiene
    Then workflow security validation passes with zero PAT secrets, zero "pull_request_target" triggers, and explicit downstream "workflow_dispatch" / "workflow_run" CD chaining, and markdown validation reports zero errors
