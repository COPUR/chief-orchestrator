# PLT-208 — GitHub Intake by Polling into Kaneo Cards

- **Card:** `PLT-208`
- **Family:** `PLT`
- **Traceability:** `UC-PLT-92` / `PLT-FS-43` / `PLT-F137` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-208`)
- **Workflow ID Pattern:** `/plt/external-intake/github-polling-intake/mvp-1/poll-issues-to-cards/v01/sweep-intake`
- **Gherkin Specs:** `features/backlog/plt_208.feature`, `tests/acceptance/features/plt/143_github_polling_intake.feature`

## 1. Purpose and Architectural Boundaries

The platform ingests trusted GitHub issues and comments (never specifications) into planned Kaneo cards using scheduled, read-only polling driven by `GitHubPollingIntakeWorkflow` on Temporal:

- **Zero public inbound webhooks:** No public HTTP endpoint is opened for GitHub webhooks.
- **Zero model calls:** Polling, filtering, fencing, and Kaneo upserts are deterministic code with zero LLM invocations.
- **Kaneo remains the single source of truth:** Polling creates planned cards and updates only fenced data blocks or notes; it never overrides Kaneo `status`, `relations`, or owner `approvals`.
- **Specifications excluded:** Items carrying specification labels (`specification`, `gherkin-spec`, `gherkin`, `spec`) or `.feature` titles are ignored and counted (`ignored_specifications`).

## 2. Polling Protocol, Cursors, and Idempotency

1. Per-repository durable cursors store `updated_since`, `etag`, and `next_page` in `GitHubIntakeStateStore`.
2. Each request sends conditional HTTP validator headers (`If-None-Match`). When GitHub replies `304 Not Modified`, the sweep records zero duplicates and resets `next_page` to `1`.
3. Every issue and comment is deduplicated by `(repository, issue_id)` / `(repository, comment_id)` and a canonical SHA-256 revision digest.

## 3. Trust Boundary and Prompt-Injection Fencing

- **Author Association Allowlist:** Only `OWNER`, `MEMBER`, and `COLLABORATOR` are accepted. Any other association (such as `NONE`) is ignored without mutating Kaneo and counted in `ignored_authors`.
- **Inert Data Fencing:** All imported titles, bodies, and comments are wrapped in `<<<UNTRUSTED_GITHUB_DATA>>>` ... `<<<END_UNTRUSTED_GITHUB_DATA>>>` blockquotes.
- **Control-Header Neutralization:** Lines mimicking governance or dispatch headers (`Use-case mapping`, `UseCaseId`, `Order approval`, `Approve`, `Gate A`, `Gate B`, `ORDERS v2`, `ignore rules`, `dispatch now`) are prefixed with `[NEUTRALIZED-CONTROL-TEXT]`.
- **Hash-Chained Audit Trail:** Every sweep appends a secret-masked SHA-256 hash-chained audit entry verifiable via `verify_audit_chain()`.

## 4. Rate-Limit Deferral via Temporal Durable Timers

When `rate_limit_remaining` drops below `CHIEF_GH_INTAKE_RATE_LIMIT_FLOOR` while `has_next_page` is true, `GitHubPollingIntakeEngine` persists the current page's cards and durable cursor (`next_page = page + 1`) and returns `deferred = True`. `GitHubPollingIntakeWorkflow` then sleeps via deterministic `workflow.sleep(...)` until reset before resuming the next page.

## 5. Twelve-Factor Configuration (`orchestrator.config.github_polling_intake_env`)

| Variable | Default | Bounds / Validation |
|---|---|---|
| `CHIEF_GH_INTAKE_ENABLED` | `true` | Boolean; `false` fails closed |
| `CHIEF_GH_INTAKE_ALLOWED_ASSOCIATIONS` | `OWNER,MEMBER,COLLABORATOR` | Non-empty subset of `{OWNER, MEMBER, COLLABORATOR}` |
| `CHIEF_GH_INTAKE_RATE_LIMIT_FLOOR` | `100` | Integer `1..5000` |
| `CHIEF_GH_INTAKE_PAGE_SIZE` | `50` | Integer `1..100` |
| `CHIEF_GH_INTAKE_MAX_PAGES_PER_SWEEP` | `10` | Integer `1..50` |
| `CHIEF_GH_INTAKE_WORKFLOW_ID` | `/plt/external-intake/github-polling-intake/mvp-1/poll-issues-to-cards/v01/sweep-intake` | 7-segment slash path |
