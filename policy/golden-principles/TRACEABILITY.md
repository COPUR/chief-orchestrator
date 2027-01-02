# TRACEABILITY (draft ledger, EL-141)
Status: EL DRAFT INPUT, revision v5 (DEC-12, DEC-13, DEC-14). Planned status per source line; the chief turns it into the locked ledger in the golden-principles policy folder and regenerates TRACEABILITY.md from traceability.csv.

Requirements: owner, 25 Dec 2026 11:53 TSİ: "Her bir dosyayi satiri bana hesap ver ajanlar bunları uygulayacak". Owner, 25 Dec 2026 12:05 TSİ: "Hayır birlestirme optimize ettim onu ben sen anlamamissindir" (DEC-11). Owner's newer v4.0 uploads, 25 Dec 2026 12:11-12:13 TSİ (DEC-12). Owner decisions on the two absent rules, 25 Dec 2026 12:23 TSİ (DEC-13).

Canonical source of truth (DEC-12): the owner's v4.0 files in the v4.0 sources folder: the v4.0 master and the v4.0 modules. The module text is the re-extraction from the .docx originals (one line per Word paragraph); for sync-ai-rules it is the sync-ai-rules v4 text, because that .docx lost shell text. The module .v4.txt files are extraction copies of the .docx. The owner's consolidation is his own optimization (DEC-11): v4.0 rule content is not changed, re-merged or re-worded. Only the documented corrections DEC-01..DEC-08 and the decisions DEC-13/DEC-14 change anything.

Superseded by the author: the older modular split from the 11:49 txt, the old sync script, the earlier v4 copies (v4 master, v4-final-answer, v4-final-turn-answer, share2 copy), v2.1, v3, and the 12:13 v3.1 modular-split answer. Their normative lines are labelled "superseded-by-author (v4.0 files 12:11)" and map through canonical_ref to the v4.0 line that holds them. Lines corrected by DEC-01..DEC-08 keep status "corrected" and still carry canonical_ref.

Earlier-version rules absent in v4.0, decided by the owner at 12:23 TSİ (DEC-13):
- Expand & Contract zero-downtime migration (earlier RULE-DB-11; v3 RULE-DB-10): restored into 10-db-jpa as CRITICAL with new id RULE-DB-13 (free: v4.0 uses RULE-DB-01..08; RULE-DB-09 and RULE-DB-12 are DEC-07 ids). 5 rows, status "restored (DEC-13)", canonical_ref to the restored-rule line of the decision record.
- Concurrent-update locking (earlier RULE-DB-09; module-local RULE-DB-07): not restored; the owner's banking locking rule (DEC-07) is sufficient. 4 rows, status "deliberately-excluded", note "excluded: covered by DEC-07 per owner 12:23".
- Pending rows (absent or awaiting a decision): 0.

Severity conflicts (DEC-14): where a v4.0 module line and the master table differ, the stricter BLOCKER wins until the owner says otherwise: RULE-KAFKA-01, RULE-KAFKA-02, RULE-KAFKA-04, RULE-SEC-04, RULE-REDIS-02. 49 ledger rows carry the DEC-14 note.

Grain: one row per physical source line, using universal newlines as Path.read_text does. The .v4.txt files start with a lone CR, which is a blank line 1. Each .docx is binary and has one row holding its sha256; its paragraph rows are ledgered from the re-extraction.
Columns: file, line_start, line_end, excerpt_sha256_16 (sha256 of the verbatim line, first 16 hex), excerpt, rule_id (v4.0 id; RULE-DB-13 for restored rows), severity, target, normative, status, note, canonical_ref, source_rule_id (id as written in an earlier module), decision_for_owner.
Status values: implemented | extraction copy of canonical v4.0 .docx | superseded-by-author (v4.0 files 12:11) | restored (DEC-13) | corrected (note names a DEC id) | deliberately-excluded (reason required) | non-normative.
Locked checks: every source line present; every normative line has rule_id, severity, target and status; every normative line has canonical_ref pointing at an existing line (a v4.0 line, or the decision record for restored and excluded rows); no row has status "present in earlier version, absent in v4.0 (the owner to decide)" and no row has decision_for_owner set; restored rows are RULE-DB-13 CRITICAL; excluded locking rows carry the DEC-07 exclusion note; DEC-14 rules are BLOCKER in every row; the decision log holds DEC-01..DEC-14; 10-db-jpa holds RULE-DB-13 as CRITICAL with Expand & Contract; every mapped RULE-ID has an enforcement target; excerpt hashes match; corrected rows name a DEC id.
Known limits: RULE-ID assignment for lines without an explicit id is keyword-based and must be reviewed by the BA/chief. Statuses are planned, not verified. The docx conversion already lost markdown markers and the glob "**" prefixes; see the re-extraction note in the v4.0 sources.

