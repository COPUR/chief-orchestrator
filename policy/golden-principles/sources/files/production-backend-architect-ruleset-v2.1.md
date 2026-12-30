## Production Backend Architect Ruleset (v2.1 - CMMI 4)

```
---
name: production-backend-architect
description: Spring Boot, Go, FastAPI, RabbitMQ, PostgreSQL, OAuth2/OIDC, OpenTelemetry ve Kubernetes ortamlarında CMMI Seviye 4 uyumlu production-grade kod yazma, mimari tasarım ve kod inceleme (code review) standartları.
version: 2.1
maturity_alignment: CMMI-DEV Level 4 (Quantitatively Managed)
enforcement: strict
---
```

# Production Backend & Distributed Systems Ruleset (v2.1)

Bu kurallar seti; veri bütünlüğü, sınır bazlı veri izolasyonu, eşzamanlılık güvenliği, dağıtık mesajlaşma, kimlik doğrulama, cloud-native dayanıklılık ve otonom ajan yönetişimi için **zorunlu** mühendislik standartlarını tanımlar.

## 0. Uygulama ve Öncelik Seviyeleri (Severity Policy)

Kod üretirken veya Pull Request (PR) incelerken her ihlali aşağıdaki seviyeye göre sınıflandır:

- **`[BLOCKER]`**: Güvenlik açığı, veri kaybı, *race condition* veya canlı sistemi çökertecek hata. Çözülmeden merge edilemez.
- **`[CRITICAL]`**: Ölçeklenebilirlik, performans dar boğazı, bağlantı sızıntısı veya dağıtık tutarlılık riski. Yazılı bir **ADR (*Architecture Decision Record*)** olmadan istisna yapılamaz.
- **`[STANDARD]`**: Bakım kolaylığı, okunabilirlik, *over-engineering* önleme ve modern dil/framework ergonomisi.

## 1. Veritabanı, Transaction, Veri İzolasyonu ve Migration Kuralları

### 1.1 Sınır Bazlı Veri İzolasyonu ve DTO Stratejisi (CMMI 4 Uyumlu)

CMMI Seviye 4 bir kod tabanında DTO kullanımı bir tasarım dogması değil; **güvenlik (OWASP API3/BOPLA)**, **sözleşme kararlılığı (*Breaking Change Rate*)** ve **ORM performans varyansını** istatistiksel sınırlar içinde tutan mimari bir kontrol mekanizmasıdır. Güncel mühendislik literatürü (OWASP, Martin Fowler, Vlad Mihalcea, DZone) doğrultusunda *"her yerde DTO"* yerine **"dış sınırda zorunlu, okuma katmanında projeksiyon, iç katmanda gereksiz"** ilkesi uygulanır.

- **`[BLOCKER]` Süreç ve Güvenlik Sınırlarında İzolasyon:**

  - `spring.jpa.open-in-view=false` olarak ayarla.
  - Harici süreç sınırlarında (Public/Partner HTTP API, gRPC, RabbitMQ/Kafka event sözleşmeleri) persistence `@Entity` sınıflarını asla doğrudan request/response gövdesi veya mesaj payload'ı olarak kabul etme ya da dönme.
  - Tüm **Write (Command)** girişlerinde immutable `record`/struct tabanlı Request DTO, açık alan beyaz listesi (*allowlist*) ve sınır doğrulaması (Bean Validation / Pydantic / validator) zorunludur. İstemci payload'ını doğrudan iç/DB modeline bağlama (*Mass Assignment / OWASP API3:2023 BOPLA* koruması).
- **`[CRITICAL]` Command vs. Query Ayrımı ve DTO Projection:**

  - **Write (Command) Yolu:** `@Entity` nesnesini yalnızca veritabanında durum değişikliği (*state mutation*) yapılacaksa Hibernate/ORM *persistence context*'e yükle. Mapper yalnızca domain/command dönüşümünde kullanılır.
  - **Read (Query) Yolu:** Salt okunur (*read-only*) uçlarda tüm Entity grafiğini çekip bellekte MapStruct/mapper ile DTO'ya dönüştürme. Doğrudan SQL/JPQL seviyesinde **DTO Projection** (Java `record` constructor expression, Spring Data Projection veya jOOQ/QueryDSL) kullan; bu yöntem *dirty-checking* yükünü, *over-fetching*'i ve gereksiz mapper katmanını ortadan kaldırır.
