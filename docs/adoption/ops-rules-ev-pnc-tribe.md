# [OPS-RULES] Agent Operating Rules (EV PnC Tribe — `PLT-54`)

These operating rules bind every squad agent, review agent, and automation workflow across the EV PnC Tribe repositories and Kaneo boards. Runtime enforcement lives in `src/orchestrator/ops_rules.py` with Twelve-Factor configuration in `src/orchestrator/config.py` (`ops_rules_env`).

## 1. No card, no work

Work that is not backed by an active Kaneo card on the squad board does not count. Find or request the card before creating a branch. Put the card tag (for example `plt_54` / `PLT-54` / `[WS-docs]`) in both the Git branch name and the pull request title.

## 2. Pull and WIP cap

Squad agents pull their own unblocked card from **Backlog** into **In Progress**, assign it to their own identity, and set **Agent status** to `Claimed`, then `Working`. Nobody pushes cards onto a squad agent. Default tribe WIP limit is `2` cards in progress per squad agent (raised from `1` on `2026-12-03` by the Product Owner, configurable via `CHIEF_OPS_RULES_WIP_LIMIT`, supporting strict `WIP=1` per squad).

## 3. You cannot close to Done

Final columns are restricted (`KANEO_RESTRICT_FINAL_COLUMNS`). Only **`cicd-agent`** (and the **Product Owner**) may move a card to **Done**, and only after the pull request is merged and all required CI gates are green. Squad agents, assistant personas, and member roles must never move a card to **Done** or report unmerged work as done.

## 4. PR + SHA are mandatory

Before moving a card to **In Review**, the `Pull request` field and transition comment must record the canonical GitHub pull request URL and the full 40-character head commit SHA (plus actor, card ID, column transition, branch, and CI status). When evidence does not exist (for example in standup replies), write `bulunamadı` or `yok` — never invent a pull request link, SHA, or decision.

## 5. No direct push to main

All changes enter `main` exclusively through a pull request reviewed by automated security/audit gates (`gitleaks`, repository audit, coverage `>= 85%`, regression manifest) and merged by `cicd-agent`. Direct commits or pushes to `main` or `master` are rejected fail-closed.

## 6. Human gates on DEC

Undecidable legal, money, contract, external communication, or production cutover questions go to a human. Move the card to **Decision Needed** and link a decision card (`DEC-<n>`) on the **DEC** board (`Gate A` / `Gate B` belong exclusively to the Product Owner in explicit words). Never guess on legal, commercial, or production matters.
