# Release management for chief-orchestrator

Status: design + Phase-R1 implementation (9 Dec 2026). Scope from the owner, 9 Dec 2026 08:47–08:50:
parallel repos, event-sourced features, deployable packages per MVP featureset, cross-package regression,
differential verification, next-package planning with replay / pause / rollback, and a gamified local web GUI
with authN + RBAC.

Hard rules that apply to everything below: test-first (unit, functional, integration, acceptance), no test is
deleted, skipped or weakened, coverage >= 95 % with no exclusions, the regression manifest lists every test id,
local only (no push), gitleaks clean, tokens masked, `mac_guard` before heavy runs, and **all configuration
lives in one loader** (`src/orchestrator/config.py` reading `config/orchestrator.yaml` + `CHIEF_*` env overrides,
with defaults and validation in one place).

```mermaid
flowchart LR
  subgraph Repos["Repos (config: repos[])"]
    DEN["DEN<br/>queue chief-den"]
    OTH["CON / OPF / ... (listed, disabled)"]
  end
  subgraph Temporal["Temporal (namespace agentops)"]
    RL["RepoLane workflow<br/>id: lane/&lt;slug&gt;"]
    BP["BuildPackage<br/>id: &lt;slug&gt;/pkg/&lt;version&gt;"]
    XR["CrossRegression child"]
    DV["DiffVerify child"]
  end
  HS["Heavy-slot limiter<br/>capacity from mac_guard (1-2)"]
  ES[("Event store<br/>Postgres temporal DB,<br/>schema chief_release,<br/>hash chain")]
  EX[".release/events.jsonl<br/>(export via PR, later)"]
  PR["Merged PRs<br/>label feature:* or<br/>.release/feature.yaml"]
  CLI["bin/release plan / rollback / build / verify"]
  WEB["Web GUI 127.0.0.1<br/>viewer / release-manager"]
  DEN --> RL --> BP
  BP --> XR --> HS
  BP --> DV --> HS
  PR -->|ingest| ES
  CLI -->|PackagePlanned, FeaturePaused,<br/>FeatureReplayed, FeatureRolledBack| ES
  WEB -->|same API, RBAC + audit| ES
  BP -->|PackageBuilt / Verified / Rejected| ES
  ES -->|projection: featureset per MVP| BP
  ES -. export .-> EX
  WEB -->|read| Temporal
```

## 1. Parallel repos
* `config.repos[]` lists every repo: `slug`, `repo`, `enabled`, `queue` (default `chief-<slug>`), `mirror`,
  `keychain_service`, `features` (owned paths, probes) and `golden` dataset. DEN is enabled; the rest are listed
  and disabled.
* One Temporal task queue and one worker per enabled repo (`bin/workers.sh start` starts one process per repo,
  nohup, never launchd). Workflow ids are namespaced: `lane/<slug>`, `<slug>/pkg/<version>`,
  `<slug>/xreg/<version>`, `<slug>/verify/<version>`.
* Isolation: each repo has its own queue, worker, mirror and workflow ids, so a stuck or failing repo cannot
  occupy another repo's pollers. The only shared resource is the **heavy-slot limiter**.
* Heavy-slot limiter: file-lock slots under `var/locks/heavy/` (works across worker processes). Capacity is
  computed from `mac_guard` at acquire time: guard not ok -> 0 (activity retries later with backoff),
  swap above `limiter.swap_pressure_mb` -> `limiter.slots_under_pressure` (1), otherwise `limiter.slots_max` (2).
  Activities heartbeat while holding a slot; a crashed holder's lock is stale after `limiter.stale_seconds`.

## 2. Feature events (event sourcing)
Event types: `FeatureAdded, FeatureChanged, FeatureRemoved, FeaturePaused, FeatureReplayed, FeatureRolledBack,
PackagePlanned, PackageBuilt, PackageVerified, PackageRejected` (+ `AuditAction` for GUI/CLI actor trail).

Envelope (canonical JSON, sorted keys):

```json
{"type": "FeatureChanged", "repo": "den", "feature": "DEN-S2", "version": 2, "actor": "chief-den",
 "ts": "2026-12-08T18:03:54Z", "commit": "edc2206...", "pr": 25, "mvp": "MVP-2",
 "tests": ["DEN-S2-S1", "DEN-S2-S2"], "paths": ["nodejs/src/services/newsPublishing/guardrails.ts"],
 "data": {}}
```