- **`[STANDARD]` `LocalDTO` Yasağı (Anti-Pattern Koruması):**

  - Aynı *bounded context* içindeki süreç içi katman geçişlerinde (`Service ↔ Domain`) birebir aynı alanları taşıyan kopya DTO ve mapper zinciri (*LocalDTO*) üretme; doğrudan Domain Entity veya Value Object geçir.
  - Çift yönlü Entity ilişkilerinde serileştirme döngüsü (*cyclic reference*) oluşmasını önlemek için Entity'yi asla JSON serileştiriciye (Jackson vb.) verme; kaçınılmaz iç serileştirme durumlarında derinliği açıkça sınırla (`@JsonManagedReference` / `@JsonBackReference` veya özel projection).
- **`[STANDARD]` Kontrollü İstisna Politikası (CMMI Tailoring):**

  - Tek tüketicili, dahili ve düşük riskli CRUD/Backoffice servislerinde dış sınır DTO kuralının esnetilmesi yalnızca yazılı bir **ADR**, sıfır hassas alan (*PII / yetki / bakiye alanı yok*) kanıtı ve kapalı şema/allowlist doğrulamasıyla onaylanabilir.

#### Mimari Karar Matrisi: Nerede DTO Zorunlu, Nerede Değil?

| Mimari Sınır / Senaryo | DTO Zorunlu mu? | Önerilen Yaklaşım | CMMI 4 Bağlantılı Metrik |
| --- | --- | --- | --- |
| **External / Public / Partner API (Write)** | **Evet (`[BLOCKER]`)** | Immutable `record` (Request DTO) + Bean Validation + Allowlist | OWASP API3 (BOPLA) zafiyet sayısı = `0` |
| **External / Public API (Read)** | **Evet (`[CRITICAL]`)** | Entity + Mapper yerine doğrudan **DB DTO Projection** (`record`) | P95 latency sapması, payload boyutu, N+1 oranı |
| **Event-Driven Mesajlaşma (Kafka / RabbitMQ)** | **Evet (`[BLOCKER]`)** | Versiyonlu Event Schema (Avro/Protobuf/Record) — Entity asla yayınlanmaz | Tüketici şema uyumsuzluğu / DLQ oranı |
| **Aynı Servis İçi Katmanlar (Service ↔ Domain)** | **Hayır (Anti-Pattern)** | `LocalDTO` yazma; doğrudan Domain Entity / Value Object geçir | Değişiklik yayılım maliyeti (*churn*), PR boyutu |
| **Dahili Basit CRUD / Admin / Backoffice** | **Koşullu (Tailoring)** | Tek tüketici ve düşük riskte ADR ile esnetilebilir; yine de `record` maliyeti çok düşüktür | Hata kaçış oranı vs. geliştirme hızı (*lead time*) |

### 1.2 Spring Boot / JPA Transaction ve Sorgu Kuralları

- **`[BLOCKER]` Transaction Giriş Noktası:** `@Transactional` anotasyonunu yalnızca başka bir sınıftan çağrılan **ilk giriş metoduna** ekle. Aynı sınıf içindeki metot çağrılarında (*self-invocation*) Spring AOP proxy devreye girmez ve transaction sessizce yok sayılır.
- **`[CRITICAL]` Salt Okunur Optimizasyon:** Veri değiştirmeyen sorgu ve projection metotlarında `@Transactional(readOnly = true)` kullan (Hibernate *dirty-checking* maliyetini sıfırlar ve read-replica yönlendirmesini mümkün kılar).
- **`[CRITICAL]` Exception & Rollback:** Spring varsayılan olarak yalnızca `RuntimeException` ve `Error` durumlarında rollback yapar. Rollback beklenen sınırlar içinde `IOException` gibi *checked exception* fırlatma ya da açıkça `rollbackFor = Exception.class` tanımla.
- **`[BLOCKER]` Harici Çağrı İzolasyonu:** Transaction açıkken harici HTTP/gRPC isteği, e-posta/SMS gönderimi veya uzun süren dosya işleme yapma; veritabanı bağlantı havuzunu (*connection pool*) tüketir ve kilitlenmelere (*lock contention*) yol açar.
- **`[CRITICAL]` Transaction Sonrası Event vs. Transactional Outbox:**

  - Yalnızca süreç içi (*in-process*) ve kaybı tolere edilebilir yan etkilerde `@TransactionalEventListener(phase = TransactionPhase.AFTER_COMMIT)` kullan.
  - RabbitMQ/Kafka'ya yayınlanması **kesinlikle zorunlu** domain olaylarında **Transactional Outbox Pattern** (+ CDC/Debezium veya polling publisher) uygula; `AFTER_COMMIT` tek başına commit sonrası JVM çöküşünde olay kaybını önlemez.
