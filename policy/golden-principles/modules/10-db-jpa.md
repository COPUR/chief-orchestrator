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
severity: BLOCKER
---

# Database, Transaction, DTO Isolation & Migration Rules (`db-jpa`)

## 1. Spring Boot / JPA Transaction Yönetimi
- **`[BLOCKER][RULE-DB-01]` Transaction Giriş Noktası (Self-Invocation Yasağı):**
  - `@Transactional` anotasyonunu yalnızca başka bir Spring bean'i tarafından çağrılan **`public` ilk giriş metoduna** ekle.
  - Aynı sınıf içindeki `this.createOrder()` gibi iç çağrılarda Spring AOP proxy devreye girmez; hata fırlatılmaz ancak transaction açılmaz ve kısmi DB yazımları (ör. 3. üründe stok hatası alınsa bile ilk 2 ürünün stoğunun düşmesi) geri alınamaz.
- **`[CRITICAL][RULE-DB-02]` Salt Okunur Optimizasyonu:** Veri değiştirmeyen tüm sorgu ve projection metotlarında `@Transactional(readOnly = true)` kullan (Hibernate *dirty-checking* snapshot yükünü kaldırır ve read-replica yönlendirmesini destekler).
- **`[CRITICAL][RULE-DB-03]` Exception & Rollback Sözleşmesi:** Spring varsayılan olarak yalnızca `RuntimeException` ve `Error` durumlarında rollback yapar; `IOException` gibi *checked exception*'larda commit eder. Rollback beklenen sınırlar içinde checked exception fırlatma; domain `RuntimeException` hiyerarşisine sar veya açıkça `rollbackFor = Exception.class` tanımla.
- **`[BLOCKER][RULE-DB-04]` Harici Çağrı İzolasyonu:** Açık DB transaction'ı içinde harici HTTP/gRPC çağrısı, e-posta/SMS gönderimi, S3/dosya yüklemesi veya ağır PDF/kripto işlemi yapma; HikariCP havuzunu tüketir ve satır kilitlerini uzatır.
- **`[CRITICAL][RULE-DB-05]` Transaction Sonrası Event vs. Transactional Outbox:**
  - Süreç içi (*in-process*) ve kaybı tolere edilebilir yan etkilerde `@EventListener` yerine `@TransactionalEventListener(phase = TransactionPhase.AFTER_COMMIT)` kullan.
  - Kafka veya RabbitMQ'ya iletilmesi zorunlu kritik olaylarda (ödeme, sipariş, bakiye) aynı yerel DB transaction'ı içinde `outbox_events` tablosuna yazan **Transactional Outbox Pattern** (+ CDC/Debezium veya polling relay) uygula.

## 2. `open-in-view`, Sınır Bazlı DTO ve N+1 Koruması
- **`[BLOCKER][RULE-DB-06]` `open-in-view=false` ve Sınır Bazlı Veri İzolasyonu:**
  - Tüm profillerde `spring.jpa.open-in-view=false` ayarla (varsayılan `true` ayarı Jackson serileştirmesi bitene kadar DB bağlantısını tutarak `request timed out after 30000ms` havuz kilitlenmesine yol açar).
  - Harici süreç sınırlarında (HTTP Request/Response, gRPC, Kafka/RabbitMQ mesajları) persistence `@Entity` sınıflarını doğrudan kabul etme veya dönme.
  - **Write (Command) Yolu:** Immutable `record` Request DTO + Bean Validation + açık alan beyaz listesi (*OWASP API3 / Mass Assignment koruması*) kullan; `@Entity` yalnızca durum değişikliği için yüklenir.
  - **Read (Query) Yolu:** Salt okunur uçlarda tüm Entity grafiğini çekip MapStruct ile dönüştürmek yerine doğrudan SQL/JPQL **DTO Projection** (Java `record` constructor expression veya Spring Data Interface Projection) kullan.
  - **`LocalDTO` Yasağı ve Döngüsel Referans:** Aynı *bounded context* içindeki `Service <-> Domain` katmanları arasında birebir kopya `LocalDTO` üretme. Çift yönlü Entity veya DTO ilişkilerinde sonsuz serileştirme döngüsü oluşturma; kaçınılmaz iç serileştirmede `@JsonManagedReference` / `@JsonBackReference` ile derinliği sınırla.
