# Daily Standup Rule and Weekday Card Template (`PLT-56`)

- **Card**: `PLT-56` (`rfkhn6a48mjzc39kmi3e8shw`)
- **Title**: `[STANDUP-TEMPLATE] Günlük standup kuralı ve şablonu (her iş günü)`
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-56` · `UC-PLT-50` / `PLT-FS-08` / `PLT-F88`
- **Workflow ID Pattern**: `/plt/daily-tribe-standup/program-docs-governance/mvp-1/standup-rule-template/v01/create-standup-from-template`
- **Enforcement Module**: `src/orchestrator/standup_template.py` (configured via `orchestrator.config.standup_template_env`)

---

## 1. Weekday Standup Rule (Contract)

Because Kaneo does not have a native recurring-card feature, daily tribe standups follow this explicit operating contract:

1. **Schedule & Ownership**: Every business day (Monday–Friday) at **09:00 (UTC+3)**, Kai (`po-assistant`) or `product-owner` opens one card titled `[STATUS-STANDUP YYYY-MM-DD]` on the **`PLT`** board with priority **`no-priority`**, copying the template text in Section 2.
2. **Per-Squad MCP 4-Line Reply**: Each squad agent posts a 4-line Turkish comment via its own MCP server (`kaneo-<squad>`) on its **active WIP card**. Squads with zero active WIP cards comment directly on the standup card.
3. **Human Decision Escalation**: Any blocker requiring human judgment moves to `Decision Needed` linked to a `DEC-<n>` card; `product-owner` makes the decision.
4. **Reply Collection & Digest**: Kai collects replies via `~/kaneo-pm-work/kaneo-read.sh replies <zaman>` and posts the summary comment onto the standup card.
5. **Previous Standup Card Stays Open**: Previous days' standup cards are **never auto-closed** (`Done` is restricted to `cicd-agent` and `product-owner`); after being read, they remain in place.
6. **Idempotency**: Creating a standup card for an already-created weekday `YYYY-MM-DD` is a no-op (`duplicate=true`, zero duplicate cards).

---

## 2. Copy-Paste Standup Card Template (Turkish)

```markdown
**Repository:** all

# Statü toplantısı (standup) — YYYY-MM-DD (09:00 UTC+3)

Yöneten: Kai (`po-assistant`), `product-owner` adına. Toplantı Kaneo üzerinden yapılır.
Her squad ajanı **kendi MCP sunucusuyla** (`kaneo-<squad>`) kendi WIP kartına 4 satırlık yorum yazar; WIP kartı olmayan squad bu standup kartına yorum yazar.

**Cevap formatı (4 satır, Türkçe):**
1. Tuttuğum kart:
2. Son standup'tan beri yaptığım (PR linki + 40 haneli SHA ya da "yok" / "bulunamadı"):
3. Sıradaki:
4. Engel:

**Kurallar (`[OPS-RULES]` / `PLT-56`):**
- Engel insan kararı gerektiriyorsa: kart `Decision Needed` + `DEC-<n>` kartı; karar yalnız `product-owner`'dadır.
- Kai cevapları `~/kaneo-pm-work/kaneo-read.sh replies <zaman>` ile toplar ve özetini bu standup kartına yorum olarak yazar.
- Önceki günün standup kartı kapatılmaz (`Done` yalnız `cicd-agent` / `product-owner`); okunduktan sonra olduğu yerde kalır.
```

---

## 3. Twelve-Factor Configuration (`orchestrator.config.standup_template_env`)

- `CHIEF_STANDUP_TEMPLATE_ENABLED` (boolean, default `true`; `false` fails closed)
- `CHIEF_STANDUP_TEMPLATE_BOARD` (Kaneo board prefix, default `PLT`)
- `CHIEF_STANDUP_TEMPLATE_TIME_UTC3` (`HH:MM`, default `09:00`)
- `CHIEF_STANDUP_TEMPLATE_PRIORITY` (must be `no-priority`, default `no-priority`)
- `CHIEF_STANDUP_TEMPLATE_WORKFLOW_ID` (7-segment workflow ID, default `/plt/daily-tribe-standup/program-docs-governance/mvp-1/standup-rule-template/v01/create-standup-from-template`)