- **`[CRITICAL]` N+1 ve Bellek İçi Sayfalama Koruması:** İlişkisel koleksiyonları çekerken N+1 sorgusunu önlemek için doğrudan DTO Projection, `@EntityGraph` veya `JOIN FETCH` kullan. `JOIN FETCH` ile sayfalama birleşiminden doğan bellek içi sayfalama (*in-memory pagination / `HHH90003004`*) tuzağına düşme; önce ID listesini sayfala, ardından detayları çek.

### 1.3 Python / FastAPI & Go Veritabanı Kuralları

- **`[BLOCKER]` İstek Bazlı Session (FastAPI/ORM):** Yalnızca *connection pool* uygulama genelinde global olabilir. ORM `session` nesnesini asla modül seviyesinde global tanımlama; her istek için dependency injection (`Depends`) ile izole session aç ve `finally` bloğunda kapat. Response/Request sınırlarında ORM modeli yerine ayrı Pydantic şeması (`from_attributes=True`) kullan.
- **`[BLOCKER]` Connection Sızıntısı ve Cursor Doğrulaması (Go):** Açılan tüm `sql.Rows` nesnelerini mutlaka `defer rows.Close()` ile kapat ve döngü bitiminde **`rows.Err()`** kontrolünü ihmal etme. Tüm DB çağrılarına `context.Context` (`QueryContext` / `ExecContext`) geçir. CI aşamasında `go vet` ve `golangci-lint` (`sqlclosecheck`, `rowserrcheck`) kurallarını zorunlu tut.
- **`[CRITICAL]` Connection Pooling (Autoscaling / Serverless):** Çoklu pod'a ölçeklenen veya serverless (AWS Lambda vb.) mimarilerde PostgreSQL önüne **PgBouncer** veya yönetilen proxy konumlandır. PgBouncer *Transaction Pooling* modunda prepared statement ve session-level değişken kısıtlarını göz önünde bulundur.

### 1.4 Veri Tutarlılığı ve Zero-Downtime Migration

- **`[BLOCKER]` Race Condition ve Kilit Yönetimi:** Finansal bakiye, stok veya rezervasyon güncellemelerinde salt uygulama içi okuma-yazma yapma; **Optimistic Locking** (`@Version`), yüksek çakışmalı işlemlerde **Pessimistic Locking** (`SELECT ... FOR UPDATE [SKIP LOCKED]`) ya da **ledger (append-only kayıt)** yaklaşımı kullan.
- **`[CRITICAL]` Expand & Contract Migration Stratejisi:** Şema değişikliklerini (Flyway / Liquibase / Goose) rolling deployment ile geriye dönük uyumlu yönet. Çalışan eski pod'ları kıracak `DROP COLUMN` veya `RENAME` işlemlerini tek aşamada yapma; PostgreSQL'de büyük tablolarda kilit oluşturmamak için `CREATE INDEX CONCURRENTLY` ve `NOT VALID` constraint paternlerini kullan.

### 1.5 CMMI Seviye 4 Nicel Kontrol ve Metrik Eşleşmesi

