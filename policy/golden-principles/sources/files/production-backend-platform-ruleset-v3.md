## Production Backend & Platform Architect Ruleset (v3.0 - CMMI 4)

```
---
name: production-backend-platform-architect
description: Spring Boot, Go, FastAPI, Rust (Axum), Apache Kafka (4.x/KRaft), RabbitMQ, Redis (Streams/Cache), PostgreSQL, Keycloak/OAuth2/OIDC, OpenTelemetry, Kubernetes ve AI Ajan Yönetişimi için CMMI Seviye 4 uyumlu production-grade mühendislik kuralları seti.
version: 3.0
maturity_alignment: CMMI-DEV Level 4 (Quantitatively Managed)
enforcement: strict
sources_consolidated: 13
---
```

# Production Backend, Distributed Systems & Platform Security Ruleset (v3.0)

Bu kurallar seti; 13 teknik kaynaktan damıtılan gerçek üretim vakalarını, güncel mühendislik literatürünü (OWASP, RFC 9700, Martin Fowler, Vlad Mihalcea) ve **CMMI Seviye 4** nicel kalite yönetim standartlarını tek bir operasyonel standartta birleştirir.

> **Not (Teknik Düzeltmeler):** Tarayıcı tabanlı OAuth2 güvenliği için güncel **IETF RFC 9700** (OAuth 2.0 Security Best Current Practice) ve **BFF (Backend-for-Frontend)** standardı esas alınmıştır. Çoklu pod (*horizontal scaling*) ortamlarında oturum düşmesini önlemek için token'lar tek pod belleği yerine **şifreli dağıtık session store** (ör. Redis + TLS) üzerinde saklanır.

## 0. Uygulama ve Öncelik Seviyeleri (Severity Policy)

Kod üretirken, mimari tasarlarken veya Pull Request (PR) incelerken her ihlali aşağıdaki seviyeye göre sınıflandır:

- **`[BLOCKER]`**: Güvenlik açığı, veri kaybı, *race condition*, bağlantı sızıntısı veya canlı sistemi çökertecek hata. Çözülmeden merge edilemez.
- **`[CRITICAL]`**: Ölçeklenebilirlik, performans dar boğazı, dağıtık tutarlılık veya veri kaybı riski. Yazılı bir **ADR (*Architecture Decision Record*)** olmadan istisna yapılamaz.
- **`[STANDARD]`**: Bakım kolaylığı, *over-engineering* önleme, okunabilirlik ve modern dil/framework ergonomisi.

## 1. Veritabanı, Transaction, Veri İzolasyonu ve Migration Kuralları

### 1.1 Sınır Bazlı Veri İzolasyonu ve DTO Stratejisi (CMMI 4 Uyumlu)

DTO kullanımı bir tasarım dogması değil; **OWASP API3:2023 (BOPLA)** güvenliğini, **sözleşme kararlılığını (*Breaking Change Rate*)** ve **ORM performans varyansını** istatistiksel sınırlar içinde tutan mimari bir kontroldür. İlke nettir: **"Dış sınırda zorunlu, okuma katmanında projeksiyon, iç katmanda gereksiz."**

