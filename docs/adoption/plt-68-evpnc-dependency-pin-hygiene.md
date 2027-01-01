# EV PnC 20-Repository Dependency & Immutable Pin Hygiene Specification (`PLT-68`)

- **Card**: `PLT-68` (`nhch9v96doptqnswb3dk91gy`)
- **Control**: `[SEC-DEP]` (Dependabot Watchdog Audit, `2026-12-04`)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-68` · `UC-PLT-43` / `PLT-FS-05` / `PLT-F51`
- **Workflow ID Pattern**: `/plt/dependency-pin-hygiene/platform-security-resilience/mvp-1/dependabot-and-lock-pins/v01/enforce-dependency-pins`
- **Enforcement Module**: `src/orchestrator/evpnc_pin_hygiene.py` (configured via `orchestrator.config.evpnc_pin_hygiene_env`)

---

## 1. Five Mandatory Supply-Chain & Pin Hygiene Gates (`[SEC-DEP]`)

1. **`.github/dependabot.yml` Across All 20 Repositories**: Every EV PnC repository MUST carry `.github/dependabot.yml` (`version: 2`, weekly schedule, `open-pull-requests-limit: 5`) covering `"github-actions"` plus its active build/container ecosystems (`"gradle"`, `"gomod"`, `"docker"`).
2. **Immutable `@sha256` Dockerfile Base Digests & Java 25 LTS Alignment**:
   - Every `FROM` base image (outside `scratch` and local build stage aliases) MUST pin an immutable `@sha256:<64-hex>` digest (`DOCKERFILE_UNPINNED_BASE_IMAGE`).
   - JVM service Dockerfiles (`eclipse-temurin:25-jre-alpine@sha256:...`) and `build.gradle` toolchains (`JavaLanguageVersion.of(25)`) MUST both align on **Java 25 LTS** per `ADR-0026`, eliminating the 25-vs-26 mismatch (`JAVA_VERSION_DRIFT_OR_MISMATCH`).
3. **Go `1.27` Toolchain Alignment & `go.sum` Integrity**:
   - Every `go.mod` across EV PnC Go modules (including `EV_PNC_planner`, `EV_PNC_telemetry`, and `EV_PNC_ocpi-model`) MUST declare `go 1.27` (`GO_TOOLCHAIN_VERSION_DRIFT`) and commit `go.sum` whenever external `require` entries exist (`GO_SUM_MISSING_FOR_DEPENDENCIES`).
4. **Gradle Lockfiles, Wrapper SHA-256 Checksum & JUnit BOM**:
   - Every Gradle repository MUST commit `gradle.lockfile` (`GRADLE_LOCKFILE_MISSING`), pin `distributionSha256Sum` in `gradle/wrapper/gradle-wrapper.properties` (`GRADLE_WRAPPER_SHA256_MISSING`), and enforce `org.junit:junit-bom >= 5.12.2` (`JUNIT_BOM_BELOW_MINIMUM`).
5. **40-Char SHA GitHub Action Pinning & Engineering Lead Caller-PR Merge Signal**:
   - All external `uses:` steps MUST pin a 40-character commit SHA (`GITHUB_ACTION_NOT_SHA_PINNED`, e.g., `actions/checkout` v6.1.0 SHA instead of mutable `@v4`).
   - Touching caller `review.yml` / `auditor.yml` PRs across the 19 caller repositories is held fail-closed (`CALLER_PR_AWAITS_EL_SIGNAL`) until the Engineering Lead merge signal (`CHIEF_PIN_HYGIENE_CALLER_PR_EL_SIGNAL=true`) is issued.

---

## 2. Covered 20 EV PnC Repository Estate & Ecosystem Matrix

| Repository | Required `dependabot.yml` Ecosystems | Runtime / Lockfile Pin Requirements |
| :--- | :--- | :--- |
| `COPUR/EV_PNC_docs` | `github-actions`, `gomod` | Go `1.27` (`tools/go.mod`), 40-char Action SHAs |
| `COPUR/EV_PNC_infra` | `github-actions`, `gomod` | Go `1.27` (`go.mod`), 40-char Action SHAs |
| `COPUR/EV_PNC_infra-modules` | `github-actions`, `gomod` | Go `1.27` (`go.mod`, `go.sum`), reusable workflow 40-char Action SHAs |
| `COPUR/EV_PNC_simulator` | `github-actions`, `gomod`, `docker` | Go `1.27` (`go.mod`, `go.sum`), `@sha256` distroless/Go `Dockerfile` |
| `COPUR/EV_PNC_ocpi-model` | `github-actions`, `gomod`, `gradle` | Go `1.27` (`generated/go`), Java 25 LTS + `gradle.lockfile` + `distributionSha256Sum` |
| `COPUR/EV_PNC_ocpi-emsp` | `github-actions`, `gradle`, `docker` | Java 25 LTS, `@sha256` `Dockerfile`, `gradle.lockfile`, `distributionSha256Sum` |
| `COPUR/EV_PNC_hub-contracts` | `github-actions`, `gomod`, `gradle` | Go `1.27` / Java 25 LTS, `gradle.lockfile`, `distributionSha256Sum` |
| `COPUR/EV_PNC_hub-gateway` | `github-actions`, `gradle`, `docker` | Java 25 LTS, `@sha256` `Dockerfile`, `gradle.lockfile`, `distributionSha256Sum` |
| `COPUR/EV_PnC_Consent_contracts` | `github-actions`, `gradle` | Java 25 LTS, `gradle.lockfile`, `distributionSha256Sum`, `junit-bom >= 5.12.2` |
| `COPUR/EV_PnC_Consent_registry` | `github-actions`, `gradle`, `docker` | Java 25 LTS, `@sha256` `Dockerfile`, `gradle.lockfile`, `distributionSha256Sum` |
| `COPUR/EV_PnC_Consent_decision` | `github-actions`, `gradle`, `docker` | Java 25 LTS, `@sha256` `Dockerfile`, `gradle.lockfile`, `distributionSha256Sum` |
| `COPUR/EV_PnC_Consent_docs` | `github-actions`, `gomod` | Go `1.27` validator module, 40-char Action SHAs |
| `COPUR/EV_PnC_Consent_testkit` | `github-actions`, `gradle` | Java 25 LTS, `gradle.lockfile`, `distributionSha256Sum`, `junit-bom >= 5.12.2` |
| `COPUR/EV_PnC_Consent_infra` | `github-actions`, `gomod` | Go `1.27` infra validator, 40-char Action SHAs |
| `COPUR/EV_PNC_telemetry` | `github-actions`, `gomod`, `docker` | Go `1.27` (`go.mod`, `go.sum`), `@sha256` `Dockerfile` |
| `COPUR/EV_PNC_pilot-analytics` | `github-actions`, `gradle`, `docker` | Java 25 LTS, `@sha256` `Dockerfile`, `gradle.lockfile`, `distributionSha256Sum` |
| `COPUR/EV_PNC_planner` | `github-actions`, `gomod`, `docker` | Go `1.27` (`go.mod`, `go.sum`), `@sha256` `Dockerfile` |
| `COPUR/EV_PNC_payments` | `github-actions`, `gradle`, `docker` | Java 25 LTS, `@sha256` `Dockerfile`, `gradle.lockfile`, `distributionSha256Sum` |
| `COPUR/EV_PNC_invoicing` | `github-actions`, `gradle`, `docker` | Java 25 LTS, `@sha256` `Dockerfile`, `gradle.lockfile`, `distributionSha256Sum` |
| `COPUR/EV_PNC_loyalty` | `github-actions`, `gradle`, `docker` | Java 25 LTS, `@sha256` `Dockerfile`, `gradle.lockfile`, `distributionSha256Sum` |

---

## 3. Twelve-Factor Configuration (`orchestrator.config.evpnc_pin_hygiene_env`)

- `CHIEF_PIN_HYGIENE_ENABLED` (boolean, default `true`; `false` fails closed)
- `CHIEF_PIN_HYGIENE_CALLER_PR_EL_SIGNAL` (boolean, default `false` — holds caller `review.yml`/`auditor.yml` PR touches until Engineering Lead signal)
- `CHIEF_PIN_HYGIENE_JAVA_MAJOR` (integer, must be `25` LTS)
- `CHIEF_PIN_HYGIENE_GO_MINOR` (string, must be `1.27`)
- `CHIEF_PIN_HYGIENE_MIN_JUNIT_BOM` (semver, default `5.12.2`)
- `CHIEF_PIN_HYGIENE_WORKFLOW_ID` (7-segment workflow ID, default `/plt/dependency-pin-hygiene/platform-security-resilience/mvp-1/dependabot-and-lock-pins/v01/enforce-dependency-pins`)