* Store: Postgres (existing server, `temporal` DB owned by role `temporal_orch`), schema `chief_release`,
  table `events(repo, seq, prev_hash, hash, body, body_json, created_at)`, unique `(repo, seq)`. Each append
  takes a per-repo advisory lock and computes `hash = sha256(prev_hash || body)` in SQL; triggers reject
  `UPDATE`/`DELETE` (append-only). `verify_chain()` recomputes every hash in Python. A `FileStore` (jsonl,
  same chain) is used by tests and for the `.release/events.jsonl` export.
* Featureset per MVP is a projection: fold events in seq order; a feature's current version is its last
  Added/Changed/RolledBack version; Removed drops it; MVP-n featureset = all live features whose first `mvp`
  label is <= n (cumulative, matching the regression-manifest rule).
* Ingest from merged PRs: a PR label `feature:<ID>:<added|changed|removed>` or a `.release/feature.yaml`
  change declaration in the PR (schema below). Chiefs must add/update `.release/feature.yaml` in every PR that
  adds or changes a feature; the TDD gate can later require it.

```yaml
# .release/feature.yaml (one entry per feature touched by the PR)
features:
  - id: DEN-S2
    change: changed            # added | changed | removed
    mvp: MVP-2
    tests: [DEN-S2-S1, DEN-S2-S2]
    paths: [nodejs/src/services/newsPublishing/guardrails.ts]
    expected_diff: .release/expected-diff/DEN-S2.yaml   # required for "changed" if outputs differ
    migrations: {up: null, down: null}                 # required for rollback of schema/data changes
```

## 3. Deployable package per MVP featureset
`BuildPackage(repo, mvp, plan?)` -> manifest `var/packages/<slug>/<version>.json`:
`package_id` (`<slug>-<semver>`), `semver` (major = MVP number, minor = package count in MVP, patch = 0),
`features` [{id, version, commit, paths, tests, pinned_from?}], `source_sha`, `image_digests` (from the
repo's release workflow when present; `veri yok` otherwise, never invented), `sbom_ref`
(0security `sbom generate` output hash when run), `test_manifest` (all test ids), `paused`, `replayed`,
`rolled_back`. Emits `PackageBuilt`.

## 4. Cross-package regression
Earlier packages sharing >= 1 feature with the new one are selected; for each, the union of their unit +
functional test ids for the shared features must be present and passing against the new package
(cumulative rule). Lost (missing) or failing inherited tests fail the run. Paused features' **own** tests are
excluded; shared/inherited tests always run. Runner is pluggable per repo (`test_runner`): `manifest`
(presence in the regression manifest at the package source SHA + status PASS) or `command` (repo-specific
runner reporting JUnit). DEN uses `manifest` in Phase-R1 (its BDD suite needs the full local stack).

## 5. Differential verification
Golden data: `tests/fixtures/golden/<feature>/<dataset-version>/inputs.jsonl` (one JSON input per line) plus
`dataset.yaml` (version, sha256 of inputs, volatile fields). Probes: per feature, a module path and exported
pure functions; the runner extracts the module at the feature's commit (`git show`) and runs it in Node over
every input. Outputs are normalized (volatile keys such as `ts`, `id`, `createdAt` and ISO timestamps / UUIDs
replaced by placeholders), then compared old vs new. Identical -> `PackageVerified`. Differences only in
features declared Changed **and** covered by an expected-diff file (`{feature, input_index, function,
old, new}` entries) -> `PackageVerified` with the diff recorded. Anything else -> `PackageRejected` with the
diff report. The verification record holds sha256 of inputs, outputs (old/new), versions and the verdict.

## 6. Next-package planning: replay, pause, rollback
`bin/release plan <repo> [--replay F]... [--pause F]...` and `bin/release rollback <repo> <F> [--to V]`.
* replay: re-include F and re-run its tests and rebuild (`FeatureReplayed`).
* pause: exclude F from the next package (`FeaturePaused`); F's own tests are excluded, shared/inherited ones
  still run.
* rollback: `FeatureRolledBack` pins F to its previous version (or `--to V`). Strategy: **path pin** - the
  feature's owned `paths` are taken from the commit of the target version (equivalent to a reverse patch of
  the range limited to those paths). Checks after rollback: F's previous-version tests pass, every other
  feature's tests pass, and differential verification of F against the earlier package that shipped version V
  is **byte-for-byte equal**.
