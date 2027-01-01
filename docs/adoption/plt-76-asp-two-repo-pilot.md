# `[EL-2.7]` Two-Repo Pilot Verification (`EV_PnC_Consent_contracts` + Runtime API Service) (`PLT-76`)

- **Card**: `PLT-76` (`q4xsb19kesf3d7ts2uopho5d`)
- **Slice**: `EL-2.7` (End-to-End Two-Repo Pilot Before Fleet Rollout)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-76` · `UC-PLT-44` / `PLT-FS-10` / `PLT-F58`
- **Workflow ID Pattern**: `/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/two-repo-asp-pilot/v01/verify-asp-pilot`
- **Prerequisites**: `PLT-71` (`EL-2.2`), `PLT-73` (`EL-2.4`), `PLT-74` (`EL-2.5`), and `PLT-75` (`EL-2.6`)
- **Enforcement Module**: `src/orchestrator/asp_two_repo_pilot.py` (`orchestrator.config.asp_two_repo_pilot_env`)

---

## 1. Strict 2-Repo Pilot Boundary & Owner Push Hold Gate

1. **Pilot Allowlist (`No bulk push` to other repos / 81 repos)**: `asp_two_repo_pilot_env` locks the pilot strictly to **two** repositories — `COPUR/EV_PnC_Consent_contracts` (contracts repository) and one runtime API service (default `COPUR/EV_PNC_payments`, selectable via `CHIEF_ASP_PILOT_REPOS`). Any attempt to enroll a third repository or trigger bulk fleet rollout fails closed with `ASP_PILOT_BULK_ROLLOUT_FORBIDDEN`.
2. **Owner Push Approval Hold (`NO push until owner approves`)**: While `CHIEF_ASP_REPO_PUSH_APPROVED` (`owner_push_approved`) defaults to `false`, `verify_two_repo_pilot(..., trigger_live_push=True)` fails closed with `ASP_OWNER_PUSH_APPROVAL_PENDING`.

---

## 2. Seven Mandatory Two-Repo Pilot Acceptance Criteria (`EL-2.7`)

1. **Valid Manifest & 40-Char SHA-Pinned Shared Contract Gate**: Both pilot repositories carry a schema-valid manifest and invoke `COPUR/EV_PNC_infra-modules/.github/workflows/ci-api-contract-gate.yml@<40-hex-sha>` (mutable tags like `@v1` fail closed with `ASP_PILOT_GATE_NOT_SHA_PINNED`).
2. **Breaking vs Additive Gate Verification**: Each pilot repo proves a deliberately breaking branch fails the shared gate while an additive change passes cleanly.
3. **Merge-to-Main Registry PR, Valid Catalog Entry & Runtime Kong Route**: Merging to `main` opens an isolated per-service shard PR (`sources/<owner>/<repo>/`) producing a valid catalog entry and, for the runtime API service, an authenticated Kong route set (`kong/**` always held for human review).
4. **Route-Parity Test (`0` Undocumented HTTP/MCP Endpoints)**: `verify_route_parity` compares all runtime HTTP and MCP endpoints of the runtime API service against its documented contracts and fails closed on any undocumented endpoint (`ASP_PILOT_UNDOCUMENTED_ENDPOINTS`).
5. **Pilot Report With Timing & False-Positive Rate**: `verify_two_repo_pilot` emits a deterministic markdown report recording per-repo sync duration (`<= 300s` SLA), overall false-positive rate (`<= 5.0%` default threshold), PR links/refs, commit SHAs, and before/after spec formats.
6. **End-to-End Push-Triggered Import (OpenAPI 3.x + Legacy Swagger 2.0 -> OpenAPI 3.1.0) & Idempotent Re-Push**: The two-repo pilot proves both an OpenAPI 3.x import and a legacy Swagger 2.0 -> OpenAPI 3.1.0 conversion through the scoped GitHub App with zero producer PAT secrets, plus an idempotent re-push producing zero spurious diff (`noop=True`).
7. **README PoV / Exposed-Services / ASP Registration Contract & Release-Tag Badge Sync**: Both pilot repos carry the 3-section PoV README whose Sections 2–3 are validated against the manifest (failing CI on drift), and a release tag triggers idempotent ASP re-registration and automatic badge/version update without bulk-pushing this machinery to any other repository.
