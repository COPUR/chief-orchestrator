# EV PnC Tribe Status Standup Record & Protocol — 2026-12-03 (`PLT-55`)

- **Card**: `PLT-55` (`fm9mogjrykbf0tb7gc69b6y4`)
- **Ceremony**: `[STATUS-STANDUP 2026-12-03] Squad statü toplantısı — cevaplar WIP kartlarına yorum olarak`
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-55` · `UC-PLT-50` / `PLT-FS-08` / `PLT-F63`
- **Workflow ID Pattern**: `/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup`
- **Facilitator**: Kai (`po-assistant`), on behalf of `product-owner` (owner)
- **Enforcement Module**: `src/orchestrator/tribe_standup.py` (configured via `orchestrator.config.tribe_standup_env`)

---

## 1. Standup Ceremony Contract (`[STATUS-STANDUP 2026-12-03]`)

1. **Dedicated Squad MCP Identity**: Every squad agent replies through its own Kaneo MCP server (`kaneo-<squad>`). Cross-squad MCP spoofing is rejected fail-closed (`STANDUP_MCP_IDENTITY_MISMATCH`).
2. **Comment Target Rule**:
   - Squads holding an active `In Progress` WIP card MUST post their 4-line reply as a comment on **their own WIP card**.
   - Squads with `0` active `In Progress` WIP cards (`PAY`, `INV` on `2026-12-03`) MUST post their 4-line reply on the **standup card (`PLT-55`)**.
3. **Mandatory 4-Line Turkish Format**:
   ```text
   1. Tuttuğum kart: <CARD-ID veya yok>
   2. Son standup'tan beri yaptığım: <GitHub PR URL + 40-char hex SHA | yok | bulunamadı>
   3. Sıradaki: <tek satır sonraki adım>
   4. Engel: <engel açıklaması + DEC-<n> referansı veya yok>
   ```
4. **Hard `[OPS-RULES]` Guardrails**:
   - Unverified work never counts as completed; if a commit SHA cannot be verified, write `bulunamadı` (never invent URLs or SHAs).
   - **No moving cards to `Done`** (`STANDUP_FORBIDS_DONE_TRANSITION`); only `cicd-agent` or `product-owner` may close cards after merged PR + green CI.
   - **No invented owner decisions**: blockers requiring human judgment route to `Decision Needed` linked to a `DEC-<n>` card (`STANDUP_HUMAN_DECISION_REQUIRES_DEC_CARD`).

---

## 2. Pre-Verified Squad Baseline (`2026-12-03 06:25 UTC+3`, since `2026-10-28`)

| Squad | Agent Role | Dedicated Kaneo MCP | Active WIP Card(s) | Reply Target | Pre-Verified Read-Only GitHub & Kaneo Baseline |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `CON` | `consent-agent` | `kaneo-consent` (`http://localhost:7102/mcp`) | `CON-3` (`In Progress`); `CON-2` (`Decision Needed`) | `CON-3` | Branch `feat/con-3-walking-skeleton` `@66e79f1` (2026-11-17), no open PR; registry `main` `@5d32cfd`, contracts `main` `@de3297d`; `CON-2` awaits `DEC-29`. |
| `NAV` | `navigation-agent` | `kaneo-navigation` (`http://localhost:7101/mcp`) | `NAV-2` (`In Progress`) | `NAV-2` | `yok` — `EV_PNC_mobile` repository does not exist on GitHub (404); repository creation decision rests with `product-owner`. |
| `PLT` | `platform-agent` | `kaneo-platform` (`http://localhost:7105/mcp`) | `PLT-7` (`In Progress`) | `PLT-7` | No open PR linked to `PLT-7` (`[WS-docs]`); `EV_PNC_docs` `main` `@1529ef3`; unrelated open PRs (`EV_PNC_docs#14` `@077a30b`, `EV_PNC_infra-modules#12` `@25b5168`) in `CHANGES_REQUESTED`. |
| `ROA` | `roaming-agent` | `kaneo-roaming` (`http://localhost:7103/mcp`) | `ROA-3` (`In Progress`) | `ROA-3` | No open PR; `EV_PNC_ocpi-model` `main` `@4877a05` (2026-12-02 direct commit without PR). |
| `SEC` | `security-agent` | `kaneo-security` (`http://localhost:7108/mcp`) | `SEC-2` (`In Progress`) | `SEC-2` | `bulunamadı` — no PR, commit, or file artifact found for `P0-04`. |
| `TEL` | `telemetry-agent` | `kaneo-telemetry` (`http://localhost:7104/mcp`) | `TEL-1` (`In Progress`) | `TEL-1` | No open PR; `EV_PNC_telemetry` `main` `@98e3770` (2026-12-02 direct commit without PR). |
| `PAY` | `payments-agent` | `kaneo-payments` (`http://localhost:7107/mcp`) | None (`12` Backlog, `0` `In Progress`) | `PLT-55` | `yok` — `EV_PNC_payments` `main` `@1194bd0`, `EV_PNC_planner` `main` `@a9d5b9b`; none linked to an active card. |
| `INV` | `invoicing-agent` | `kaneo-invoicing` (`http://localhost:7106/mcp`) | None (`INV-1`, `INV-2` in `Decision Needed`) | `PLT-55` | `yok` — `EV_PNC_invoicing` `main` `@b6bb6d1`, `EV_PNC_loyalty` `main` `@1ec7d58`; blocked on `DEC-2` (`[X-12]`) owner decision. |

---

## 3. Governance Notes for `product-owner` (Non-Decision Observation Record)

- **Workspace & Board Hygiene**: Duplicate boards were archived by `product-owner` decision on `2026-12-02`; workspaces remain intact.
- **Open `DEC` Gates**: `DEC-11` (`[G-02]`) remains open (`bulunamadı` noted for intermediate checkpoint); `DEC-12` (`[G-04]`) gate scheduled for `product-owner` review on `2026-12-07`; `DEC-29` (`[CON-2]`) and `DEC-2` (`[X-12]`) remain `Proposed`.
- **Kaneo System of Record**: Per `2026-12-03` `product-owner` directive, all squad agents track work and communicate exclusively through Kaneo cards.
- **Twelve-Factor Configuration** (`orchestrator.config.tribe_standup_env`):
  - `CHIEF_STANDUP_ENABLED` (boolean, default `true`; `false` fails closed)
  - `CHIEF_STANDUP_CARD_ID` (card key, default `PLT-55`)
  - `CHIEF_STANDUP_DATE` (`YYYY-MM-DD`, default `2026-12-03`)
  - `CHIEF_STANDUP_DEC_BOARD` (board prefix, default `DEC`)
  - `CHIEF_STANDUP_WORKFLOW_ID` (7-segment workflow ID, default `/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup`)