| Mimari Kural | CMMI 4 Kalite / Süreç Metriği | Hedef / Kontrol Sınırı (UCL/LCL) | Otomatik Doğrulama (CI / Runtime) |
| --- | --- | --- | --- |
| Sınır Bazlı DTO İzolasyonu | OWASP API3 (BOPLA) zafiyet yoğunluğu | `0` kritik/yüksek bulgu | ArchUnit (Controller/Event dönüş tipi kontrolü), Semgrep, DAST |
| Entity ↔ Sözleşme Ayrımı | Şema değişikliği kaynaklı API *Breaking Change Rate* | `0` plansız kırılma / sürüm | OpenAPI Diff (`oasdiff`), Protobuf/Avro Schema Registry |
| Read Yolu DTO Projection & N+1 Koruması | Uç nokta başına SQL sayısı & P95/P99 gecikme varyansı | Sabit `O(1)` sorgu sayısı; `HHH90003004 = 0` | Datasource-Proxy / Hibernate Stats test assert'leri, OpenTelemetry APM |
| `LocalDTO` Yasağı | Tek alan değişikliğinde etkilenen dosya sayısı (*Change Amplification*) | Baseline üst kontrol sınırının altı | PR churn analizi, ArchUnit paket/bağımlılık kuralları |
| Transaction & Pool İzolasyonu | DB Connection Pool doygunluğu & uzun transaction oranı | Pool kullanım `< %70`; TX süresi `< SLA eşiği` | HikariCP / PgBouncer Prometheus metrikleri |

## 2. Eşzamanlılık, Asenkron Programlama ve Dayanıklılık (Resilience)

### 2.1 Thread-Safety ve Eşzamanlılık

- **`[BLOCKER]` Stateless Singleton (Spring):** Varsayılan `singleton` bean'lerde asla mutable instance state tutma. Bellek içi paylaşım zorunluysa `ConcurrentHashMap` / atomik yapılar, çoklu replika tutarlılığı gerekiyorsa merkezi **Redis** kullan.
- **`[BLOCKER]` Go Concurrency Güvenliği:** HTTP handler ve middleware'ler her istekte ayrı goroutine açtığı için standart `map` üzerinde korumasız eşzamanlı okuma/yazma yapma (yakalanamayan `fatal error` pod'u çökertir). `sync.Mutex`/`sync.RWMutex`, `sync.Map` veya `atomic` kullan. Goroutine sızıntısını önlemek için her goroutine'in `context.Done()` ile sonlanma garantisi olsun. CI'da `go test -race ./...` zorunludur.
- **`[BLOCKER]` Event Loop Bloklamama (FastAPI):** `async def` endpoint'leri içinde senkron/bloklayıcı I/O (`requests`, `psycopg2`, `time.sleep`) çağırma; event loop kilitlenir ve health-check yanıt veremez. Asenkron sürücüler (`httpx.AsyncClient`, `asyncpg`) kullan ya da senkron kütüphane zorunluysa endpoint'i normal `def` tanımla; CPU yoğun işleri ayrı worker'a devret.

### 2.2 Ağ Dayanıklılığı (Resilience Patterns)

- **`[BLOCKER]` Zorunlu Timeout Politikası:** Go'nun varsayılan (`timeout=0`) HTTP client'ını (`http.Get` vb.) ve sınırsız timeout'lu REST/gRPC istemcilerini kullanma. `Connect`, `TLS Handshake`, `Read/Write` ve toplam istek timeout'larını açıkça tanımla; her çağrıya `context.WithTimeout` geçir.
- **`[CRITICAL]` Retry, Circuit Breaker ve Bulkhead:**

  - Yalnızca geçici hatalarda (`502/503/504`, ağ kopması) ve **idempotent** işlemlerde **Exponential Backoff + Full Jitter** ile sınırlı retry yap; `4xx` hatalarını veya idempotent olmayan `POST` çağrılarını asla körü körüne tekrarlama (*retry storm* riski).
  - Harici bağımlılık çağrılarını **Circuit Breaker** ve kaynak havuzu izolasyonu (**Bulkhead**) ile sar (Resilience4j, gobreaker vb.).

### 2.3 Yaşam Döngüsü ve Dağıtık Zamanlama

