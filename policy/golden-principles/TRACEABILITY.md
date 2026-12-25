# TRACEABILITY (draft ledger, EL-141)
Status: EL DRAFT INPUT, revision v3. Planned status per source line; the chief turns it into the locked ledger in policy/golden-principles/ and regenerates TRACEABILITY.md from traceability.csv.
Requirements: Ali, 25 Dec 2026 11:53 TSİ: "Her bir dosyayi satiri bana hesap ver ajanlar bunları uygulayacak". Ali, 25 Dec 2026 12:05 TSİ: "Hayır birlestirme optimize ettim onu ben sen anlamamissindir" (DEC-11).

Canonical source of truth: the v4 master (files/production-backend-platform-ruleset-v4.md) plus the 5 .mdc modules. The consolidation across v2.1, v3 and v4 is Ali's own optimization; earlier versions are not separate requirements to merge, and v4 rule content is not changed, re-merged or re-worded. Only the documented corrections (DEC-01..DEC-08) change anything.

Grain: one row per physical source line. Columns: file, line_start, line_end, excerpt_sha256_16 (sha256 of the verbatim line, first 16 hex), excerpt, rule_id (canonical v4 id), severity, target, normative, status, note, canonical_ref (the v4 master line or canonical module line that holds the content).
Status values: implemented | consolidated-by-author (in v4) (canonical_ref points at the v4 line that holds it) | corrected (note points at a DECISION-LOG id) | deliberately-excluded (reason required) | non-normative (blank, heading, markup, metadata, prose, citation).
Targets: core skill / module skill / Gate A check / Gate B check / CI rule (tool + rule id) / journey test / generator.
Locked checks: every source line present; every normative line has rule_id, severity, target, status and canonical_ref; every mapped RULE-ID has at least one enforcement target; excerpt hashes match sources; consolidated-by-author rows point at an existing v4 line; corrected rows point at a DEC id.
Known limits: RULE-ID assignment for lines without an explicit id is keyword-based and must be reviewed by the BA/chief; statuses are planned, not verified.

| file | lines total | normative | implemented | consolidated-by-author (in v4) | corrected | deliberately-excluded | non-normative |
| --- | --- | --- | --- | --- | --- | --- | --- |
| files/production-backend-architect-ruleset-v2.1.md | 233 | 115 | 112 | 0 | 3 | 0 | 118 |
| files/production-backend-platform-ruleset-v3.md | 247 | 138 | 134 | 0 | 4 | 0 | 109 |
| files/production-backend-platform-ruleset-v4.md | 152 | 93 | 88 | 0 | 5 | 0 | 59 |
| files/v4-final-answer.md | 305 | 143 | 139 | 0 | 4 | 0 | 162 |
| files/v4-final-turn-answer.md | 158 | 96 | 9 | 79 | 8 | 0 | 62 |
| files/share2/production-backend-platform-ruleset-v4.md | 152 | 93 | 9 | 79 | 5 | 0 | 59 |
| mdc/00-core-governance.mdc | 18 | 10 | 9 | 0 | 1 | 0 | 8 |
| mdc/10-db-jpa.mdc | 55 | 44 | 44 | 0 | 0 | 0 | 11 |
| mdc/20-go-rust-async.mdc | 46 | 35 | 35 | 0 | 0 | 0 | 11 |
| mdc/30-kafka-rabbitmq-redis.mdc | 61 | 50 | 50 | 0 | 0 | 0 | 11 |
| mdc/40-security-oidc-k8s.mdc | 59 | 48 | 48 | 0 | 0 | 0 | 11 |
| mdc/sync-ai-rules.sh | 53 | 46 | 45 | 0 | 1 | 0 | 7 |
| **total** | 1539 | 911 | 722 | 158 | 31 | 0 | 628 |

Revision history: v1 first draft; v2 fixed a front-matter classification bug and marked embedded Java 21-27 scope lines corrected (DEC-02); v3 (DEC-11) relabelled the 158 merged-duplicate rows as consolidated-by-author (in v4), added canonical_ref, and made v4 master + modules canonical. Earlier versions kept in ../draft-v1/ and ../draft-v2/.
