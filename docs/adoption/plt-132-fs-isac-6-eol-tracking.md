# `[FS-ISAC #6]` End-of-Life Tracking for Runtimes, Frameworks, and Components (`PLT-132`)

- **Card**: `PLT-132` (`fbtgq4acvsdyghs40h23ngyy`)
- **Control**: `FS-ISAC #6` — *End-of-life: EOL tracking of runtimes, frameworks and components* (`FS-ISAC '12 Actions, Sequenced'`, action #6)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-132` · `UC-PLT-08` / `PLT-FS-05` / `PLT-F10`
- **Workflow ID Pattern**: `/plt/eol-tracking/platform-security-resilience/mvp-1/eol-tracker/v01/evaluate-component-eol`
- **KPI Target**: `components_with_known_eol_date_pct >= 100` (100% of inventoried runtimes, frameworks, and components matched to a published end-of-life date)
- **Enforcement Module**: `src/orchestrator/eol_tracker.py` (`orchestrator.config.eol_tracking_env`)

---

## 1. Published EOL Catalog Matching & Warning-Window Classification

`EolTracker` evaluates inventoried runtimes, frameworks, and third-party components (as well as manifest-derived inventory extracted from `Dockerfile`, `go.mod`, Gradle, `package.json`, and Python version files) against published EOL cycle catalogs:

| Status | Classification Rule | Flagged | Remediation Action |
|---|---|---|---|
| `PAST_EOL` | `eol_date < as_of_date` (`days_until_eol < 0`) | `True` | Flagged with published EOL date; opens a Kaneo card in the owning family project |
| `WARNING_WINDOW` | `0 <= days_until_eol <= warning_window_days` (default `90d`, `CHIEF_EOL_WARNING_WINDOW_DAYS`) | `True` | Flagged inside warning window with published EOL date; opens a proactive upgrade Kaneo card |
| `ACTIVE` | `days_until_eol > warning_window_days` | `False` | Recorded as compliant with known EOL date; no remediation card opened |
| `UNKNOWN_EOL` | Product or version cycle absent from published EOL catalog | Fail-closed | Blocks acceptance (`EOL_UNKNOWN_EOL_DATE`), fails KPI `components_with_known_eol_date_pct >= 100`, opens zero partial cards |

---

## 2. Fail-Closed Governance, Idempotent Kaneo Card Ledger & Hash-Chained Audit Log

- **Single-Loader Twelve-Factor Validation**: `orchestrator.config.eol_tracking_env` validates `CHIEF_EOL_TRACKING_ENABLED`, `CHIEF_EOL_WARNING_WINDOW_DAYS` (`1..730`), `CHIEF_EOL_KPI_MIN_KNOWN_PCT == 100.0`, `CHIEF_EOL_DEFAULT_KANEO_PROJECT`, `CHIEF_EOL_DRY_RUN`, and the 7-segment `CHIEF_EOL_WORKFLOW_ID`.
- **Idempotent Kaneo Card Creation**: Flagged components open a Kaneo card via `orchestrator.kaneo_assign.KaneoClient.create_task` keyed by `sha256(repo|category|product|cycle|eol_date)` in the persistent EOL card ledger so re-running the check never creates duplicate Kaneo cards.
- **SHA-256 Hash-Chained Audit Ledger**: Every opened/planned card and completed EOL check appends a secret-masked (`orchestrator.mask.mask`) hash-chained JSONL audit record verified by `verify_audit_chain()`.
