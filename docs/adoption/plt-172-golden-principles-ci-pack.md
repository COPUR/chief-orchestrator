# Golden Principles CI Enforcement Pack (`PLT-172` / `PLT-F112`)

- **Card**: `PLT-172` (`xn12ulcl9uga1x21ptoak2hv`)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-172` · `UC-PLT-67` / `PLT-FS-18` / `PLT-F112`
- **Gherkin**: `features/backlog/plt_172.feature` · `tests/acceptance/features/plt/112_golden_principles_ci_pack.feature`
- **Workflow ID Pattern**: `/plt/golden-principles/production-ruleset-v4-governance/mvp-2/golden-principles-ci-pack/v01/run-archunit-rules`
- **Enforcement Module**: `src/orchestrator/golden_principles_ci_pack.py` (`orchestrator.config.golden_principles_ci_pack_env`)
- **Runner Policy**: Free, local-first CI only (`CHIEF_GP_CI_PACK_FREE_LOCAL_ONLY=true`; zero paid SaaS dependencies)

---

## 1. Reusable Enforcement Pack Artifacts (`policy/golden-principles/ci-pack/`)

| Tool | Pack Artifact | Canonical RULE-IDs | Scope |
|---|---|---|---|
| **ArchUnit** (Java 25 LTS / Spring) | `policy/golden-principles/ci-pack/archunit/GoldenPrinciplesArchTest.java` | `RULE-DB-05` (`@Entity` in controller), `RULE-DB-01` (`@Transactional` on controller / self-invocation), `RULE-DB-02` (`readOnly = true` on reads), `RULE-JAVA-01` (Java 25 LTS only, `DEC-02`) | Java 25 LTS / Spring repositories |
| **Semgrep OSS** | `policy/golden-principles/ci-pack/semgrep/golden-principles.yaml` | `RULE-DB-03`, `RULE-AUTH-01`, `RULE-SEC-01`, `RULE-DB-14` (validated against `policy/golden-principles/rules-index.yaml`) | Cross-language; findings emitted as `[SEVERITY][RULE-ID] file:line message` |
| **gitleaks OSS** | `policy/golden-principles/ci-pack/gitleaks/gitleaks-golden-principles.toml` | `RULE-SEC-01` (default secret detection + Authorization header, resetUrl token, and PAN/CVV log rules) | All repositories |
| **golangci-lint** | `policy/golden-principles/ci-pack/golangci/golangci-golden-principles.yml` | `sqlclosecheck`, `rowserrcheck` (`RULE-DB-07`) | **Go repositories only** (`go.mod` / `**/*.go`); never emitted for non-Go repos |

---

## 2. Deterministic Emission, Drift Detection & Fail-Closed Guarantees

- **Single-Loader Config**: `orchestrator.config.golden_principles_ci_pack_env` enforces `required_java_major == 25` (`DEC-02`) and `free_local_only == True`.
- **Canonical Index Integrity**: `validate_ci_pack_artifacts` rejects any Semgrep rule referencing a `RULE-ID` absent from `policy/golden-principles/rules-index.yaml`.
- **Deterministic Pack Emitter**: `emit_ci_pack` writes byte-identical configs per target repo and omits `.golangci.yml` on non-Go repos; `check_ci_pack_drift` fails closed on any manual drift.