* Limits: path pin only works when the feature owns its paths; shared files changed by several features need
  a flag variant (feature flag selecting old/new behaviour) instead. Data/schema changes need a declared
  `down` migration in `.release/feature.yaml`; without one the rollback plan is rejected. External side
  effects (sent posts, published packages) are not reversible.
* Each command writes `var/plans/<slug>/<plan-id>.json` and emits `PackagePlanned`.

## 7. Gamified web GUI
`python -m orchestrator.web` (bound to `127.0.0.1`, port from the config loader). Views: repo lanes (live
Temporal runs per queue), feature timeline, package cards with verification badges and diff links,
regression matrix (packages x shared features), next-package planner (replay / pause / rollback toggles),
leaderboard with the XP model of the canvas dashboard (+ verified package, green inherited regression,
streaks, badges zero-regression / clean-rollback / CVE-clean).
* AuthN + RBAC (mandatory): roles `viewer` (read) and `release-manager` (planner actions, with explicit
  confirmation and an `AuditAction` event). OIDC client for the ELMS Keycloak realm is configured in the loader
  (`auth.mode: oidc`, issuer, client id, role claim `realm_access.roles`); until Keycloak runs locally,
  `auth.mode: local` uses PBKDF2-SHA256 hashed credentials read from the macOS keychain (never in git).
  Sessions are random server-side tokens in HttpOnly SameSite=Strict cookies; state-changing calls need a CSRF
  token. No secrets are sent to the frontend.
* The canvas dashboard stays the shareable snapshot.

## 8. Open decisions for the owner
1. Canonical event log: Postgres (proposed; append-only + hash chain, export to `.release/events.jsonl` by PR)
   or the repo file as canonical with Postgres as an index.
2. Whether `.release/feature.yaml` becomes mandatory in every chief PR (TDD gate rule).
3. Whether DEN's `command` test runner (full BDD stack) runs in cross-package regression, at the cost of
   heavy slots.

## 9. Implementation status (9 Dec 2026, 09:35)

- Modules: `config.py` (single loader), `events.py`, `ingest.py`, `packages.py`, `diffverify.py`, `limiter.py`,
  `release.py`, `release_wf.py`, `release_cli.py` (`bin/release`), `auth.py`, `decisions.py`, `gamify.py`, `web.py` + `webui/`.
- Canonical log: Postgres DB `temporal`, schema `chief_release` (hash chain verified, UPDATE/DELETE blocked by trigger).
- **DEN demo (Temporal BuildPackage, real history):**
  - `den-1.0.0` (MVP-1 @ fc646d6: J1, S1, S2 v1) → verified (baseline, no earlier package).
  - `den-2.0.0` (MVP-2 @ edc2206: J1, S1, S2 v2, J7-APPROVE) → regression 8/8 inherited green (J1, S1, S2), differential
    verification on golden DEN-S2 v1: 4 diffs, all declared in `expected-diff/v1-to-v2.yaml` → verified.
  - rollback plan `den-MVP-2-9e93dbb5`: DEN-S2 v2→v1 (path-pin to fc646d6, reverse patch in `var/release/plans/den/`).
  - `den-2.1.0` (S2 pinned v1) → regression 12 inherited green (S2 vs den-2.0.0 = n/a rolled back), outputs vs
    `den-1.0.0` byte-for-byte equal (sha256 2ce99ff60c… both) → verified.
  - An accidental second demo run added `den-1.1.0` (rejected: fc646d6 has no `regression/*.manifest`, so the manifest
    runner cannot evidence its tests) and `den-2.2.0` (verified). They stay in the append-only log with an AuditAction
    note (seq 18). `release.demo` now refuses to run twice on the same log.
- **Decision/audit seam:** `decisions.decide(identity, action, resource)` (every GUI RBAC decision) and
  `decisions.planner_action(...)` (every replay/pause/rollback, GUI and CLI). feature/agent-aaa plugs in with
  `decisions.register_audit(audit.record)`; no separate audit table exists here.
