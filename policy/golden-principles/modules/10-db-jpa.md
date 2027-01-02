---
id: golden-10-db-jpa
description: Database transactions, Spring Data JPA, Hibernate open-in-view, Boundary
  DTO vs Read Projection, N+1 prevention, FastAPI SQLAlchemy sessions, Go database/sql,
  Rust SQLx, PgBouncer pooling, and zero-downtime SQL migrations.
paths:
- '**/*.java'
- '**/*.kt'
- '**/application*.yml'
- '**/application*.yaml'
- '**/application*.properties'
- '**/*.sql'
- '**/db/migration/**'
- '**/migrations/**'
- '**/alembic/**'
- '**/*repository*.*'
- '**/*repo*.*'
- '**/*dao*.*'
- '**/*entity*.*'
- '**/*model*.*'
- '**/pgbouncer/**'
always_apply: false
roles:
- chief
- business-architect
- drafter
- gate_a_checker
- gate_b_reviewer
- subagent_worker
severity:
  default: BLOCKER
  RULE-DB-01: BLOCKER
  RULE-DB-02: CRITICAL
  RULE-DB-03: BLOCKER
  RULE-DB-04: CRITICAL
  RULE-DB-05: BLOCKER
  RULE-DB-06: BLOCKER
  RULE-DB-07: BLOCKER
  RULE-DB-08: CRITICAL
  RULE-DB-09: BLOCKER
  RULE-DB-12: BLOCKER
  RULE-DB-13: CRITICAL
  RULE-DB-14: BLOCKER
  RULE-BIAN-01: BLOCKER
  RULE-BIAN-02: BLOCKER
  RULE-BIAN-03: BLOCKER
  RULE-BIAN-04: BLOCKER
---

description: v4.0 Database transactions, Spring JPA open-in-view, Boundary DTO vs Read Projection, CSV export safety, FastAPI sessions, Go sql.Rows, PgBouncer, and zero-downtime migrations. globs:
- "/*.java"
- "/*.kt"
- "/application*.yml"
- "/application*.yaml"
- "/application*.properties"
- "/*.sql"
- "/db/migration/"
- "/migrations/"
- "/alembic/"
- "/repository.*"
- "/entity.*"
- "/model.*"
- "/export.*" alwaysApply: false
# Database, DTO Isolation, Export & Pooling Rules (10-db-jpa v4.0)
- [BLOCKER][RULE-DB-01] Transaction Giriş Noktası: @Transactional yalnızca başka bir sınıftan çağrılan ilk public Service metoduna eklenir. Controller katmanına asla konulmaz; aynı sınıf içi (self-invocation) çağrılarda proxy çalışmadığı için kısmi yazımlar rollback olmaz.
- [CRITICAL][RULE-DB-02] Atomiklik & Rollback: Kısmi try/catch ile atomikliği bozma; rollback sınırında IOException gibi checked exception fırlatma (veya rollbackFor = Exception.class tanımla). Salt okunur sorgularda @Transactional(readOnly = true) kullan.
- [BLOCKER][RULE-DB-03] Harici Çağrı İzolasyonu: Açık transaction içinde e-posta, kargo (ShipmentClient), S3 veya harici HTTP/gRPC çağrısı yapma.
- [CRITICAL][RULE-DB-04] Outbox vs. AFTER_COMMIT: Süreç içi yan etkilerde @TransactionalEventListener(phase = AFTER_COMMIT), Kafka/RabbitMQ'ya gitmesi zorunlu kritik olaylarda Transactional Outbox Pattern kullan.
- [BLOCKER][RULE-DB-05] open-in-view=false, DTO İzolasyonu ve Projection:
- spring.jpa.open-in-view=false zorunludur (30 sn HikariCP timeout ve yüksek uygulama CPU yükünü önler).
- Harici HTTP/gRPC ve mesaj sınırlarında @Entity kabul etme veya dönme. Write yolunda immutable record DTO + allowlist, Read yolunda Entity+Mapper yerine doğrudan SQL/JPQL DTO Projection kullan.
- DTO'lar arasında çift yönlü (OrderDTO <-> OrderItemDTO) döngüsel referans kurma; aynı servis içi katmanlarda kopya LocalDTO üretme.
- [BLOCKER][RULE-DB-06] İstek Bazlı ORM Session (FastAPI): Yalnızca connection pool global olabilir; modül seviyesinde global DB session tanımlama (eşzamanlı istekler birbirini rollback eder). Depends(get_db) ile istek bazlı aç ve finally içinde kapat.
- [BLOCKER][RULE-DB-07] Go Cursor Kapatma, SQL LIMIT ve PgBouncer: Go'da 0 satır dönse bile çift taraflı port/RAM sızıntısını önlemek için defer rows.Close() ve rows.Err() zorunludur; bellekte kesmek yerine SQL LIMIT kullan. Çoklu pod/consumer autoscaling ve serverless önünde PgBouncer konumlandır (Kafka eklemek consumer sayısını artırdığı için tek başına DB bağlantı limitini çözmez).
- [CRITICAL][RULE-DB-08] Güvenli CSV Export, Timezone, Sayfalama ve Multi-Tenant Kısıtları: CSV/rapor exportlarında StringBuilder ile virgül birleştirme; güvenli CSV yazıcı + streaming/cursor okuma ve UTC/Instant sınırları kullan. Koleksiyon JOIN FETCH ile Pageable birleştirip tüm tabloyu RAM'e çekme (HHH90003004). Tek DB'li multi-tenant tablolarda UNIQUE(email) yerine UNIQUE(tenant_id, email) kompozit kısıtı kullan.

