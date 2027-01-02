@PLT-131 @FS-ISAC-3 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-131 @UC-PLT-07 @PLT-FS-05 @PLT-F09 @kaneo-backlog
Feature: Patch SLAs ranked by CVSS, EPSS and CISA KEV (FS-ISAC #3)
  As the platform and security owner
  I want CVE scanner findings enriched with FIRST.org EPSS exploit-likelihood scores and the CISA Known Exploited Vulnerabilities (KEV) catalog and assigned compressed numeric patch SLAs
  So that actively exploited and high-likelihood vulnerabilities are remediated ahead of CVSS-only findings and achieve KPI kev_findings_patched_within_sla_pct >= 100.

  @happy @kev @epss @sla @kpi
  Scenario: A known-exploited vulnerability gets the shortest patch SLA and ranks ahead of CVSS-only findings
    Given a vulnerability is found by the CVE scanner and scored with CVSS and EPSS and checked against the CISA KEV list
    And the single config loader provides "patch_sla_prioritization_env" for "PLT-131" with compressed SLAs (KEV 48h, high-EPSS 72h, critical-CVSS 168h, high 336h, medium 720h, low 2160h) and workflow pattern "/plt/epss-kev-patch-sla/platform-security-resilience/mvp-1/patch-sla-prioritizer/v01/prioritize-patch-queue"
    When the patch queue is ranked across CISA KEV findings, high-EPSS findings, and higher-CVSS low-EPSS findings
    Then each finding gets a deterministic patch SLA and UTC due deadline based on CVSS, EPSS and KEV status
    And findings on the CISA KEV list receive the shortest 48h patch SLA and are ranked ahead of findings ranked by CVSS alone
    And high-EPSS non-KEV findings receive a compressed 72h patch SLA ahead of low-EPSS critical-CVSS findings
    And patching all CISA KEV findings within their 48h deadline achieves KPI "kev_findings_patched_within_sla_pct == 100.0" (>= 100)

  @negative @fail-closed
  Scenario: Malformed CVE identifiers, out-of-range CVSS or EPSS scores, inverted SLA tiers, disabled policy, KEV SLA breach, or tampered audit chain fails closed
    Given a "PatchSlaPrioritizer" with CISA KEV and EPSS validation rules enabled
    When an invalid CVE identifier, out-of-range CVSS (>10 or <0) or EPSS (>1 or <0), blank component, patch timestamp earlier than detection, inverted SLA config, disabled policy, overdue KEV finding, or tampered audit log is evaluated
    Then the operation fails closed with explicit violation codes, blocks KPI compliance when any KEV SLA is breached, and writes zero partial queue state

  @idempotency @cvedetector-bridge
  Scenario: Re-ingesting duplicate scanner or cvedetector findings and re-recording applied patches is idempotent
    Given CVE findings from static scanners and runtime "cvedetector" items have already been ingested, ranked, and patched
    When the same findings and patch completions are ingested and ranked a second time
    Then the ranked queue order, SLA deadlines, and KPI metrics remain unchanged with zero duplicate queue entries

  @documentation @anonymity
  Scenario: Canonical PLT-131 FS-ISAC #3 patch SLA prioritization dossier passes completeness and strict anonymity checks
    Given the canonical dossier "docs/adoption/plt-131-fs-isac-3-epss-kev-patch-sla.md"
    When "validate_patch_sla_markdown" checks FS-ISAC #3 traceability, CVSS + EPSS + CISA KEV ranking rules, compressed SLA tiers, KPI kev_findings_patched_within_sla_pct >= 100, workflow ID, and personal-identity hygiene
    Then validation succeeds with zero missing sections and zero personal identity leaks