- **GUI:** `bin/web.sh start` → http://127.0.0.1:8765/ ; users via `bin/web-users.py` (PBKDF2 JSON in keychain
  `chief.orch.web-users`, logins readable in Keychain Access under `chief.orch.web-login`). OIDC: authorize URL + PKCE
  ready; the callback (code exchange + JWKS verification) is enabled once the ELMS Keycloak realm runs.
- Workers: `bin/workers.sh start` runs one worker per enabled repo on `chief-<slug>`.

## 10. Decisions applied (9 Dec 2026, the owner via the lead)

1. **Canonical log and export.** Postgres `chief_release` stays canonical. `bin/release export <repo> [--to DIR] [--check]` writes a
   deterministic `.release/events.jsonl` (one `{seq, prev_hash, hash, body}` line per event, sorted keys, identical bytes on every
   machine) into the PR worktree. It refuses a broken chain or secret-like content. `--check` exits 0 only when the file is `current`
   (else `behind|diverged|broken|missing`, exit 1).
2. **Feature declarations are mandatory.** `policy/den.yaml` `release:` section. A PR that changes implementation files or carries a
   `feature:<ID>:<change>` label must include `.release/feature.yaml` and a current `.release/events.jsonl`; otherwise the policy gate
   fails with `feature_declaration_missing|invalid|mismatch` or `release_export_missing|broken|secret` and a message saying what to add.
   Replays of historical PRs (card mode `replay`) record `release.skipped` and are not enforced, because they predate the rule.
3. **Runners.** `command` (default for every repo and for verification) re-runs the inherited suite in a throwaway worktree at the
   package SHA, through the global slot limiter, and waits while mac_guard defers (`limiter.wait_s`, `poll_s`). Evidence is
   `re-executed`. `manifest` is a fast pre-check only; evidence `precheck`, labelled so in the event payload, API and GUI chip.
   Results formats: `lines`, `junit`, `cucumber-json` (ids mapped through the manifest `loc`). Own-test failures fail a re-executed run.
4. **Security severities.** Only CRITICAL blocks (`security.block_severities`). HIGH is recorded (`cve.new_review`, sweep
   `findings`) and shown in the GUI "Security findings" panel (`/api/findings`).
5. **Measurement vs live workers.** `bin/measure.sh` uses its own `CHIEF_QUEUE=chief-measure-$$` and never starts workers on
   `chief-den`, `security-cve` or `release`. While launchd workers (`com.copur.chief-orch.*`) are loaded, `bin/measure-scope.sh`
   says `safe`: Phase 0 and canary acceptance (they target `chief-den` and kill a worker) are skipped and results go to
   `var/kpi.safe.json`; `MEASURE_FULL=1` forces the full run for a maintenance window.

## 11. Phase 0 acceptance on its own queue (the owner approved 9 Dec 2026, 09:58)

- `tests/acceptance/test_phase0.py` reads its task queue from the one config loader: `config.acceptance_queue()`, default
  `chief-acceptance-<pytest pid>` (`acceptance.queue_prefix`). `CHIEF_ACCEPTANCE_QUEUE` overrides it; config refuses a live queue
  (every repo queue, `chief-den`, `security-cve`, `release`, `chief-den-canary`).
- The acceptance `worker` fixture starts its own worker (`orchestrator.accworker`) on that queue and tracks its pid in
  `var/acceptance-worker-<pytest pid>.pid`. A2 kills only that tracked pid, and only after reading `CHIEF_QUEUE` from the process
  environment; a worker on a live queue is refused (`RefusedToKill`). `bin/worker.sh` is no longer used by the tests (its pidfile was
  filled by `pgrep`, which could pick a launchd worker). A4 measures the RSS of the tracked acceptance worker.
- `test_canary.py` needed no change: it uses the canary deployment queue `chief-den-canary` and its own pidfiles.
- All 24 assertions in `test_phase0.py` are byte-identical to the locked version.
- `bin/measure.sh` always runs the full suite (Phase 0 and canary included). It waits for mac_guard and for swap below
  `MEASURE_SWAP_MAX_MB` (12000) for up to `MEASURE_WAIT_S` seconds, then exits 3. It never skips tests. The `safe` scope and
  `bin/measure-scope.sh` are removed.
