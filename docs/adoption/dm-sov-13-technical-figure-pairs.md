# DM-SOV 13/14 — Technical Figure As-Is / To-Be Pair Review & Numbering Gate (`ORCH-47`)

- **Traceability**: `ORCH-47` / `UC-ORCH-BACKLOG` / `ORCH-FS-BACKLOG` / `ORCH-F-47`
- **Epic**: Decision-Model Data Sovereignty (`DM-SOV 13/14`, diagram follow-ups for `as-is` / `to-be` technical figure pairs)
- **Implementation Module**: `src/orchestrator/decision_llm/technical_figure_pairs.py` (configured exclusively through `cfg["technical_figure_pairs"]` in `src/orchestrator/config.py`)
- **Default Governance Decision**: `retain_as_is_only` (`owner_approved_publication: false`) — preserves contiguous `1..6` `as-is` numbering across published technical articles while archiving the reviewed `to-be` drafts as `roadmap`-only until explicit owner approval triggers `publish_as_is_to_be_pairs`.

---

## 1. Reviewed Technical Figure Pairs (`Figure 2`, `Figure 5`, `Figure 6`)

All three drafted `to-be` technical figure pairs from the `articles/decision-model/v5/pairs/` batch have been reviewed against the `DM-SOV` evidence baseline (`ORCH-42`), federated target architecture (`ORCH-43` / `ORCH-44`), and in-country active-active replication check (`ORCH-45`):

| Baseline Slot | Current `As-Is` Figure | Drafted `To-Be` Pair (`roadmap`) | Renumbered Pair Slot (when applied) | Caption Length (`<= 250`) |
|---|---|---|---|---|
| `deployment` | **Figure 2 (As-Is)**: On-premise orchestrator and local inference runtime paired with ephemeral rented GPU training over pre-masked bundles. | **To-Be (Roadmap)**: Target deployment topology with in-country active-active pairs and zero cross-border raw data replication. | `Figure 2 (As-Is)` + `Figure 3 (To-Be, Roadmap)` | Verified `<= 250` chars |
| `training_pipeline` | **Figure 5 (As-Is)**: Single-partition SFT and DPO LoRA fine-tuning pipeline producing candidate adapter weights from masked transcripts. | **To-Be (Roadmap)**: Target training pipeline running in-country LoRA fine-tuning and signed-manifest federated adapter averaging. | `Figure 6 (As-Is)` + `Figure 7 (To-Be, Roadmap)` | Verified `<= 250` chars |
| `promotion_gates` | **Figure 6 (As-Is)**: Candidate adapters must beat the champion on the locked evaluation set without per-category regression before promotion. | **To-Be (Roadmap)**: Target promotion gate requiring both country-partition and group locked evaluations plus human Accountable sign-off. | `Figure 8 (As-Is)` + `Figure 9 (To-Be, Roadmap)` | Verified `<= 250` chars |

---

## 2. Publication Decision & Fail-Closed Invariants

1. **Default Baseline (`retain_as_is_only`)**:
   - Keeps published technical figures numbered `1..6` without renumbering churn across companion references.
   - Records all three drafted `to-be` pairs (`deployment`, `training_pipeline`, `promotion_gates`) as reviewed, deferred (`applied: false`, `deferral_reason: "avoid_figure_renumbering"`), and explicitly marked `roadmap`.
2. **Owner-Approved Pair Publication (`publish_as_is_to_be_pairs`)**:
   - Requires `owner_approved_publication: true` via single-loader configuration (`CHIEF_TECH_FIGURES_OWNER_APPROVED=true`); unapproved attempts fail closed (`owner_approval_required_to_apply_to_be`).
   - Deterministically interleaves each `to-be` pair immediately after its `as-is` counterpart and renumbers the full manifest contiguously `1..9` with zero gaps or duplicates (`inconsistent_figure_numbering`).
   - Enforces `1 <= len(caption) <= 250` (`max_caption_chars: 250`) both on raw inputs and on final numbered captions (`caption_exceeds_max_length`).
   - Enforces `lifecycle_state == "roadmap"`, `roadmap_badge_present == true`, and explicit `roadmap` caption labelling on every `to-be` figure (`to_be_figure_not_marked_roadmap`), while rejecting unproven live-production claims (`unproven_live_claim_on_roadmap_figure`).

---

## 3. Security, Tamper-Evident Audit Store & Zero-Network I/O Budget

- **Single-Loader Configuration**: `cfg["technical_figure_pairs"]` in `src/orchestrator/config.py` validates policy invariants and Twelve-Factor `CHIEF_TECH_FIGURES_*` overrides at load time.
- **RBAC**: `diagram.pairs.review` is restricted to authenticated `lead` and `orchestrator` roles; `diagram.pairs.read` permits `lead`, `orchestrator`, and `trainer` (`viewer`, `release-manager`, and anonymous callers fail closed).
- **Tamper-Evident Local Evidence & Audit Chain**: Decisions are persisted atomically under `var/decision-llm/technical-figure-pairs/<review_id>/figure_pairs_decision.json` with canonical SHA-256 verification and an append-only hash-chained JSONL trail in `var/decision-llm/technical-figure-pairs-audit.jsonl`.
- **Zero-Network I/O Budget**: `max_reads: 8`, `max_writes: 4`, `max_network_calls: 0`, `max_latency_ms: 500`.