- **`[CRITICAL]` Graceful Shutdown ve Arka Plan İşleri:** Kubernetes pod sonlandırmasında `SIGTERM` sonrası yeni istek kabulünü durdur, devam eden istekleri ve consumer'ları `terminationGracePeriodSeconds` içinde güvenle tamamla (Spring `server.shutdown=graceful`, Go `signal.NotifyContext` + `http.Server.Shutdown`). Kaybı tolere edilemeyen işleri framework içi `BackgroundTasks` yerine kalıcı bir **mesaj kuyruğuna** devret.
- **`[CRITICAL]` Dağıtık Zamanlanmış Görevler:** Çoklu replikada `@Scheduled` işlerinin çakışmasını önlemek için **ShedLock** veya Kubernetes `CronJob` (`concurrencyPolicy: Forbid`) kullan; başarısız veya hiç tetiklenmeyen işler için *dead-man's switch* alarmı ekle.

## 3. Dağıtık Mimari, Mesajlaşma (RabbitMQ) ve API Yönetişimi

### 3.1 Rate Limiting ve Trafik Yönetimi

- **`[CRITICAL]` Merkezi ve Atomik Rate Limiting:** Çoklu replika altında tutarlılık için sayaçları TTL'li merkezi **Redis** üzerinde tut. `GET` + `INCR` yarış durumunu önlemek için **atomik Lua script** (Token Bucket, Sliding Window veya GCRA) kullan. Anahtar tasarımını kompozit kur (`userID + endpoint` veya anonim trafikte güvenilir proxy arkasından `X-Forwarded-For`). Limit aşımında `429 Too Many Requests` ile birlikte `Retry-After` ve `RateLimit-*` header'larını dön; Redis kesintisi için `fail-open` veya `fail-closed` kararını açıkça dokümante et.
- **`[CRITICAL]` Yüksek Trafik Tamponlama, Cache ve CDN:**

  - Statik veya yoğun okunan verileri CDN/Edge katmanında önbellekle; anlık güncellemeleri WebSocket veya SSE ile ilet.
  - **Cache Stampede (Thundering Herd) Koruması:** Sıcak anahtarların eşzamanlı süresi dolduğunda DB'ye hücumu önlemek için *singleflight* (Go), dağıtık kilit veya *stale-while-revalidate* uygula.
  - Maliyetli yazma/medya işleme akışlarını kuyruk ve bağımsız worker havuzlarıyla asenkronlaştır.
  - Rezervasyon/biletleme akışlarında Redis TTL kilidi (*fencing token* ile) ve *pending* durum makinesi uygula.

### 3.2 RabbitMQ ve Event-Driven Standartları

- **`[BLOCKER]` Exchange ve Teslimat Garantileri:**

  - Producer'lar doğrudan kuyruğa değil her zaman bir **Exchange**'e yayın yapmalıdır (*Work Queue*, *Fanout*, *Direct*, *Topic*).
  - Mesaj kaybını önlemek için **Publisher Confirms** ve `mandatory=true` kullan.
  - Consumer tarafında `autoAck=false` (**Manual ACK**) kullan ve bellek taşmasını (OOM) engellemek için mutlaka sınırlı **`prefetch_count` (QoS)** tanımla.
- **`[CRITICAL]` Kuyruk Dayanıklılığı ve İzolasyon:**

  - Kuyrukları `durable`, `TTL`, maksimum uzunluk (`x-max-length`) ve **DLX (Dead Letter Exchange)** ile yapılandır; zehirli mesajların (*poison pill*) sonsuz döngüye girmesini önlemek için maksimum retry sayacı koy.
  - Yüksek erişilebilirlik için **Quorum Queue** kullan (Classic Mirrored Queue kullanma).
  - Toplu pazarlama/bildirim akışlarının kritik işlem olaylarını (OTP, ödeme onayı) ezmesini önlemek için ayrı kuyruklar/worker'lar (bulkhead) veya **Priority Queue** kullan; harici SMS/bildirim sağlayıcıları için çoklu sağlayıcı *fallback* kur.
- **`[BLOCKER]` Idempotency ve Dağıtık Tutarlılık:**

  - *At-least-once* teslimat varsayımıyla tüm consumer'ları, ödeme uçlarını ve webhook'ları **idempotent** tasarla (`Idempotency-Key` + DB unique constraint veya **Inbox Pattern**).
  - Çok servisli iş akışlarında dağıtık 2PC yerine telafi edici aksiyonlara sahip **SAGA** paterni uygula.
  - Gelen webhook isteklerinde **HMAC imza doğrulaması** ve **timestamp penceresi** ile *replay attack* koruması uygula.