| file | lines total | normative | implemented | extraction copy of canonical v4.0 .docx | superseded-by-author (v4.0 files 12:11) | restored (DEC-13) | corrected | deliberately-excluded | non-normative |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| files/production-backend-architect-ruleset-v2.1.md | 233 | 115 | 0 | 0 | 109 | 2 | 3 | 1 | 118 |
| files/production-backend-platform-ruleset-v3.md | 247 | 138 | 0 | 0 | 132 | 1 | 4 | 1 | 109 |
| files/production-backend-platform-ruleset-v4.md | 152 | 93 | 0 | 0 | 88 | 0 | 5 | 0 | 59 |
| files/v4-final-answer.md | 305 | 143 | 0 | 0 | 139 | 0 | 4 | 0 | 162 |
| files/v4-final-turn-answer.md | 158 | 96 | 0 | 0 | 88 | 0 | 8 | 0 | 62 |
| files/share2/production-backend-platform-ruleset-v4.md | 152 | 93 | 0 | 0 | 88 | 0 | 5 | 0 | 59 |
| mdc/00-core-governance.mdc | 18 | 10 | 0 | 0 | 9 | 0 | 1 | 0 | 8 |
| mdc/10-db-jpa.mdc | 55 | 44 | 0 | 0 | 42 | 1 | 0 | 1 | 11 |
| mdc/20-go-rust-async.mdc | 46 | 35 | 0 | 0 | 35 | 0 | 0 | 0 | 11 |
| mdc/30-kafka-rabbitmq-redis.mdc | 61 | 50 | 0 | 0 | 50 | 0 | 0 | 0 | 11 |
| mdc/40-security-oidc-k8s.mdc | 59 | 48 | 0 | 0 | 48 | 0 | 0 | 0 | 11 |
| mdc/sync-ai-rules.sh | 53 | 46 | 0 | 0 | 45 | 0 | 1 | 0 | 7 |
| v4.0-owner-1211/t1175ua6.txt | 194 | 143 | 140 | 0 | 0 | 0 | 3 | 0 | 51 |
| v4.0-owner-1211/t1175ua7.txt | 338 | 247 | 0 | 0 | 240 | 1 | 5 | 1 | 91 |
| v4.0-owner-1211/00-core-governance.v4.txt | 12 | 7 | 0 | 6 | 0 | 0 | 1 | 0 | 5 |
| v4.0-owner-1211/10-db-jpa.v4.txt | 27 | 25 | 0 | 25 | 0 | 0 | 0 | 0 | 2 |
| v4.0-owner-1211/20-go-rust-async.v4.txt | 21 | 19 | 0 | 19 | 0 | 0 | 0 | 0 | 2 |
| v4.0-owner-1211/30-kafka-rabbitmq-redis.v4.txt | 21 | 19 | 0 | 19 | 0 | 0 | 0 | 0 | 2 |
| v4.0-owner-1211/40-security-oidc-k8s.v4.txt | 20 | 18 | 0 | 18 | 0 | 0 | 0 | 0 | 2 |
| v4.0-owner-1211/sync-ai-rules.v4.txt | 17 | 16 | 15 | 0 | 0 | 0 | 1 | 0 | 1 |
| v4.0-owner-1211/reextracted/00-core-governance.reextracted.md | 11 | 7 | 6 | 0 | 0 | 0 | 1 | 0 | 4 |
| v4.0-owner-1211/reextracted/10-db-jpa.reextracted.md | 26 | 25 | 25 | 0 | 0 | 0 | 0 | 0 | 1 |
| v4.0-owner-1211/reextracted/20-go-rust-async.reextracted.md | 20 | 19 | 19 | 0 | 0 | 0 | 0 | 0 | 1 |
| v4.0-owner-1211/reextracted/30-kafka-rabbitmq-redis.reextracted.md | 20 | 19 | 19 | 0 | 0 | 0 | 0 | 0 | 1 |
| v4.0-owner-1211/reextracted/40-security-oidc-k8s.reextracted.md | 19 | 18 | 18 | 0 | 0 | 0 | 0 | 0 | 1 |
| v4.0-owner-1211/reextracted/sync-ai-rules.reextracted.md | 16 | 16 | 0 | 15 | 0 | 0 | 1 | 0 | 0 |
| v4.0-owner-1211/00-core-governance.docx | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| v4.0-owner-1211/10-db-jpa.docx | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| v4.0-owner-1211/20-go-rust-async.docx | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| v4.0-owner-1211/30-kafka-rabbitmq-redis.docx | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| v4.0-owner-1211/40-security-oidc-k8s.docx | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| v4.0-owner-1211/sync-ai-rules.docx | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| **total** | 2307 | 1509 | 242 | 102 | 1113 | 5 | 43 | 4 | 798 |

