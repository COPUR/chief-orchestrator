---
name: chief-status
description: Report chief session state (working, blocked, done) to Kaneo and Temporal from an agy-in-rex chief tab with TDD, BIAN, coverage >= 85%, and Gate A/B evidence.
---

# Chief Status Skill Template (`working` / `blocked` / `done`)

Use this skill inside every `chief-<family>` Rex session tab so phone inspection, Kaneo cards, and Temporal workflows stay synchronized.

## 1. State Transitions

1. **`working` (Claim & RED Phase)**
   - Claim the assigned card in isolated workspace `var/agy-workspaces/<FAMILY>/run-<id>`.
   - Post `START` comment with plan, COSMIC CFP / SP size, and target branch `feat/<card>-...`.
   - Author declarative Gherkin scenarios first, then failing unit/journey tests, and commit the **RED** commit before production code.

2. **`blocked` (Human Decision Needed)**
   - Stop immediately when an owner decision (such as `D1`–`D5`), external credential, or ambiguous policy is required.
   - Post `BLOCKED` comment with exact blocker, evidence, and numbered options (`A`, `B`) so the owner can approve from the phone over Telegram or Rex mobile.
   - Never guess on security, firewall, money, or production changes.

3. **`done` (PR Open -> `In Review`, Never Self-Merge)**
   - Verify all gates locally before opening the PR:
     - RED commit precedes GREEN commit; `0` tests deleted, skipped, or weakened.
     - Real test coverage **`>= 85%`** bundle-wide and per module.
     - For Java 25 Spring Boot + PostgreSQL slices (`Chatlon`): BIAN Service Domain single-domain `@Transactional(rollbackFor = ...)`, explicit Control Record states (`Initiated`, `Booked`, `Settled`, `Reversed`), `READ_COMMITTED` + `@Version`, `REQUIRES_NEW` audit, `readOnly = true` inquiries, Transactional Outbox + unique `idempotency_key`.
     - `gitleaks` scan over `origin/main..HEAD` reports `0` leaks and strict anonymity holds.
   - Open PR to `main` only (`0` merge, `0` approve, `0` deploy/restart) and post `DONE` comment with PR URL, head SHA, and test/coverage counts.