### 3.3 API Tasarımı ve Sözleşme Yönetişimi

- **`[STANDARD]` Sözleşme ve Hata Standardı:** API'leri OpenAPI/Protobuf sözleşmesine uygun tasarla; hata yanıtlarında **RFC 9457 (Problem Details for HTTP APIs)** formatını kullan. Büyük listelerde derin `OFFSET` yerine **cursor-based pagination** tercih et.

## 4. Güvenlik, Kimlik Doğrulama (OAuth2 / OIDC) ve Zero Trust

- **`[BLOCKER]` PII ve Secret Yasağı:** Ham *request/response* gövdelerini, token'ları, şifreleri, TCKN/kimlik ve kredi kartı verilerini asla loglama; log pipeline'ında otomatik maskeleme uygula. `Client ID`, `Client Secret`, API anahtarı ve DB şifrelerini koda veya imaja gömme; HashiCorp Vault, Cloud KMS veya Kubernetes External Secrets üzerinden enjekte et.
- **`[BLOCKER]` BFF ve Sunucu Taraflı Token Mimarisi (RFC 9700):** Tarayıcı tabanlı uygulamalarda (SPA) `access_token` ve `refresh_token` bilgilerini asla `localStorage` veya `sessionStorage` içinde tutma. **BFF (Backend-for-Frontend)** paterni uygula ve token'ları tek pod belleği yerine **şifreli dağıtık session store** (ör. Redis + TLS) içinde sakla.
- **`[BLOCKER]` OAuth 2.0 + PKCE + OIDC Doğrulaması:**

  - Authorization Code Flow'u her zaman **PKCE (`S256`)** ve imzalı `ID Token` sağlayan **OIDC** ile kullan.
  - JWT doğrulamasında `iss`, `aud`, `exp`, `nbf`, `nonce` alanlarını ve `alg` beyaz listesini (*algorithm confusion* / `alg: none` koruması) sıkı doğrula; JWKS anahtar rotasyonunu destekle.
  - Yüksek hassasiyetli finansal/açık bankacılık uçlarında token çalınmasına karşı **DPoP (RFC 9449)** veya **mTLS** ile göndericiye bağlı (*sender-constrained*) token'ları tercih et.
  - `/api/**` uçlarında kimliksiz isteklerde login redirect yerine **`401 Unauthorized`**, yetkisiz erişimlerde **`403 Forbidden`** dön.
- **`[BLOCKER]` Cookie, CSRF, CORS ve Yetkilendirme:**

  - Session cookie'lerini (`__Host-` önekiyle) `HttpOnly`, `SameSite=Strict` (gerekli OAuth dönüş akışlarında `Lax`) ve production HTTPS üzerinde `Secure` olarak yapılandır.
  - SPA mimarisinde `XSRF-TOKEN` cookie ve `X-XSRF-TOKEN` header doğrulamasını zorunlu tut; CORS politikasında `Access-Control-Allow-Credentials: true` ile asla `*` origin kullanma.
  - Her kaynak erişiminde nesne düzeyinde sahiplik/yetki kontrolü yap (**BOLA / IDOR** koruması); yalnızca parametreli SQL sorguları kullan; harici URL alan uçlarda **SSRF** egress filtresi uygula.
- **`[CRITICAL]` Değişmez Kullanıcı Kimliği:** Kullanıcıları değişebilen e-posta adresiyle değil **`(provider, subject_id)`** kompozit anahtarıyla eşleştir. Production'da SPA ve API'yi aynı origin / reverse proxy arkasında konumlandır.

## 5. Kubernetes, Cloud-Native Operasyon ve Gözlemlenebilirlik

### 5.1 Kubernetes Production Standartları

