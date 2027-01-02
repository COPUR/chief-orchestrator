# EV PnC Tribe Status Standup Ceremony — `2026-12-25` (`PLT-167`)

- **Card**: `PLT-167` (`jv885cbfuu595ygetzbj9gma`)
- **Ceremony Date**: `2026-12-25` (Friday, weekday standup)
- **Facilitator**: Kai (PO assistant), on behalf of `owner` (PO)
- **Repository Scope**: `all` (EV PnC Tribe)
- **Governance Rules**: `[OPS-RULES]` (`docs/adoption/ops-rules-ev-pnc-tribe.md`) · `PLT-56` (`[STANDUP-TEMPLATE]`) · `PLT-128`
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-167`
- **Workflow ID Pattern**: `/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup`
- **Enforcement Module**: `src/orchestrator/daily_tribe_standup.py` (`orchestrator.config.daily_tribe_standup_env`)

---

## 1. 4-Line Squad Reply & WIP Card Routing Contract

Every owning agent posts a 4-line comment on its own active WIP card (`wip_card:<card_id>`); squads without an active WIP card post directly on `standup_card:PLT-167`:

1. **Tuttuğum kart** (Card held)
2. **Son standup'tan beri yaptığım** (PR link + head SHA, or `"yok"` / `"bulunamadı"` when no verifiable evidence exists)
3. **Sıradaki** (Next step)
4. **Engel** (Blocker)

---

## 2. `[OPS-RULES]` Enforcement & Idempotent Ceremony Recording

- **Evidence-only reporting**: When no PR link or commit SHA evidence exists, agents must record `"bulunamadı"` or `"yok"` and never fabricate decisions.
- **No self-Done transitions**: Squad agents must never move cards directly to `Done` (`STANDUP_SELF_DONE_FORBIDDEN`).
- **Per-squad MCP identity**: Every reply is validated against its own `kaneo-<squad>` identity (`STANDUP_MCP_IDENTITY_MISMATCH` fails closed).
- **Idempotent persistence**: `TribeStandupSessionStore` records the `2026-12-25` ceremony and routed replies atomically with `duplicate=True` on repeat submission.