- **`[BLOCKER]` `RULE-DB-05A` Süreç ve Güvenlik Sınırlarında İzolasyon:**

  - `spring.jpa.open-in-view=false` olarak ayarla (aksi halde Controller serileştirmesi sırasında DB bağlantısı 30 sn timeout'a kadar açık kalır ve pool tükenir).
  - Harici süreç sınırlarında (Public/Partner HTTP API, gRPC, RabbitMQ/Kafka event sözleşmeleri) persistence `@Entity` sınıflarını asla doğrudan request/response gövdesi veya mesaj payload'ı olarak kabul etme ya da dönme.
  - Tüm **Write (Command)** girişlerinde immutable `record`/struct tabanlı Request DTO, açık alan beyaz listesi (*allowlist*) ve sınır doğrulaması (Bean Validation / Pydantic / validator) zorunludur (*Mass Assignment* koruması).
- **`[CRITICAL]` `RULE-DB-05B` Command vs. Query Ayrımı ve DTO Projection:**

  - **Write (Command) Yolu:** `@Entity` yalnızca durum değişikliği (*state mutation*) yapılacaksa ORM *persistence context*'e yüklenir.
  - **Read (Query) Yolu:** Salt okunur (*read-only*) uçlarda tüm Entity grafiğini çekip bellekte MapStruct ile DTO'ya dönüştürme. Doğrudan SQL/JPQL seviyesinde **DTO Projection** (Java `record`, Spring Data Projection, jOOQ) kullan.
- **`[STANDARD]` `RULE-DB-05C` `LocalDTO` Yasağı ve Kontrollü İstisna (CMMI Tailoring):**

  - Aynı *bounded context* içindeki `Service ↔ Domain` geçişlerinde birebir kopya DTO ve mapper zinciri (*LocalDTO*) üretme.
  - Çift yönlü Entity ilişkilerinde (`@OneToMany`/`@ManyToOne`) döngüsel serileştirme riskini Entity'yi serileştiriciden izole ederek önle.
  - Tek tüketicili, dahili ve düşük riskli CRUD/Backoffice servislerinde dış sınır DTO kuralından esneme yalnızca yazılı **ADR** ve sıfır PII/yetki alanı kanıtıyla onaylanabilir.

### 1.2 Spring Boot / JPA Transaction ve Sorgu Kuralları

- **`[BLOCKER]` `RULE-DB-01` Transaction Giriş Noktası:** `@Transactional` anotasyonunu yalnızca başka bir sınıftan çağrılan **ilk giriş metoduna** ekle. Aynı sınıf içi çağrılarda (*self-invocation*) Spring proxy devreye girmez ve transaction sessizce yok sayılır (kısmi stok düşümü / kirli veri riski).
- **`[CRITICAL]` `RULE-DB-02` Exception & Rollback:** Rollback beklenen sınırlar içinde `IOException` gibi *checked exception* fırlatma ya da açıkça `rollbackFor = Exception.class` tanımla. Salt okunur metotlarda `@Transactional(readOnly = true)` kullan.
- **`[BLOCKER]` `RULE-DB-03` Harici Çağrı İzolasyonu:** Transaction bloğu içinde e-posta gönderimi, harici HTTP/gRPC isteği veya uzun dosya işleme yapma; DB connection pool'u kilitler.
- **`[CRITICAL]` `RULE-DB-04` Transaction Sonrası Event vs. Transactional Outbox:**

  - Süreç içi ve kaybı tolere edilebilir yan etkilerde `@EventListener` yerine `@TransactionalEventListener(phase = TransactionPhase.AFTER_COMMIT)` kullan.
  - Kafka/RabbitMQ'ya yayınlanması zorunlu kritik domain olaylarında **Transactional Outbox Pattern** (+ CDC/Debezium veya polling publisher) uygula.
- **`[CRITICAL]` `RULE-DB-08` N+1 ve Bellek İçi Sayfalama Koruması:** İlişkisel sorgularda DTO Projection, `@EntityGraph` veya `JOIN FETCH` kullan. `JOIN FETCH` + sayfalama kaynaklı bellek içi sayfalama (`HHH90003004`) tuzağına düşme; önce ID'leri sayfala, sonra detayları çek.

### 1.3 Python / FastAPI & Go Veritabanı Kuralları

- **`[BLOCKER]` `RULE-DB-06` İstek Bazlı Session (FastAPI/ORM):** Yalnızca *connection pool* uygulama genelinde global olabilir. DB `session` nesnesini asla modül bazında global tanımlama (eşzamanlı istekler birbirinin transaction'ını rollback eder). Her istekte `Depends` ile izole session aç ve kapat; sınırda ayrı Pydantic şeması kullan.
- **`[BLOCKER]` `RULE-DB-07` Connection Sızıntısı ve Pooling (Go & Autoscaling):**

  - Go'da açılan tüm `sql.Rows` nesnelerini mutlaka `defer rows.Close()` ile kapat ve döngü sonunda `rows.Err()` kontrolünü yap. Tüm DB çağrılarına `context.Context` geçir. CI'da `go vet` ve `golangci-lint` (`sqlclosecheck`, `rowserrcheck`) zorunludur.
  - Çoklu pod'a ölçeklenen veya serverless (AWS Lambda) mimarilerde PostgreSQL önüne **PgBouncer** veya yönetilen proxy konumlandır.

### 1.4 Veri Tutarlılığı ve Zero-Downtime Migration

- **`[BLOCKER]` `RULE-DB-09` Race Condition ve Kilit Yönetimi:** Stok, bakiye veya rezervasyon güncellemelerinde **Optimistic Locking** (`@Version`), **Pessimistic Locking** (`SELECT ... FOR UPDATE [SKIP LOCKED]`) veya **append-only ledger** yaklaşımı kullan.
- **`[CRITICAL]` `RULE-DB-10` Expand & Contract Migration:** Şema değişikliklerini (Flyway/Liquibase/Goose) rolling deployment ile geriye dönük uyumlu yönet; PostgreSQL'de `CREATE INDEX CONCURRENTLY` ve `NOT VALID` constraint kullan.

## 2. Eşzamanlılık, Asenkron Programlama ve Dayanıklılık (Resilience)

- **`[BLOCKER]` `RULE-CONC-01` Thread-Safe Veri Yapıları ve Go Race Koruması:**

  - **Spring:** Varsayılan `singleton` bean'lerde mutable state tutma; zorunluysa `ConcurrentHashMap`/atomik yapılar, çoklu replikada merkezi **Redis** kullan.
  - **Go:** HTTP handler/middleware'ler her istekte ayrı goroutine açtığı için standart `map` üzerinde eşzamanlı okuma/yazma yapma (`panic handler`'ın yakalayamadığı `fatal error` ile pod'u anında çökertir). `sync.Mutex`/`sync.RWMutex`, `sync.Map` veya `atomic` kullan. CI'da `go test -race ./...` ve `go vet` zorunludur.
  - **Go Error Handling:** Özel error tiplerinde (*typed nil* / `ValidationError`) interface karşılaştırmalarına dikkat et; hata dönüşlerini açıkça test et.
- **`[BLOCKER]` `RULE-CONC-02` Zorunlu HTTP Client Timeout ve Resilience:**

  - Go'nun varsayılan (`timeout=0`) HTTP client'ını (`http.Get` vb.) kullanma; açık `Timeout` ata ve `context.WithTimeout` geçir (aksi halde on binlerce goroutine birikerek CPU'yu *context switch* ile tüketir).
  - Geçici hatalarda (`502/503/504`) yalnızca idempotent işlemler için **Exponential Backoff + Full Jitter** retry, harici bağımlılıklarda **Circuit Breaker** ve **Bulkhead** uygula.
- **`[BLOCKER]` `RULE-CONC-03` Event Loop Bloklamama (FastAPI):** `async def` endpoint'ler içinde `await` olmadan senkron/bloklayıcı I/O (`requests`, `psycopg2`, `time.sleep`) çağırma; event loop kilitlenir ve health-check yanıt veremez (`context deadline exceeded`). Asenkron sürücü (`httpx`, `asyncpg`) kullan veya endpoint'i normal `def` yap.
- **`[CRITICAL]` `RULE-CONC-04` Graceful Shutdown ve Arka Plan İşleri:** Kubernetes pod restart'ında `SIGTERM` sonrası yeni trafiği kesip `terminationGracePeriodSeconds` içinde mevcut işleri tamamla. `SIGKILL` ile kaybolmaması gereken arka plan işlerini framework içi `BackgroundTasks` yerine kalıcı bir **mesaj kuyruğuna** devret.
- **`[CRITICAL]` `RULE-CONC-05` Dağıtık Zamanlanmış Görevler:** Çoklu replikada `@Scheduled` çakışmasını önlemek için **ShedLock** veya Kubernetes `CronJob` (`concurrencyPolicy: Forbid`) kullan; sessiz hatalara karşı monitoring ve *dead-man's switch* alarmı ekle.

## 3. Dağıtık Mimari, Mesajlaşma (RabbitMQ, Kafka) ve Redis

### 3.1 Trafik Yönetimi, Rate Limiting ve Ölçeklenebilirlik

- **`[CRITICAL]` `RULE-DIST-01` Merkezi ve Atomik Rate Limiting:** Çoklu replika tutarlılığı için rate limiter sayaçlarını TTL'li merkezi **Redis** anahtarlarında (`userID + endpoint` veya güvenilir proxy arkasından `X-Forwarded-For`) **atomik Lua script** ile tut. Limit aşımında `429 Too Many Requests` ve `Retry-After` dön. Load Balancer katmanına doğrudan veritabanı bağlama.
- **`[CRITICAL]` `RULE-DIST-02` Yüksek Trafik Tamponlama, CDN ve Asenkron İşleme:**

  - Yoğun okuma yükü oluşturan statik/medya verilerini CDN'de cache'le; anlık güncellemeleri WebSocket veya SSE ile ilet.
  - Maliyetli yazma işlemlerini (ör. fotoğraf işleme) mesaj kuyruğu ve bağımsız worker havuzlarıyla asenkronlaştır.
  - Sıcak cache anahtarlarında *Cache Stampede* koruması (*singleflight* / kilit) uygula.

### 3.2 RabbitMQ Standartları

- **`[BLOCKER]` `RULE-DIST-03` Exchange, Teslimat Garantisi ve Quorum Queue:**

  - Producer'lar doğrudan kuyruğa değil her zaman bir **Exchange**'e yayın yapmalıdır (*Work Queue*, *Fanout*, *Direct*, *Topic*).
  - **Publisher Confirms**, `mandatory=true`, consumer tarafında **Manual ACK (`autoAck=false`)** ve sınırlı **`prefetch_count` (QoS)** kullan.
  - Kuyrukları `durable`, `TTL`, `x-max-length` ve **DLX (Dead Letter Exchange)** ile yapılandır; yüksek erişilebilirlik için **Quorum Queue** kullan.
- **`[BLOCKER]` `RULE-DIST-04` Priority İzolasyonu, Fallback ve Idempotency:**

  - Toplu pazarlama mesajlarının kritik işlem bildirimlerini (OTP, ödeme onayı) ezmesini önlemek için **Priority Queue** veya izole kuyruklar (bulkhead) kullan; SMS/bildirim sağlayıcı kesintilerine karşı çoklu sağlayıcı *fallback* kur.
  - *At-least-once* teslimat nedeniyle tüm consumer'ları, ödeme/iade uçlarını ve webhook'ları **idempotent** tasarla; webhook'larda **HMAC imza** ve *replay* penceresi doğrula.

### 3.3 Apache Kafka (4.x / KRaft) Standartları

- **`[CRITICAL]` `RULE-KAFKA-01` Modern Kurulum (KRaft & Strimzi):** Kafka 4+ Kubernetes kurulumlarında ZooKeeper yerine **KRaft** ve **Strimzi** operatörünü kullan; topic'leri deklaratif YAML (`KafkaTopic` CRD) ile yönet.
- **`[CRITICAL]` `RULE-KAFKA-02` Sıralama ve Kesintisiz Rebalance:** Mesaj sırasının kritik olduğu akışlarda tutarlı **partition key** (ör. `userId`, `orderId`) kullan. Consumer group rebalance sırasında tüm tüketimin durmasını önlemek için **Cooperative Sticky** stratejisini etkinleştir.
- **`[BLOCKER]` `RULE-KAFKA-03` Dayanıklılık ve Çift Taraflı Idempotency:** Topic replikasyonunda `min.insync.replicas >= 2` (ISR koruması) ve *idempotent producer* kullan. Consumer tarafında *at-least-once* teslimata karşı işlenen mesaj ID'sini veritabanında benzersiz anahtarla (*Inbox Pattern*) saklayarak **idempotency** sağla.
- **`[CRITICAL]` `RULE-KAFKA-04` Manuel Offset Commit, Retry Topic ve DLQ:** `enable-auto-commit=false` ve `ack-mode=manual_immediate` kullan. Parse edilemeyen veya kalıcı hata veren mesajların partition'ı bloklamasını (*head-of-line blocking*) önlemek için `@RetryableTopic` (sınırlı deneme + backoff) ve `@DltHandler` ile hatalı mesajları header bilgileriyle **DLQ**'ya aktar ve alarm üret.

### 3.4 Redis (Streams ve Cache) Standartları

- **`[BLOCKER]` `RULE-REDIS-01` Kalıcı Mesajlaşmada Redis Streams:** Mesaj kaybı kabul edilemeyen akışlarda (ör. ödeme webhook'ları) dinleyici kapalıyken mesaj kaybeden `PUBLISH`/`SUBSCRIBE` yerine **Redis Streams** kullan:

  - `XADD` ile ekle ve bellek taşmasını önlemek için `MAXLEN ~` sınırı koy.
  - Bağımsız servisler için ayrı **Consumer Group** (`XREADGROUP` + `XACK`) kullan.
  - Çöken worker'ların `XPENDING` listesinde kalan mesajlarını kurtarmak için periyodik **`XAUTOCLAIM`** çalıştır ve consumer'ları **idempotent** tasarla.
- **`[CRITICAL]` `RULE-REDIS-02` Redis Cache Disiplini:**

  - Her cache anahtarına mutlaka **TTL** (`SETEX` / `EXPIRE`) ver; sonsuz ömürlü cache anahtarı bırakma.
  - Çok alanlı nesnelerde **Hash** (`HSET`/`HGETALL`) kullan; anahtar çakışmasını önlemek için namespace standardı (`service:entity:id`) uygula.
  - Veri güncellendiğinde **Cache Invalidation** stratejisini (silme veya güncelleme) zorunlu tut.

## 4. Güvenlik, IAM (Keycloak/OAuth2/OIDC) ve Platform Güvenliği

### 4.1 IAM, OAuth2 / OIDC ve Token Mimarisi

- **`[BLOCKER]` `RULE-AUTH-01` Sıfırdan Auth Yazmama ve JWKS Doğrulaması:** Kimlik doğrulama, token yenileme ve *social login* akışlarını sıfırdan yazmak yerine **Keycloak** gibi *battle-tested* bir IAM kullan. API katmanında (Spring, Go, Rust/Axum, FastAPI) IAM'den çekilen **JWKS** anahtarlarıyla JWT'nin `iss`, `aud`, `exp`, `nbf`, `sub`, `alg` ve rol (`realm_access`) claim'lerini doğrula; JWKS rotasyonunu destekle.
- **`[BLOCKER]` `RULE-SEC-02` BFF ve Sunucu Taraflı Token Mimarisi (RFC 9700):** Tarayıcı tabanlı uygulamalarda (SPA) `access_token` ve `refresh_token` bilgilerini asla `localStorage` veya `sessionStorage` içinde tutma. **BFF (Backend-for-Frontend)** paterniyle token'ları sunucu tarafında **şifreli dağıtık session store** (Redis + TLS) üzerinde sakla. Authorization Code Flow'u her zaman **PKCE (`S256`)** ve **OIDC** ile kullan.
- **`[BLOCKER]` `RULE-SEC-03` Cookie, CSRF, CORS ve HTTP Durum Kodları:**

  - Session cookie'lerini (`__Host-` önekiyle) `HttpOnly`, `SameSite=Strict` (OAuth dönüşünde `Lax`) ve production HTTPS üzerinde `Secure` olarak yapılandır.
  - SPA mimarisinde `XSRF-TOKEN` cookie + `X-XSRF-TOKEN` header doğrulamasını zorunlu tut. Yetkisiz `/api/**` isteklerinde login yönlendirmesi yerine **`401 Unauthorized`**, yetki eksikliğinde **`403 Forbidden`** dön.
  - CORS'ta `Allow-Credentials: true` ile asla `*` origin kullanma; her kaynak erişiminde **BOLA / IDOR** kontrolü yap.
- **`[CRITICAL]` `RULE-SEC-04` Değişmez Kullanıcı Kimliği:** Kullanıcıları değişebilen e-posta adresiyle değil **`(provider, subject_id)`** kompozit anahtarıyla sakla. Production'da SPA ve API'yi aynı origin / reverse proxy arkasında konumlandır.

### 4.2 Veri Gizliliği ve Platform Güvenliği (15 Kritik Prensip)

- **`[BLOCKER]` `RULE-SEC-01` PII ve Secret Yasağı:** Ham *request/response* gövdelerini, token'ları, şifreleri ve kredi kartı verilerini asla loglama; log pipeline'ında otomatik maskeleme uygula. Secret'ları koda veya imaja gömme.
- **`[BLOCKER]` `RULE-SEC-05` Platform Güvenliği, Secret Yönetimi ve Kriptografi:**

  - **External Secrets Operator (ESO):** Gizli verileri **HashiCorp Vault, AWS/GCP Secret Manager** üzerinde tut; Kubernetes'te **ESO** ile otomatik senkronize et ve *key rotation* sağla.
  - **Lazy Decryption:** Yüksek CPU maliyeti nedeniyle listeleme ekranlarında toplu *decrypt* yapma; yalnızca yetkili kullanıcı talep ettiğinde **gerektiğinde decrypt** et.
  - **API Key & Token Yaşam Döngüsü:** Kısa ömürlü `access_token` (15–30 dk) + `refresh_token` kullan. API key'lere son kullanma tarihi (ör. 90 gün), düzenli **rotation** ve anında **revocation** özelliği tanımla.
  - **SQL Injection Koruması:** Asla düz string birleştirme yapma; **ORM** ve **parametrized query** kullan.
  - **Ağ İzolasyonu, Tarama ve İmza:** Veritabanlarını yalnızca **private network** içinde tut (erişim yalnızca bastion/güvenli oturum yöneticisi ile). Katı firewall kuralları (yalnızca gerekli HTTP/HTTPS portları), CI/CD'de otomatik **SAST / DAST / zafiyet taraması**, **SSO** ve üretim bileşenleri için **Container Image Signing** uygula.

## 5. Kubernetes, Cloud-Native Operasyon ve Gözlemlenebilirlik

- **`[BLOCKER]` `RULE-K8S-01` Health Probes Ayrımı:** `startupProbe`, `livenessProbe` ve `readinessProbe` tanımlarını ayır. **`livenessProbe` içine asla harici DB/Redis/Kafka kontrolü koyma** (geçici ağ gecikmesi tüm pod'ları restart döngüsüne sokar).
- **`[CRITICAL]` `RULE-K8S-02` Sıfır Kesintili Tahliye ve Yüksek Erişilebilirlik:** `lifecycle.preStop` içine kısa bekleme (`sleep 5`) + graceful shutdown ekle. Tüm container'larda `requests`/`limits`, üretim servislerinde `PodDisruptionBudget` (PDB) ve AZ bazlı `topologySpreadConstraints` tanımla.
- **`[BLOCKER]` `RULE-K8S-03` Container Hardening:** Distroless/minimal imaj kullan, imajları SHA digest ile sabitle. `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false` ve `drop: ["ALL"]` capability politikasını uygula.
- **`[CRITICAL]` `RULE-OBS-01` Yapılandırılmış Log ve OpenTelemetry:** Tüm logları JSON formatında (`timestamp`, `level`, `service`, `trace_id`, `span_id`) üret. **OpenTelemetry** ile W3C `traceparent` bağlamını HTTP, gRPC, Kafka ve RabbitMQ header'ları boyunca taşı; **P50/P95/P99** histogram metriklerini ve consumer lag'ini izle.

## 6. Modern Java (21/25), Framework Bütünlüğü ve AI Ajan Yönetişimi

- **`[STANDARD]` `RULE-JAVA-01` Modern Java Ergonomisi:**

  - **Java 25 (JEP 511):** Küçük *utility*, CLI ve script dosyalarında onlarca satır import yerine `import module java.base;` ile kodu sadeleştir (büyük üretim modüllerinde açık import standardını koru).
  - Immutable DTO'lar için `record`, kapalı domain durumları için `sealed interface` kullan.
- **`[BLOCKER]` `RULE-GOV-01` Framework Atlamama ve Otonom AI Ajan Güvenliği:**

  - **Framework Bütünlüğü:** AI ajanları veya geliştiriciler Spring Security, ORM parametreleştirme veya yerleşik oturum mekanizmalarını atlayıp özel (*custom*) ve güvensiz mantık yazamaz.
  - **Hardened Sandboxing:** Otonom ajan oturumlarını **gVisor** veya **Firecracker microVM** sandbox'larında (`SandboxConfig` CRD) izole et; *egress* beyaz listesi ve servisler arası **STRICT mTLS** uygula.
  - **Kısa Ömürlü Kimlik:** Ajanlara kalıcı API anahtarı yerine kısıtlı ömürlü **`setup token`** (OAuth/SPIFFE) ata.
  - **Issue-to-PR & İnsan Onayı (HITL):** Ajanlar canlı ortama veya `main` dalına doğrudan değişiklik gönderemez; yalnızca **Pull Request** açar, tüm otomatik CI kapılarından geçer ve **insan onayından (*code review*)** sonra birleştirilir.

## 7. CMMI Seviye 4 Nicel Kontrol ve Metrik Eşleşmesi

| Mimari Kontrol Alanı | CMMI 4 Kalite / Süreç Metriği | Hedef / Kontrol Sınırı | Otomatik Doğrulama (CI / Runtime) |
| --- | --- | --- | --- |
| Sınır Bazlı DTO İzolasyonu (`RULE-DB-05`) | OWASP API3 (BOPLA) zafiyet yoğunluğu | `0` kritik/yüksek bulgu | ArchUnit, Semgrep, DAST |
| Entity ↔ Sözleşme Ayrımı | Şema kaynaklı API *Breaking Change Rate* | `0` plansız kırılma / sürüm | OpenAPI Diff (`oasdiff`), Schema Registry |
| Read DTO Projection & N+1 Koruması | Uç başına SQL sayısı & P95/P99 gecikme varyansı | Sabit `O(1)` sorgu; `HHH90003004 = 0` | Datasource-Proxy, OpenTelemetry APM |
| `LocalDTO` Yasağı | Tek alan değişikliğinde etkilenen dosya (*churn*) | Baseline üst kontrol sınırı altı | PR churn analizi, ArchUnit |
| Concurrency & Connection Leak | Race condition & DB pool doygunluk oranı | `0` race; Pool kullanım `< %70` | `go test -race`, `golangci-lint`, HikariCP/PgBouncer |
| Mesajlaşma (Kafka/RabbitMQ/Redis) | DLQ oranı, Consumer Lag & Duplicate işlem | `0` kayıp mesaj; `0` çift ödeme | Prometheus/Grafana, Inbox unique constraint |
| Platform & AI Ajan Güvenliği | Kritik CVE, imzasız imaj & yetkisiz ajan merge | `0` imzasız imaj; %100 PR + HITL | Cosign/Kyverno, Trivy, OPA/Cedar |

## 8. Hızlı Referans: Resmi Kural Matrisi (`RULE-ID`)

| Kural ID | Öncelik | Alan | Kural Özeti |
| --- | --- | --- | --- |
| **RULE-DB-01** | `[BLOCKER]` | Spring TX | `@Transactional` yalnızca harici çağrılan ilk giriş metodunda (*self-invocation* yasağı). |
| **RULE-DB-02** | `[CRITICAL]` | Spring TX | Rollback sınırında checked exception kullanma; okuma akışlarında `readOnly = true`. |
| **RULE-DB-03** | `[BLOCKER]` | Spring TX | Transaction içinde harici HTTP/e-posta gibi DB dışı pahalı çağrı yapma. |
| **RULE-DB-04** | `[CRITICAL]` | Spring Event | Süreç içi olayda `AFTER_COMMIT`; kritik dağıtık olayda **Transactional Outbox**. |
| **RULE-DB-05** | `[BLOCKER]` | JPA / DTO | `open-in-view=false`; dış sınırda DTO, okumada **DTO Projection**, iç katmanda `LocalDTO` yasağı. |
| **RULE-DB-06** | `[BLOCKER]` | FastAPI/ORM | Global olan yalnızca connection pool; DB `session` istek bazlı açılıp kapatılmalı. |
| **RULE-DB-07** | `[BLOCKER]` | Go / Pool | `defer rows.Close()`, `rows.Err()`, `context`; autoscaling/serverless için **PgBouncer**. |
| **RULE-CONC-01** | `[BLOCKER]` | Concurrency | Spring singleton ve Go goroutine'lerde thread-safe yapılar; `go test -race` zorunlu. |
| **RULE-CONC-02** | `[BLOCKER]` | Resilience | `timeout=0` HTTP client yasağı; açık timeout, idempotent backoff+jitter, Circuit Breaker. |
| **RULE-CONC-03** | `[BLOCKER]` | FastAPI | `async def` içinde bloklayıcı çağrı yasağı (senkron kütüphanede `def` kullan). |
| **RULE-CONC-04** | `[CRITICAL]` | Shutdown | `SIGTERM` graceful shutdown; kritik arka plan işlerini `BackgroundTasks` yerine kuyruğa devret. |
| **RULE-CONC-05** | `[CRITICAL]` | Scheduled | Çoklu pod'da **ShedLock** veya K8s `CronJob` + monitoring. |
| **RULE-DIST-01** | `[CRITICAL]` | Rate Limit | Merkezi Redis + atomik Lua script (`userID + endpoint`); `429` + `Retry-After`. |
| **RULE-DIST-02** | `[CRITICAL]` | Scaling | Okumada CDN + cache stampede koruması; canlı veride WS/SSE; ağır yazmada kuyruk. |
| **RULE-DIST-03** | `[BLOCKER]` | RabbitMQ | Her zaman **Exchange**, Publisher Confirms, Manual ACK, QoS, DLX ve **Quorum Queue**. |
| **RULE-DIST-04** | `[BLOCKER]` | Messaging | Priority Queue/izole kuyruk, sağlayıcı *fallback*, idempotent consumer ve HMAC webhook. |
| **RULE-KAFKA-01** | `[CRITICAL]` | Kafka | Kafka 4+ için ZooKeeper yerine **KRaft** ve Strimzi operatörü. |
| **RULE-KAFKA-02** | `[CRITICAL]` | Kafka | Sıralama için tutarlı partition key; rebalance için **Cooperative Sticky**. |
| **RULE-KAFKA-03** | `[BLOCKER]` | Kafka | `min.insync.replicas >= 2`, idempotent producer, consumer'da DB unique key (**Inbox**). |
| **RULE-KAFKA-04** | `[CRITICAL]` | Kafka | `manual_immediate` ack; `@RetryableTopic` + `@DltHandler` ile **DLQ** yönetimi. |
| **RULE-REDIS-01** | `[BLOCKER]` | Redis Stream | Kalıcı mesajlaşmada Pub/Sub yerine **Redis Streams** (`XADD`, `MAXLEN ~`, `XREADGROUP`, `XACK`, `XAUTOCLAIM`). |
| **RULE-REDIS-02** | `[CRITICAL]` | Redis Cache | Zorunlu **TTL** (`SETEX`), Hash veri yapısı, namespace ve **Cache Invalidation**. |
| **RULE-AUTH-01** | `[BLOCKER]` | IAM / JWKS | Sıfırdan auth yerine **Keycloak**; API'de **JWKS** + JWT claim doğrulaması. |
| **RULE-SEC-01** | `[BLOCKER]` | PII / Secret | Ham request/kart/token loglama yasağı; secret'ları koda gömme. |
| **RULE-SEC-02** | `[BLOCKER]` | OAuth2/BFF | Tarayıcıda token saklama yasağı (**RFC 9700**); BFF + şifreli Redis session + PKCE + OIDC. |
| **RULE-SEC-03** | `[BLOCKER]` | Cookie/CSRF | `HttpOnly`/`SameSite=Strict`/`Secure` cookie, `XSRF-TOKEN`, yetkisiz API'de `401`. |
| **RULE-SEC-04** | `[CRITICAL]` | Kimlik | E-posta yerine **`(provider, subject_id)`**; SPA ve API aynı origin/proxy arkasında. |
| **RULE-SEC-05** | `[BLOCKER]` | Platform Sec | **ESO**, **lazy decryption**, süreli/revokable API key, ORM/parametrized SQL, private DB, DAST, image signing. |
| **RULE-JAVA-01** | `[STANDARD]` | Java 25 | Küçük utility/script'lerde `import module java.base;` (JEP 511); DTO için `record`. |
| **RULE-GOV-01** | `[BLOCKER]` | AI Ajanlar | Framework atlamama; **gVisor/microVM**, **mTLS**, `setup token`, yalnızca **PR + HITL**. |

## 9. Kod İnceleme (PR Gate & Self-Review) Kontrol Listesi

Her PR öncesinde tüm `[BLOCKER]` ve `[CRITICAL]` maddeleri doğrula:

1. `open-in-view=false` ayarlı mı; harici API ve mesaj sözleşmeleri Entity yerine immutable DTO/schema mı?
2. Salt okunur sorgularda Entity+Mapper yerine **DTO Projection** kullanılmış mı; `LocalDTO` yasağına uyulmuş mu?
3. `@Transactional` yalnızca harici çağrılan giriş metodunda mı, içinde ağ çağrısı yok mu ve `readOnly = true` doğru mu?
4. Go'da `defer rows.Close()`, `rows.Err()`, `go test -race` ve HTTP client timeout'u tam mı; FastAPI'de DB session istek bazlı ve `async def` bloklamasız mı?
5. Kafka'da KRaft, `min.insync.replicas >= 2`, `manual_immediate` ack, Retry/DLQ ve consumer idempotency; RabbitMQ'da Exchange, Quorum Queue, Manual ACK ve DLX; Redis'te kalıcı akışlar için **Streams (`XAUTOCLAIM`)** ve cache için **TTL + Invalidation** uygulandı mı?
6. Loglarda PII/secret yok mu; Auth **Keycloak/JWKS** veya **BFF + PKCE + OIDC** (RFC 9700) ile mi; Cookie/CSRF/BOLA kontrolleri tam mı?
7. Platform tarafında **ESO**, **lazy decryption**, private DB, `livenessProbe` izolasyonu, `preStop`, `runAsNonRoot`, **image signing** ve **OpenTelemetry `trace_id`** yayılımı mevcut mu?
8. AI ajan değişiklikleri sandbox içinde üretilip tüm CI kapılarından geçerek insan onaylı PR ile mi geliyor?

## Ek A: CMMI 4 Kural İstisnası (Tailoring) için ADR Şablonu

Markdown

```
### ADR-XXXX: [RULE-ID / Kural Adı] İstisna Talebi
- **Durum:** Önerildi / Onaylandı
- **Kapsam:** [Servis / Modül / Endpoint]
- **Gerekçe:** [Standart kural neden bu bağlamda orantısız maliyet üretiyor?]
- **Risk ve Telafi Kontrolleri:** [Örn: PII/yetki alanı yok, kapalı ağ, allowlist aktif]
- **İzlenecek CMMI 4 Metriği:** [Örn: OWASP API3 = 0, Breaking Change Rate = 0]
- **Gözden Geçirme Tarihi:** [YYYY-AA-GG]
```
