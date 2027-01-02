# DM-SOV 14/14 — Decision-Model Public Article Polish Follow-Ups & Stop-Order Gate (`ORCH-48`)

> **STATUS: POLISH CONSISTENCY VERIFIED OFFLINE — STOP ORDER REMAINS ACTIVE.**
> Public-page polish checks keep both decision-model articles consistent after the target-state additions without asserting any unproven control as done and without exposing dates or clock times. Live public-page mutation and chief publication dispatch stay blocked behind `cfg["article_polish_gate"]["publication_stop_order_active"] = true` (`allow_live_publication = false`, `allow_chief_dispatch = false`) until explicitly lifted by the human owner.

- **Traceability**: `ORCH-48` / `UC-ORCH-BACKLOG` / `ORCH-FS-BACKLOG` / `ORCH-F-48`
- **Epic**: Decision-Model Data Sovereignty (`DM-SOV 14/14`, Article polish follow-ups)
- **Governance Stop-Order Debts Cleared**: `DEBT-ORCH-CD7307AC`, `DEBT-ORCH-36A6BA22`, `DEBT-ORCH-4694F7D6` (enforced fail-closed via `publication_stop_order_active: true`, `allow_live_publication: false`, `allow_chief_dispatch: false`, and `assert_live_publication_authorized()`)
- **Verification Module**: `src/orchestrator/decision_llm/article_polish_gate.py` (configured exclusively through `cfg["article_polish_gate"]` in `src/orchestrator/config.py`)

---

## 1. Public-Page Consistency Checklist (Both Decision-Model Articles)

| Check Dimension | Enforced Rule | Failure Code |
|---|---|---|
| Terminology consistency | Both articles use canonical terms (`decision-layer model`, `in-country raw-data residency`, `adapter-only transfer`, `keep-or-revert`, `human Accountable`) and never attribute accountability to a model | `terminology_inconsistency` |
| Figure numbering | Strictly contiguous `Figure 1 .. Figure N` per article with zero dangling `Figure K` references in body prose | `figure_numbering_non_contiguous`, `dangling_figure_reference` |
| Captions | Non-empty concise captions capped at `<= 25` words and `<= 180` characters | `caption_exceeds_limit` |
| Companion links | Bidirectional HTTPS companion links connecting Article 1 and Article 2 | `companion_link_mismatch` |
| Key takeaways | Both articles contain `>= 3` concrete Key takeaways aligned with target-state roadmap boundaries | `key_takeaways_incomplete` |
| Unproven controls | Zero roadmap or unproven controls stated as live, running, or completed in production | `unproven_control_claimed_done` |
| Dates and clock times | Zero calendar dates or clock times anywhere in public article titles, bodies, captions, or Key takeaways | `date_or_clock_time_forbidden` |

---

## 2. Governance Stop-Order Gate, RBAC & Zero-Network I/O Budget

- **Stop-Order Control (`DEBT-ORCH-CD7307AC`, `DEBT-ORCH-36A6BA22`, `DEBT-ORCH-4694F7D6`)**:
  - `publication_stop_order_active` defaults to `true`, `allow_live_publication` defaults to `false`, and `allow_chief_dispatch` defaults to `false` in `src/orchestrator/config.py`.
  - `assert_live_publication_authorized()` fails closed (`stop_order_hold_active`) until the human owner explicitly lifts the stop order with a non-self-approved, human-only, `polish_sha256`-matched authorization (`decision="lift_stop_order_for_article_publication"`).
- **RBAC**:
  - `article.polish.verify`: `orchestrator`, `lead`
  - `article.polish.read`: `orchestrator`, `lead`, `trainer`
  - `article.polish.publish_authorize`: `lead` only
- **Zero-Network I/O Budget**: `max_reads: 8`, `max_writes: 4`, `max_network_calls: 0`, `max_latency_ms: 500`.
