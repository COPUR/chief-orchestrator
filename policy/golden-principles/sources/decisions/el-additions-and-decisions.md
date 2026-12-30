# EL additions and owner decisions for the golden principles (ledger revision v5)
This record holds rule text that is not written in the owner's v4.0 files but is part of the golden principles by decision. The owner's v4.0 content is not changed.

## DEC-07 banking and BIAN additions to module 10-db-jpa
- `[BLOCKER][RULE-DB-09]` Ledger and balance updates: READ_COMMITTED with `@Version` (optimistic lock), or `PESSIMISTIC_WRITE` on hot accounts. Never read-modify-write in application memory.
- `[CRITICAL][RULE-DB-02]` Inquiries and reads: `@Transactional(readOnly = true)`. Checked business exceptions: name them in `rollbackFor`, otherwise Spring commits on checked exceptions.
- `[BLOCKER][RULE-DB-12]` Audit logs: `REQUIRES_NEW`, so the audit record is committed independently of the business transaction; test it.
- `[BLOCKER][RULE-DB-03]` Never make a synchronous REST/gRPC call to another domain inside an open transaction. Commit first, then call, or send through the outbox.
- `[BLOCKER][RULE-BIAN-01]` Each BIAN Service Domain owns its Control Record and its schema. No other domain reads or writes its tables; cross-domain references use business identifiers, never foreign keys into another domain's schema.
- `[BLOCKER][RULE-BIAN-02]` `@Transactional` only inside one Service Domain. Never XA or 2PC across domains.
- `[BLOCKER][RULE-BIAN-03]` Cross-domain work uses Transactional Outbox (domain change and outbox event in the same local transaction) and Sagas; every saga step is a local transaction and has an idempotent, tested compensating transaction.
- `[BLOCKER][RULE-BIAN-04]` Every command carries an idempotency key stored in the same transaction as the business change (unique constraint); a replay returns the original result. Control Record states Initiated, Booked, Settled, Reversed are modelled explicitly, and each state change is its own committed transaction.

## DEC-13 restored rule for module 10-db-jpa (owner, 25 Dec 2026 12:23 TSİ: restore as CRITICAL)
- `[CRITICAL][RULE-DB-13]` Zero-Downtime Migration (Expand & Contract): Rolling deployment sırasında çalışan eski pod'ları kıracak tek aşamalı `DROP COLUMN` veya `RENAME COLUMN` yapma. Büyük PostgreSQL tablolarında `CREATE INDEX CONCURRENTLY`, `NOT VALID` constraint ve DDL `lock_timeout` kullan.
Rule text is the earlier module line (old module 10-db-jpa, line 52, old id RULE-DB-11; v2.1 RULE-DB-11; v3 RULE-DB-10), kept verbatim apart from the id. Id check: v4.0 uses RULE-DB-01..08 only; RULE-DB-09 is taken by the DEC-07 banking locking rule and RULE-DB-12 by the DEC-07 audit rule, so RULE-DB-13 is the first free id.

## DEC-13 exclusion (owner, 25 Dec 2026 12:23 TSİ)
The earlier concurrent-update locking rule (old RULE-DB-09; module-local RULE-DB-07) is not restored: the owner's banking locking rule (DEC-07, RULE-DB-09) is sufficient.

## DEC-14 severity conflicts
Where a v4.0 module line and the v4.0 master table give different severities for the same rule, the stricter BLOCKER wins until the owner says otherwise: RULE-KAFKA-01, RULE-KAFKA-02, RULE-KAFKA-04 (module RULE-KAFKA-01..04 BLOCKER, table CRITICAL), RULE-SEC-04 (module RULE-SEC-02..04 BLOCKER, table CRITICAL), RULE-REDIS-02 (module RULE-REDIS-01..02 BLOCKER, table CRITICAL).

## DEC-15 owner rules delta (owner, 25 Dec 2026 19:03 TSI)
- Appended to `10-db-jpa.md`: `[BLOCKER][RULE-DB-14]` (source alias `RULE-MT-08`, RLS & composite tenant schema) and `Addendum to RULE-DB-07` (`BLOCKER`, PgBouncer transaction pooling).
- Appended to `40-security-oidc-k8s.md`: `[CRITICAL][RULE-SEC-10]` (`pgAudit`/ORM audit hooks) and `[BLOCKER][RULE-SEC-11]` (fail-closed tenant resolution).
- Excluded: `RULE-CONC-07` (held for owner decision per 12:23 TSI locking decision) and `RULE-CONC-08` (covered by `RULE-CONC-06` BLOCKER).