- **`[CRITICAL][RULE-DB-07]` N+1, Bellek İçi Sayfalama ve Eşzamanlı Kilitler:**
  - İlişkisel okumalarda N+1 sorgusunu önlemek için DTO Projection, `@EntityGraph` veya `JOIN FETCH` kullan; ancak koleksiyon `JOIN FETCH` ile `Pageable` parametresini tek sorguda birleştirme (`HHH90003004` tüm tabloyu RAM'e çeker). Önce sayfalanmış ID listesini al, ardından `WHERE id IN (:ids)` ile detayları çek.
  - Stok, kupon ve bakiye düşümlerinde uygulama belleğinde okuma-hesaplama-yazma yapma; atomik `UPDATE ... WHERE stock >= :qty`, `@Version` (*Optimistic*), `SELECT ... FOR UPDATE [SKIP LOCKED]` (*Pessimistic*) veya finansal işlemlerde **append-only ledger** kullan.

## 3. FastAPI, Go, Rust / Axum, PgBouncer ve Migration
- **`[BLOCKER][RULE-DB-08]` İstek Bazlı Session (FastAPI / SQLAlchemy):** Yalnızca *Engine / Connection Pool* global olabilir. Modül seviyesinde global `Session` tanımlama (eşzamanlı istekler aynı transaction'ı paylaşır ve birbirini rollback eder). Her istekte `Depends(get_db)` ile izole session aç, hatada `rollback()`, `finally` içinde `close()` çağır; sınırda Pydantic v2 (`ConfigDict(from_attributes=True, extra="forbid")`) kullan.
- **`[BLOCKER][RULE-DB-09]` Cursor ve Bağlantı Güvenliği (Go & Rust/Axum):**
  - **Go:** `QueryContext` / `ExecContext` ile timeout'lu `context` geçir; hata kontrolü sonrası hemen **`defer rows.Close()`** ekle ve döngü sonunda **`rows.Err()`** doğrula. `sql.DB` havuz limitlerini (`SetMaxOpenConns`, `SetMaxIdleConns`, `SetConnMaxLifetime`, `SetConnMaxIdleTime`) açıkça ayarla.
  - **Rust / Axum:** `sqlx::PgPool` nesnesini Axum `State` ile paylaş, `acquire_timeout` tanımla ve derleme zamanı doğrulamalı parametreli `sqlx::query!` / `sqlx::query_as!` kullan.
- **`[CRITICAL][RULE-DB-10]` PgBouncer ve Serverless Bağlantı Havuzu:** Yüksek pod sayısına ölçeklenen servislerde veya Lambda/Cloud Run gibi serverless ortamlarda PostgreSQL önüne **PgBouncer** / RDS Proxy koy. *Transaction Pooling* modunda session bazlı komutlardan (`SET`, `LISTEN/NOTIFY`, session advisory lock) kaçın ve prepared statement çakışması için `prepareThreshold=0` veya PgBouncer 1.21+ `max_prepared_statements` yapılandır.
- **`[CRITICAL][RULE-DB-11]` Zero-Downtime Migration (Expand & Contract):** Rolling deployment sırasında çalışan eski pod'ları kıracak tek aşamalı `DROP COLUMN` veya `RENAME COLUMN` yapma. Büyük PostgreSQL tablolarında `CREATE INDEX CONCURRENTLY`, `NOT VALID` constraint ve DDL `lock_timeout` kullan.

## Doğrulama Kontrolü
- CI kapılarında ArchUnit (Controller Entity dönüşü), `golangci-lint` (`sqlclosecheck`, `rowserrcheck`) ve `sqlx prepare --check` kurallarının temiz geçtiğini doğrula.

# Additions to module 10-db-jpa (DEC-07, Ali's banking rules, 22-23 Dec 2026)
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
