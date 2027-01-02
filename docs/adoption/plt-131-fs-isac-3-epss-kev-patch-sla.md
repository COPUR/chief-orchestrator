# `[FS-ISAC #3]` Compress Patching: Patch SLAs with EPSS and CISA KEV Prioritization (`PLT-131`)

- **Card**: `PLT-131` (`dl0n2hri3qwvntl4q7oz35ct`)
- **Control**: `FS-ISAC #3` — *Compress patching: patch SLAs with EPSS and CISA KEV prioritization* (`FS-ISAC '12 Actions, Sequenced'`, action #3)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-131` · `UC-PLT-07` / `PLT-FS-05` / `PLT-F09`
- **Workflow ID Pattern**: `/plt/epss-kev-patch-sla/platform-security-resilience/mvp-1/patch-sla-prioritizer/v01/prioritize-patch-queue`
- **KPI Target**: `kev_findings_patched_within_sla_pct >= 100` (100% of CISA KEV findings remediated within their compressed patch SLA)
- **Enforcement Module**: `src/orchestrator/patch_sla_prioritizer.py` (`orchestrator.config.patch_sla_prioritization_env`)

---

## 1. Multi-Signal Patch SLA Tiers & Priority Ordering

Instead of ranking fixes solely by static CVSS severity, `PatchSlaPrioritizer` enriches CVE scanner and runtime `cvedetector` findings with the **CISA Known Exploited Vulnerabilities (KEV)** catalog and **FIRST.org EPSS** exploit-likelihood probabilities:

| Tier | Classification Rule | Default Patch SLA | Priority Guarantee |
|---|---|---|---|
| `P0_KEV` | Listed in CISA KEV catalog or flagged `kev=true` | `48h` (`CHIEF_PATCH_SLA_KEV_HOURS`) | Always ranked ahead of non-KEV findings, even those with higher CVSS |
| `P1_HIGH_EPSS` | Non-KEV with `EPSS >= 0.50` and `CVSS >= 7.0` (or `EPSS >= 0.75`) | `72h` (`CHIEF_PATCH_SLA_CRITICAL_EPSS_HOURS`) | Ranked ahead of low-EPSS critical-CVSS findings |
| `P2_CRITICAL_CVSS` | Non-KEV with `CVSS >= 9.0` and low EPSS | `168h` (`7d`, `CHIEF_PATCH_SLA_CRITICAL_CVSS_HOURS`) | Standard critical remediation window |
| `P3_HIGH` | `CVSS >= 7.0` or elevated `EPSS >= 0.10` | `336h` (`14d`, `CHIEF_PATCH_SLA_HIGH_HOURS`) | High-severity / elevated-likelihood window |
| `P4_MEDIUM` | `4.0 <= CVSS < 7.0` | `720h` (`30d`, `CHIEF_PATCH_SLA_MEDIUM_HOURS`) | Medium-severity window |
| `P5_LOW` | `CVSS < 4.0` | `2160h` (`90d`, `CHIEF_PATCH_SLA_LOW_HOURS`) | Low-severity maintenance window |

---

## 2. Fail-Closed Governance, Hash-Chained Audit Ledger & KPI Enforcement

- **Single-Loader Twelve-Factor Validation**: `orchestrator.config.patch_sla_prioritization_env` enforces monotonically non-decreasing SLA compression (`kev <= critical_epss <= critical_cvss <= high <= medium <= low`), valid EPSS probability thresholds, 7-segment workflow IDs, and `kpi_min_kev_pct == 100.0`.
- **Atomic Ingestion & Idempotency**: Invalid CVE IDs, out-of-range CVSS/EPSS scores, blank component identifiers, or invalid timestamps fail closed with zero partial queue state. Duplicate findings (including bridged `orchestrator.cvedetector` items) and duplicate patch completions are deduplicated idempotently.
- **SHA-256 Hash-Chained Audit Log & KPI Gate**: Every ingestion and patch completion appends a secret-masked (`orchestrator.mask.mask`) hash-chained JSONL audit entry verified by `verify_audit_chain()`, while `evaluate_patch_sla_kpis` enforces `kev_findings_patched_within_sla_pct >= 100`.
