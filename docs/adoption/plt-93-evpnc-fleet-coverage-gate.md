# PLT-93 — `[TEST-P1-11]` EV PnC 9-Repository `>= 85%` JaCoCo / `go-cover` CI Coverage Gate

- **Card:** `PLT-93`
- **Family:** `PLT`
- **Programme:** `[TEST-P1-11]`
- **Owners (Roles):** `application-architect`, `cicd-devsecops`
- **Traceability:** `UC-PLT-52` / `PLT-FS-07` / `PLT-F65` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-93`)
- **Workflow ID Pattern:** `/plt/fleet-coverage-gate/platform-walking-skeletons/mvp-1/evpnc-coverage-gate/v01/enforce-fleet-coverage`
- **Gherkin Specs:** `features/backlog/plt_93.feature`, `tests/acceptance/features/plt/65_evpnc_fleet_coverage_gate.feature`

## 1. Covered 9 EV PnC Repositories and Stack Matrix

| Repository | Stack / Gate | Minimum Bundle & Module Coverage | CI Step Summary |
| :--- | :--- | ---: | :--- |
| `COPUR/EV_PnC_Consent_registry` | Java 25 LTS / Gradle `jacocoTestCoverageVerification` | `>= 85.0%` | `$GITHUB_STEP_SUMMARY` |
| `COPUR/EV_PnC_Consent_decision` | Java 25 LTS / Gradle `jacocoTestCoverageVerification` | `>= 85.0%` | `$GITHUB_STEP_SUMMARY` |
| `COPUR/EV_PNC_ocpi-emsp` | Java 25 LTS / Gradle `jacocoTestCoverageVerification` | `>= 85.0%` | `$GITHUB_STEP_SUMMARY` |
| `COPUR/EV_PNC_hub-gateway` | Java 25 LTS / Gradle `jacocoTestCoverageVerification` | `>= 85.0%` | `$GITHUB_STEP_SUMMARY` |
| `COPUR/EV_PNC_loyalty` | Java 25 LTS / Gradle `jacocoTestCoverageVerification` | `>= 85.0%` | `$GITHUB_STEP_SUMMARY` |
| `COPUR/EV_PNC_pilot-analytics` | Java 25 LTS / Gradle `jacocoTestCoverageVerification` | `>= 85.0%` | `$GITHUB_STEP_SUMMARY` |
| `COPUR/EV_PNC_planner` | Go `1.27` / `go tool cover -func` | `>= 85.0%` | `$GITHUB_STEP_SUMMARY` |
| `COPUR/EV_PNC_telemetry` | Go `1.27` / `go tool cover -func` | `>= 85.0%` | `$GITHUB_STEP_SUMMARY` |
| `COPUR/EV_PNC_infra-modules` | Go `1.27` / `go tool cover -func` | `>= 85.0%` | `$GITHUB_STEP_SUMMARY` |

## 2. Enforcement Rules and `WIP max 2` Single-Repo Rollout

1. **Fail-Closed Sub-85% CI Gate:** `EvPncFleetCoverageGateWorkflow` parses JaCoCo XML line counters and `go tool cover -func` statement summaries across both the repository bundle and individual packages/modules; any measurement `< 85.0%` fails CI closed (`COVERAGE_BELOW_THRESHOLD`, `MODULE_COVERAGE_BELOW_THRESHOLD`).
2. **Free-Only Self-Hosted CI & Zero Bypass:** Rendered and verified workflows run exclusively on `["self-hosted", "copur-free", "linux", "arm64"]` with 40-char SHA-pinned Actions, measured `%` written to `$GITHUB_STEP_SUMMARY`, and zero `continue-on-error: true` or `--no-verify` flags.
3. **One PR Per Repo Under `WIP max 2` (`plan_fleet_coverage_pr_wave`):** Schedules strictly single-repository coverage-gate pull requests while capping active open pull requests across the wave at `WIP max 2`.

## 3. Twelve-Factor Configuration (`orchestrator.config.evpnc_fleet_coverage_gate_env`)

| Variable | Default | Validation |
|---|---|---|
| `CHIEF_EVPNC_COV_ENABLED` | `true` | Boolean; `false` fails closed |
| `CHIEF_EVPNC_COV_MIN_PCT` | `85.0` | Float `85.0..100.0` |
| `CHIEF_EVPNC_COV_WIP_MAX` | `2` | Integer `1..2` |
| `CHIEF_EVPNC_COV_JAVA_MAJOR` | `25` | Java 25 LTS |
| `CHIEF_EVPNC_COV_GO_MINOR` | `1.27` | Go `1.27` |
| `CHIEF_EVPNC_COV_WORKFLOW_ID` | `/plt/fleet-coverage-gate/platform-walking-skeletons/mvp-1/evpnc-coverage-gate/v01/enforce-fleet-coverage` | 7-segment slash path |