Revision history: v1 first draft; v2 fixed a front-matter classification bug and marked embedded Java 21-27 scope lines corrected (DEC-02); v3 (DEC-11) relabelled the 158 merged-duplicate rows as consolidated-by-author (in v4), added canonical_ref, and made the earlier v4 master + modules canonical; v4 (DEC-12) makes the owner's 12:11-12:13 v4.0 files canonical, adds them as rows, labels earlier files superseded-by-author (v4.0 files 12:11), and flagged earlier-version content absent in v4.0 for the owner; v5 (DEC-13, DEC-14) maps the 5 migration rows to restored RULE-DB-13 CRITICAL, marks the 4 locking rows deliberately-excluded (covered by DEC-07 per owner 12:23), and sets the DEC-14 conflict rules to BLOCKER. Earlier revisions are kept in the draft-v1, draft-v2, draft-v3 (ledger v3) and draft-v4 (ledger v4) folders.

## DEC-15 Delta Ledger (`v4.0-owner-1211/owner-rules-20261225-1903.txt`, 457 lines)
- Source archived unchanged at `sources/v4.0-owner-1211/owner-rules-20261225-1903.txt` (`sha256 be12964ffd4291fae2fae76eea97ffd700d3ee05283a0e6f9973926e2f391b0c`).
- All 457 lines ledgered in `traceability.csv` with `delta_status` in `{covered, added, held-for-owner-decision}` while keeping `status` compatible with the PLT-171 locked journey.

## DEC-17..DEC-20 EL additions and owner-directed principle (31 Dec 2026, decided at the owner's request)
- Recorded in `sources/decisions/el-additions-20261231.md` and `sources/decisions/el-additions-and-decisions.md`; every line of the dated source file is ledgered in `traceability.csv`. Existing content remains unchanged.

| Decision | Date | Origin | Module | Rule | Severity | Enforcement target |
| --- | --- | --- | --- | --- | --- | --- |
| DEC-17 | 31 Dec 2026 | EL addition, decided at the owner's request | 00-core-governance | RULE-IDEM-01 | BLOCKER | core skill; Gate A check; Gate B check; CI rule (replay test for every new handler); journey test |
| DEC-18 | 31 Dec 2026 | EL addition, decided at the owner's request | 00-core-governance | RULE-AUTHZ-RES-01 | BLOCKER | core skill; Gate A check; Gate B check; CI rule (policy test matrix); journey test |
| DEC-19 | 31 Dec 2026 | EL addition, decided at the owner's request | 00-core-governance | RULE-EPOCH-01 | BLOCKER | core skill; Gate A check; Gate B check; CI rule (stale-epoch write test); journey test |
| DEC-20 | 31 Dec 2026 | Owner-directed golden principle | 00-core-governance | RULE-OPEN-01 | BLOCKER | core skill; Gate A check; Gate B check; CI rule (import or ArchUnit checks; conformance tests on at least two runtimes); journey test |