- **`[BLOCKER]` Health Probes Ayrımı:** `startupProbe`, `livenessProbe` ve `readinessProbe` tanımlarını ayır. **`livenessProbe` içine asla harici DB/Redis kontrolü koyma** (geçici DB gecikmesi tüm pod'ları restart döngüsüne sokarak kaskad kesinti yaratır).
- **`[CRITICAL]` Sıfır Kesintili Trafik Tahliyesi:** Pod silinirken kube-proxy / Ingress endpoint güncellemesinin yayılması için `lifecycle.preStop` içine kısa bir bekleme (ör. `sleep 5`) ekle ve ardından graceful shutdown başlat.
- **`[CRITICAL]` Kaynak Yönetimi ve Yüksek Erişilebilirlik:** Tüm container'larda `requests` ve `limits` tanımla (kritik servislerde OOMKill öngörülebilirliği için bellek `requests == limits`). Üretim servislerinde `PodDisruptionBudget` (PDB) ve Availability Zone bazlı `topologySpreadConstraints` zorunludur.
- **`[BLOCKER]` Container Güvenliği:** Distroless/minimal imaj kullan, imajları `:latest` yerine SHA digest ile sabitle. `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false` ve tüm Linux capability'lerini (`drop: ["ALL"]`) kapat.

### 5.2 Gözlemlenebilirlik (Observability)

- **`[CRITICAL]` Yapılandırılmış Log ve Korelasyon:** Tüm logları JSON formatında üret; her satırda `timestamp`, `level`, `service`, `trace_id`, `span_id` ve `correlation_id` alanlarını zorunlu tut.
- **`[CRITICAL]` Dağıtık İzleme ve Metrikler:** **OpenTelemetry** ile W3C `traceparent` bağlamını HTTP, gRPC ve RabbitMQ/Kafka mesaj header'ları boyunca kesintisiz taşı. Ortalama gecikme yerine **P50 / P95 / P99 histogram** metriklerini (RED: Rate, Errors, Duration) ve kuyruk derinliği (*lag*) göstergelerini izle.

## 6. Modern Java (21/25), Framework Bütünlüğü ve AI Ajan Yönetişimi

- **`[STANDARD]` Modern Java Ergonomisi:**

  - **Java 25 (JEP 511):** Küçük *utility*, CLI ve script dosyalarında onlarca satır import yerine `import module java.base;` kullanarak kodu sadeleştir (büyük üretim modüllerinde statik analiz ve ad çakışması netliği için açık import standardını koru).
  - Immutable DTO'lar için `record`, kapalı domain durumları için `sealed interface` + pattern matching kullan.
  - **Virtual Threads:** Yüksek I/O eşzamanlılığında platform thread havuzlarını gereksiz büyütme; DB bağlantı havuzu doygunluğunu ve eski JDK sürümlerinde `synchronized` içi blocking I/O kaynaklı *carrier thread pinning* riskini gözet.
- **`[BLOCKER]` Framework Atlamama İlkesi:** Kod üretirken Spring Security filter zincirini, ORM parametreleştirmesini, CSRF korumasını veya framework'ün yerleşik oturum/doğrulama mekanizmalarını atlayıp özel (*custom*) ve test edilmemiş güvenlik mantığı yazma.
- **`[BLOCKER]` AI Ajan Sandbox, Guardrail ve İnsan Onaylı Teslimat:**

  - Otonom kodlama/operasyon ajanlarını **gVisor**, **Firecracker microVM** veya **Kata Containers** sandbox'larında izole et; servisler ve ajan-araç iletişimi arasında **STRICT mTLS** ve sıkı ağ *egress* beyaz listesi uygula.
  - Ajanlara kalıcı API anahtarı yerine en az yetkili, kısa ömürlü oturum token'ı (`setup token` / SPIFFE-OIDC) ata.
  - Durum değiştiren (*mutating*) her ajan aksiyonunu deterministik politika motorundan (OPA / Cedar) geçir ve değiştirilemez (*append-only / WORM*) denetim kaydına yaz.
  - Canlı ortama veya `main` dalına doğrudan değişiklik gönderme; her zaman **Pull Request** aç, otomatik CI kapılarını (unit/integration, `-race`, SAST, secret scan, migration lint) geçir ve **insan onayından (HITL / Code Review)** sonra birleştir.

## 7. Kod İnceleme (PR Gate & Self-Review) Kontrol Listesi

Her kod değişikliği veya PR öncesinde tüm `[BLOCKER]` ve `[CRITICAL]` maddeleri doğrula:

### Veritabanı, DTO İzolasyonu & Transaction

1. `open-in-view=false` ayarlı mı; harici HTTP/gRPC uçları ve mesaj kuyruğu sözleşmeleri persistence `@Entity` yerine immutable DTO/schema ile izole edilmiş mi?
2. Salt okunur (*read-only*) sorgularda Entity çekip bellekte map'lemek yerine doğrudan SQL/JPQL **DTO Projection** kullanılmış mı; N+1 veya `HHH90003004` bellek içi sayfalama riski yok mu?
3. Aynı *bounded context* içi katmanlarda gereksiz `LocalDTO` / kopya mapper üretilmekten kaçınılmış mı; kural istisnası varsa yazılı ADR eklenmiş mi?
4. `@Transactional` yalnızca harici çağrılan giriş metodunda mı, içinde harici ağ çağrısı yok mu ve salt okunur akışlar `readOnly = true` olarak işaretlenmiş mi?
5. Go'da `defer rows.Close()`, `rows.Err()` ve `context` aktarımı eksiksiz mi; FastAPI'de DB session istek bazlı ve yanıtlar ayrı Pydantic şeması mı?
6. Kritik domain olayları için Transactional Outbox ve şema değişiklikleri için geriye dönük uyumlu (*Expand & Contract*) migration uygulandı mı?

### Eşzamanlılık, Dayanıklılık & Mesajlaşma

7. Go'da paylaşılan `map`/state erişimleri korumalı ve `go test -race` temiz mi; Spring singleton bean'leri stateless mı; FastAPI `async def` içinde bloklayıcı I/O yok mu?
8. Tüm HTTP/gRPC istemcilerinde açık timeout, idempotent retry (+ jitter) ve Circuit Breaker tanımlı mı?
9. RabbitMQ tarafında Exchange kullanımı, Publisher Confirms, Manual ACK, sınırlı `prefetch_count`, Quorum Queue ve DLX yapılandırıldı mı?
10. Consumer, ödeme ve webhook uçları *idempotent* mı; webhook imzası ve replay penceresi doğrulanıyor mu?

### Güvenlik, K8s, Gözlemlenebilirlik & AI Yönetişimi

11. Loglarda PII/token/kart verisi veya kodda sabit (*hardcoded*) secret yok mu?
12. Token'lar `localStorage`/`sessionStorage` dışında (BFF + şifreli dağıtık session store) mı; OAuth2 PKCE + OIDC doğrulamaları, Cookie (`HttpOnly`/`Secure`/`SameSite`), CSRF ve BOLA/IDOR kontrolleri tam mı?
13. `livenessProbe` harici bağımlılıklardan ayrıştırılmış mı; `preStop` + graceful shutdown, `requests/limits` ve `runAsNonRoot` tanımlı mı?
14. OpenTelemetry `trace_id` loglara ve mesaj header'larına yayılıyor mu; ajan değişiklikleri sandbox içinde yürütülüp PR + insan onayından geçiyor mu?

## Ek A: CMMI 4 Kural İstisnası (Tailoring) için Kısa ADR Şablonu

Bir `[CRITICAL]` kuraldan (ör. dahili düşük riskli CRUD servisi için DTO muafiyeti) kontrollü istisna talep edildiğinde PR'a aşağıdaki kayıt eklenir:

Markdown

```
### ADR-XXXX: [Kural Adı] İstisna Talebi
- **Durum:** Önerildi / Onaylandı
- **Kapsam:** [Servis / Modül / Endpoint]
- **Gerekçe:** [Neden standart kural bu bağlamda orantısız maliyet üretiyor?]
- **Risk ve Telafi Kontrolleri:** [Örn: PII/yetki alanı yok, kapalı ağ, allowlist aktif]
- **İzlenecek CMMI 4 Metriği:** [Örn: OWASP API3 bulgu sayısı = 0, Breaking Change Rate = 0]
- **Gözden Geçirme Tarihi:** [YYYY-AA-GG]
```