# Additions to module 10-db-jpa (DEC-07, the owner's banking rules, 22-23 Dec 2026)
Append to the neutral module 10-db-jpa.md. Canonical ids; module-local ids stay as aliases (DEC-05). Banking rules apply to banking repos and to any ledger/balance write.

## Banking transactions (Spring)
- `[BLOCKER][RULE-DB-09]` Ledger and balance updates: READ_COMMITTED with `@Version` (optimistic lock), or `PESSIMISTIC_WRITE` on hot accounts. Never read-modify-write in application memory.
- `[CRITICAL][RULE-DB-02]` Inquiries and reads: `@Transactional(readOnly = true)`. Checked business exceptions: name them in `rollbackFor`, otherwise Spring commits on checked exceptions.
- `[BLOCKER][RULE-DB-12]` Audit logs: `REQUIRES_NEW`, so the audit record is committed independently of the business transaction; test it.
- `[BLOCKER][RULE-DB-03]` Never make a synchronous REST/gRPC call to another domain inside an open transaction. Commit first, then call, or send through the outbox.

## BIAN domain boundaries
- `[BLOCKER][RULE-BIAN-01]` Each BIAN Service Domain owns its Control Record and its schema. No other domain reads or writes its tables; cross-domain references use business identifiers, never foreign keys into another domain's schema.
- `[BLOCKER][RULE-BIAN-02]` `@Transactional` only inside one Service Domain. Never XA or 2PC across domains.
- `[BLOCKER][RULE-BIAN-03]` Cross-domain work uses Transactional Outbox (domain change and outbox event in the same local transaction) and Sagas; every saga step is a local transaction and has an idempotent, tested compensating transaction.
- `[BLOCKER][RULE-BIAN-04]` Every command carries an idempotency key stored in the same transaction as the business change (unique constraint); a replay returns the original result. Control Record states Initiated, Booked, Settled, Reversed are modelled explicitly, and each state change is its own committed transaction.

## Restored rule (DEC-13, owner 25 Dec 2026 12:23 TSİ)
- `[CRITICAL][RULE-DB-13]` Zero-Downtime Migration (Expand & Contract): Rolling deployment sırasında çalışan eski pod'ları kıracak tek aşamalı `DROP COLUMN` veya `RENAME COLUMN` yapma. Büyük PostgreSQL tablolarında `CREATE INDEX CONCURRENTLY`, `NOT VALID` constraint ve DDL `lock_timeout` kullan.

## Additions (owner file, 25 Dec 2026 19:03 TSI)
- `[BLOCKER][RULE-DB-14]` (source alias `RULE-MT-08`) PostgreSQL Row-Level Security (RLS) & Composite Tenant Schema: Separate DDL migration owner role and DML runtime role with `NOSUPERUSER` and `NOBYPASSRLS`; every tenant table must `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY`; policy `USING` and `WITH CHECK` clauses must fail closed via `NULLIF(current_setting('app.current_tenant', true), '')::uuid`; never use string-built `SET LOCAL`, always use parameterized `SELECT set_config('app.current_tenant', $1, true)` inside an open transaction (including read-only transactions); keep explicit `WHERE tenant_id = $1` predicates for composite `(tenant_id, ...)` indexes; use composite `(tenant_id, id)` primary keys and composite foreign keys blocking cross-tenant references at schema level.

### Addendum to RULE-DB-07 (owner file, 25 Dec 2026 19:03 TSI)
- Behind PgBouncer in transaction pooling mode (`pool_mode = transaction`), keep tenant and session state strictly transaction-local; avoid session-level `SET`, `LISTEN`/`NOTIFY`, and session advisory locks; ensure prepared-statement compatibility via PgBouncer 1.21+ `max_prepared_statements` or JDBC `prepareThreshold=0`; enforce server TLS `verify-full`.
