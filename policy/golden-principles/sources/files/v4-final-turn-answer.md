Memnuniyetle! Konuşmamızda ele aldığımız 13 teknik kaynağın ham transkriptlerinden çıkarılan tüm satır arası üretim vakalarını (50 MB/sn medya yükü hesabı, sahte idempotency, bot blokajı, Spec-Driven Development, JRE-only imajlar vb.), CMMI Seviye 4 nicel kalite matrisini, genişletilmiş **Ruleset v4.0** referans dokümanını ve bunu doğrudan **Cursor (`.cursor/rules/*.mdc`) / Claude Code (`CLAUDE.md`)** içinde kullanabilmen için modüler kural dosyalarını tek seferde oluşturuyorum.

Aşağıda ise bu v4.0 kurallar setini AI kodlama ajanlarının (Cursor ve Claude Code) token penceresini şişirmeden, yalnızca ilgili dosyalar üzerinde çalışırken devreye alacakları **5 modüler kural dosyası** ve **otomatik senkronizasyon betiği** yer alıyor:

Hem 13 kaynağın ham transkript detaylarını barındıran **v4.0 Master Referans Dokümanını** (`production-backend-platform-ruleset-v4.md`), hem **Cursor `.mdc` modüllerini**, hem de tek komutla **Claude Code (`CLAUDE.md` ve `.claude/rules/`)** çıktısı üreten senkronizasyon betiğini oluşturdum. İstersen bir sonraki adımda bu kurallardan Java/Spring ve Go tarafındaki `[BLOCKER]` maddeleri CI aşamasında otomatik yakalayacak **ArchUnit + Semgrep / `golangci-lint`** konfigürasyon paketini de çıkarabiliriz.

## Production Backend & Platform Ruleset v4.0 (Full Reference & Transcript Deep-Dive)

```
---
name: production-backend-platform-architect
description: 13 teknik kaynağın ham transkript analizleri, gerçek üretim PR inceleme vakaları, CMMI Seviye 4 nicel kalite metrikleri ve 38 resmi mühendislik kuralını kapsayan master referans dokümanı.
version: 4.0
maturity_alignment: CMMI-DEV Level 4 (Quantitatively Managed)
enforcement: strict
scope: Spring Boot (3/4, Java 21-27), Go, Python (FastAPI), Rust (Axum), PostgreSQL/PgBouncer, RabbitMQ, Kafka 4 (KRaft), Redis (Cache & Streams), OAuth2/OIDC (Keycloak/Google BFF), Kubernetes, AI Agent Governance
---
```

# Production Backend, Distributed Systems & Platform Security Ruleset (v4.0)

Bu doküman; 13 teknik kaynağın satır satır ham transkript analizlerini, canlı PR incelemelerinde yakalanan üretim hatalarını, güncel literatür standartlarını (**IETF RFC 9700**, **OWASP API3/API5**, **Vlad Mihalcea**, **Martin Fowler**) ve **CMMI Seviye 4** nicel süreç kontrol matrisini tek bir kurumsal mühendislik standardında birleştirir.

## Bölüm 1: Ham Transkriptlerin (Script) Satır Arası Teknik Analizi

### 1.1. Biz Sizi Arayacağız — Bölüm 1 & Go/Kubernetes PR Oturumları

- **Spring Bean Scope & Çoklu Replika Tutarsızlığı:** `singleton` bean içinde tutulan `HashSet` (ör. kuponlar) lokalde tek istekle çalışır; üretimde eşzamanlı thread'lerle *race condition* üretir, çoklu pod'a çıkıldığında ise her pod kendi belleğinde ayrı kupon listesi tuttuğu için tutarlılık tamamen çöker.
- **`@Transactional` Self-Invocation ve Kısmi `try/catch`:** `placeOrder` / `checkout` içinden aynı sınıftaki `this.createOrder()` çağrıldığında Spring AOP proxy devreye girmez. 3 ürünlü sepette 3. ürün stok hatası fırlatsa bile ilk 2 ürünün stoğu düşer ve sipariş DB'ye yazılır. Ayrıca `save()` dışarıda bırakılıp yalnızca `sendWelcomeEmail()` adımının `try/catch` içine alınması veya `IOException` (*checked exception*) fırlatılması atomikliği bozar.
- **Backoffice 50 Sipariş + Müşteri Adı Yavaşlığı:** Küçük veride hızlı çalışan yönetim ekranı sorgusunun milyonlarca satırda çökmesi; eksik indeks, `Order -> User` N+1 sorgusu ve `Cascade` / *over-fetching* kaynaklıdır.
- **Go'da "1 Milyon Satır = 1 Milyon Goroutine" ve `errgroup`:** `SELECT` sorgusundan dönen dinamik satır sayısı kadar sınırsız `go func()` açmak RAM ve alt sistem bağlantılarını tüketir (**Semaphore / Worker Pool** şarttır). Sipariş akışında 3 alt servisi (`inventory`, `shipping`, `notification`) paralel çağırıp ilk hatada `502` dönmek için ham `errCh` kurmak goroutine sızıntısı yaratır; **`errgroup.WithContext`** kullanılmalıdır.
- **Go Typed-Nil / Validation Bug'ı & Rate Limiter:** Validation başarılı olduğu halde sürekli `400` dönen `ValidationError` struct hatası ve `userID + endpoint` bazlı TTL'li merkezi **Redis** rate limiter middleware tasarımı. Load Balancer'a doğrudan DB bağlamak mimari anti-pattern'dir.
- **Kullanıcı Kodu Çalıştıran K8s Pod'u (ZIP / Python Runner):** Kullanıcının yüklediği betiği tek kullanımlık pod'da çalıştırırken salt girdi validasyonu yetmez; çekirdek ve iç ağ izolasyonu için **gVisor / microVM sandbox** zorunludur.

### 1.2. Biz Sizi Arayacağız — Bölüm 2 (Spring Boot 3, Webhook PR & 500K Konser Tasarımı)

- **`open-in-view=true` Semptom Anatomisi:** `Connection is not available, request timed out after 30000 ms` alındığında **DB CPU'su ~%0 (boşta)** iken **uygulama CPU'su tavan yapar**. Jackson controller'da `Order` entity'sinin lazy `items` koleksiyonunu serileştirirken DB bağlantısı boşta açık tutulur.
- **3 Pod'lu `@Scheduled` İşinde "3 İptal Maili" Vakası:** Süresi dolan siparişleri iptal eden görev 3 pod'da aynı anda çalışır ve müşteriye aynı sipariş için **3 kez iptal e-postası** atar (**ShedLock** veya K8s `CronJob` zorunludur).
- **Canlı Pod'da `javac` Bulunmaması:** Production pod'unda `.java` derlenememesi hata değil, doğru imaj sıkılaştırmasıdır (JDK değil, yalnızca **JRE / Distroless** bulunmalıdır).
- **`PaymentWebhookController` PR Hataları:** `@Transactional` doğrudan **Controller** metoduna konulmuş (HTTP işleme ve harici `ShipmentClient` çağrısı boyunca DB bağlantısı açık kalır), ayrıca dışa açık webhook'ta HMAC imza doğrulaması ve `traceNumber` idempotency kontrolü unutulmuştur.
- **Konser Biletleme (20.000 Koltuk / 500.000 Kullanıcı) — "20.000 Bot Blokajı":** Koltuğu seçen ilk kişiye doğrudan 10 dk Redis TTL kilidi verilirse 20.000 bot tüm koltukları ilk saniyede kilitler ve ödeme yapmaz; gerçek müşteriler etkinliği *"Tükendi"* sanıp çıkar. Çözüm: **Pending List / Sanal Bekleme Odası**, statik koltuk haritası için **CDN** ve canlı doluluk akışı için **WebSocket / SSE**.
- **"Araya Kafka Koyarsak 400 DB Bağlantısı Çözülür" Yanılgısı:** 40 API pod'unun açtığı 400 bağlantıyı önlemek için işi Kafka'ya atmak sorunu çözmez; yığını eritmek için bu kez **consumer pod sayısı 40'a çıkar** ve RDS (~100 bağlantı) yine patlar. Gerçek çözüm PostgreSQL önünde **PgBouncer** ve kontrollü *backpressure*'dır.

### 1.3. Biz Sizi Arayacağız — Bölüm 3 (Go `orders/cancel` PR, Port Anatomisi & 2M Kampanya)

- **`POST /orders/cancel` PR'ında "Sahte Idempotency":** Endpoint 10 kez çağrıldığında her seferinde `200 OK` döndüğü için yüzeysel olarak idempotent görünür; ancak içeride durum kontrolü olmadığından müşteriye **10 kez gerçek para iadesi (`Refund`)** geçer. Ayrıca iade tutarının (`amount`) istemci request body'sinden okunması kritik güvenlik açığıdır.
- **`sql.Rows` Çift Taraflı Port/RAM Maliyeti & Limitleme:** Sorgudan 0 satır dönse bile `defer rows.Close()` çağrılmazsa hem Go OS tarafında hem DB sunucusunda port ve RAM kilitli kalır (`inUse=120, idle=0, waitCount=1843`). Ayrıca tüm satırları Go slice'ına çekip bellekte kesmek yerine SQL'de `LIMIT` kullanılmalıdır.
- **`fatal error: concurrent map read and map write`:** `countIt` middleware'i standart `map`'e yazarken `stats` handler'ı okuma yaptığında Go `panic` değil, `recover()` ile **yakalanamayan `fatal error`** fırlatır ve pod sürekli restart eder. (Not: Eşzamanlı erişim olmayan tek thread'li lokal akışlarda ise kilit maliyeti nedeniyle gereksiz `ConcurrentHashMap` kullanılmaz.)
- **40.000 Goroutine Birikmesi (`http.Get`):** Varsayılan `timeout=0` HTTP istemcisi dış servis yanıt vermediğinde 40.000 goroutine biriktirir ve CPU *context switch* ile kilitlenir.
- **Bildirim Sisteminde Kuyruk Açlığı (*Queue Starvation*):** Dakikada 3.000 sipariş olayı akan kuyruğa 2 milyon pazarlama mesajı basılırsa OTP ve sipariş onayları saatlerce bekler; **Priority Queue / izole kuyruklar** ve çoklu SMS sağlayıcı *fallback* zorunludur.

### 1.4. Biz Sizi Arayacağız — Bölüm 4 (FastAPI `password-reset`, `50 MB/sn` Hesabı & CSV Export)

- **FastAPI `password-reset` PR'ındaki 4 Hata:** (1) Gizli `reset URL`/token'ın loga basılması, (2) kayıtlı olmayan e-postaya `404` dönülmesi (*User Enumeration* — her durumda aynı genel mesaj dönülmelidir), (3) kısa TTL bahanesiyle zayıf rastgele token üretimi (CSPRNG + hash/Redis TTL şarttır), (4) modül seviyesinde global DB `session` tanımlanması (bir isteğin hatası diğer tüm eşzamanlı kullanıcıların işlemlerini `rollback` eder).
- **İlan Platformu Kapasite Matematiği (`50 MB/sn` RAM Boğulması):** Günde 200.000200.000200.000 yeni ilan ×5\times 5×5 fotoğraf =1.000.000= 1.000.000=1.000.000 fotoğraf/gün. Saniyede ortalama 1.000.000/86.400≈11,51.000.000 / 86.400 \approx 11,51.000.000/86.400≈11,5 fotoğraf ×5 MB≈50 MB/sn\times 5\text{ MB} \approx 50\text{ MB/sn}×5 MB≈50 MB/sn sürekli yükleme trafiği oluşur. Dosyalar API pod'ları üzerinden alınırsa RAM dolar ve `/products` uçları çöker. Dosyalar **Pre-signed URL ile doğrudan S3/MinIO**'ya alınmalı, işleme **RabbitMQ + worker**'lara bırakılmalı ve 20M okuma **CDN**'den sunulmalıdır.
- **Admin CSV Export (`OrderExportService`) PR Hataları:** Açık Admin rol kontrolünün atlanması (*"SecurityConfig'de vardır"* varsayımı), `LocalDate -> Instant` dönüşümünde sunucu timezone kayması ve `StringBuilder` ile virgül birleştirme (hem CSV yapısını/güvenliğini bozar hem RAM şişirir).
- **DTO Döngüsel Referans & Süreli Anket:** `OrderDTO <-> OrderItemDTO` çift yönlü kurulursa DTO kullanılsa bile Jackson sonsuz döngüye girer. Süreli anketlerde süre bitiminden sonraki oylar sunucu saatine göre reddedilmeli ve mükerrer oy kilitleme ile engellenmelidir.

### 1.5. AI Agents, Spec-Driven Development & Agent Substrate

- **Spec-Driven Development (`Spec -> Plan -> Build -> PR`):** İş ortasında sürekli değişen doğaçlama prompt'lar ("şunu beğenmedim, böyle değiştir") LLM'i bozar. Doğru mühendislik akışı: önce 2–3 iterasyonda detaylı **Spec** üzerinde el sıkışılır; ardından tek kelimelik **`Plan`** komutuyla görevler çıkarılır ve **`Build`** komutuyla ajan kendi durumunu (*state*) takip ederek sırayla görevleri tamamlayıp **Pull Request** açar, insan review edip birleştirir.
- **Deterministik Linter vs. Gürültülü (*Noisy*) AI Review:** Sınıf bağımlılık limiti veya sentaks kuralları Checkstyle/linter'a bırakılmalı; gürültülü AI review çıktıları filtrelenerek yalnızca mimari hatalara odaklanılmalı ve PR süreci **Dev + SecOps + DevOps** onay kapılarıyla desteklenmelidir.
- **Agent Substrate (`Actor` / `Worker`), `gVisor` ve Merkezi MCP:** Çok kiracılı yoğunluk ve izolasyon için `gVisor` / Firecracker microVM (`SandboxConfig` CRD), servisler arası **mTLS**, kısa ömürlü `setup token`, `< 1 sn` durum taşıma (*state teleportation*), merkezi **MCP Gateway + Knowledge Base + Skills** ve **HashiCorp Vault dinamik secret engine + Spring Vault** kullanılır.

### 1.6 – 1.13. Auth, RabbitMQ, Kafka 4, Redis, Rust/Keycloak, Java 25 & Platform Güvenliği

- **Spring Security + React (Vite) Google Login (BFF):** CRA emekli olduğu için **Vite + React + TS** ve **Spring Boot 4.1.2 (Java 27)** kullanılır. Vite proxy tek-origin illüzyonu sağlar; token'lar tarayıcıda değil sunucuda (çoklu pod'da şifreli dağıtık Redis session store'da) tutulur (**RFC 9700**). `JSESSIONID` (`HttpOnly`, `SameSite=Strict`, `Secure`), `XSRF-TOKEN` / `X-XSRF-TOKEN`, yetkisiz `/api/me` çağrısında `401` ve DB'de token kolonu olmadan **`(provider, subject_id)`** şeması uygulanır.
- **RabbitMQ Kaos Deneyi:** 4 node `kind` + `cert-manager` + Operator `2.23.3` + RabbitMQ `4.4.1`. Topic exchange'de `order.tr.cancelled` mesajı 3 kurala birden eşleşip 3 kuyruğa düşer. 3 replikalı **Quorum Queue** lideri `shop-server-0` silindiğinde liderlik `shop-server-2`'ye geçer, 20 siparişten hiçbiri kaybolmaz ancak `1009` ve `1010` onayı yolda koptuğu için **iki kez işlenir** (*at-least-once* kanıtı).
- **Kafka 4 (KRaft + Strimzi):** ZooKeeper kaldırılmıştır. 3 pod'lu `analytics` grubunda bir pod OOM olduğunda 45 sn `session.timeout` sonrası **Cooperative Sticky** rebalance devreye girer; sağlam pod'lar okumayı durdurmadan yalnızca sahipsiz `P3` devredilir. `min.insync.replicas >= 2`, `manual_immediate` ack ve bloklamayan `@RetryableTopic` -> `@DltHandler` (DLQ) uygulanır.
- **Redis Pub/Sub vs. Stream (Stripe Vakası):** Gece 30 sn worker kapalıyken gelen Stripe webhook'u `PUBLISH` (`0` dinleyici) yüzünden hata logu bile bırakmadan kaybolur. Kalıcı akışlarda **Redis Streams** (`XADD`, `MAXLEN ~ 10000`, çoklu `XREADGROUP`, `XACK` ve 5 sn'de bir 15 sn'lik sahipsiz işleri kurtaran **`XAUTOCLAIM`**) kullanılır. Karar sorusu: *"Mesaj kaybolursa biri zarar görür mü?"*
- **Redis Cache (358 ms -> 1-2 ms):** `SETEX` (ör. `3600` sn TTL), görev listeleri için `LPUSH`/`RPUSH`/`LRANGE`, nesneler için `HSET`/`HGETALL`, `client.on('error')` dinleyicisi, kiracı/kullanıcı bazlı anahtar adlandırma ve **Cache Invalidation**.
- **Rust (Axum) + Keycloak + Multi-Tenant Notu:** Realm izolasyonu, `aud` (Audience) Protocol Mapper, `FromRequestParts` derleme zamanı güvenli extractor ve istemci token hatası (`401`) ile JWKS erişim hatası (`500`) ayrımı. *(Tek DB'li multi-tenant sistemlerde aynı e-postanın farklı tenant'larda açılabilmesi için global `UNIQUE(email)` yerine `UNIQUE(tenant_id, email)` kompozit kısıtı kullanılmalıdır.)*
- **Java 25 (JEP 511) & 15 Platform Prensibi:** Küçük utility/script dosyalarında 54 paketi tek satırda açan `import module java.base;`. Listeleme ekranlarında 50 kaydı birden çözmek yerine tekil *"Göster"* aksiyonunda **Lazy Decryption**, 15–30 dk `access_token`, ~90 gün rotasyonlu/iptal edilebilir API key, **External Secrets Operator (ESO)**, ORM/parametreli SQL, private network DB, DAST ve **Container Image Signing**.

## Bölüm 2: Resmi Mühendislik Kuralları Seti (v4.0 — 38 Temel Kural)

### Öncelik Seviyeleri (Severity Policy)

- **`[BLOCKER]`**: Güvenlik açığı, veri/finansal kayıp, *race condition*, bağlantı sızıntısı veya pod çökmesi. Çözülmeden merge edilemez.
- **`[CRITICAL]`**: Ölçeklenme engeli, kuyruk açlığı, P99 sapması veya dağıtık tutarlılık riski. Yazılı **ADR** olmadan istisna tanınmaz.
- **`[STANDARD]`**: Kod ergonomisi, bakım maliyeti ve süreç temizliği.

| Kural ID | Seviye | Alan | Kural Tanımı |
| --- | --- | --- | --- |
| **RULE-DB-01** | `[BLOCKER]` | Spring TX | `@Transactional` yalnızca harici çağrılan ilk `public` Service metoduna konulur; Controller'a konulmaz ve *self-invocation* yapılmaz. |
| **RULE-DB-02** | `[CRITICAL]` | TX Atomiklik | Kısmi `try/catch` ve *checked exception* (`IOException`) ile rollback bozulmaz; okuma sorgularında `readOnly = true` zorunludur. |
| **RULE-DB-03** | `[BLOCKER]` | TX İzolasyon | Transaction açıkken e-posta, kargo (`ShipmentClient`) veya harici HTTP/gRPC çağrısı yapılmaz. |
| **RULE-DB-04** | `[CRITICAL]` | Domain Event | Süreç içi yan etkilerde `AFTER_COMMIT`, mesaj aracısına giden kritik olaylarda **Transactional Outbox** uygulanır. |
| **RULE-DB-05** | `[BLOCKER]` | DTO / Projection | `open-in-view=false` ayarlanır; dış sınırda DTO + allowlist, okumada **DTO Projection** kullanılır; DTO'da döngüsel referans ve iç katmanda `LocalDTO` yasaktır. |
| **RULE-DB-06** | `[BLOCKER]` | ORM Session | Yalnızca connection pool global olabilir; DB `session` nesnesi istek bazlı açılıp `finally` içinde kapatılır. |
| **RULE-DB-07** | `[BLOCKER]` | Leak / Pooler | Go'da `defer rows.Close()` + `rows.Err()` + SQL `LIMIT` zorunludur; autoscaling/consumer ölçeklenmesinde PostgreSQL önünde **PgBouncer** kullanılır. |
| **RULE-DB-08** | `[CRITICAL]` | Export / Zaman | CSV/rapor exportlarında `StringBuilder` yerine streaming + güvenli CSV yazıcı, tarih filtrelerinde UTC/`Instant` ve multi-tenant DB'de `(tenant_id, ...)` kompozit kısıtı kullanılır. |
| **RULE-CONC-01** | `[BLOCKER]` | Thread-Safety | Paylaşılan bellekte thread-safe yapılar (`ConcurrentHashMap`, `sync.Mutex`) veya Redis, sıralı lokal akışta standart yapılar kullanılır (`go test -race`). |
| **RULE-CONC-02** | `[BLOCKER]` | HTTP Timeout | `timeout=0` varsayılan HTTP istemcileri (`http.Get`) yasaktır; açık timeout, `context.WithTimeout`, idempotent retry (+jitter) ve Circuit Breaker tanımlanır. |
| **RULE-CONC-03** | `[BLOCKER]` | Event Loop | FastAPI `async def` ve Rust Tokio içinde bloklayıcı senkron I/O veya ağır CPU işi çalıştırılmaz (`await`, `def` veya `spawn_blocking`). |
| **RULE-CONC-04** | `[CRITICAL]` | K8s Shutdown | `SIGTERM` graceful shutdown uygulanır; kaybolmaması gereken işler `BackgroundTasks` yerine kalıcı kuyruğa devredilir. |
| **RULE-CONC-05** | `[CRITICAL]` | Scheduled İşler | Çoklu pod `@Scheduled` görevlerinde mükerrer işlem/maili önlemek için **ShedLock** veya K8s `CronJob` + alarm kullanılır. |
| **RULE-CONC-06** | `[BLOCKER]` | Bounded Go | Dinamik satır sayılarında goroutine sayısı **Semaphore/Worker Pool** ile sınırlanır; paralel servis çağrılarında `errgroup.WithContext` kullanılır. |
| **RULE-DIST-01** | `[CRITICAL]` | Rate Limit | Hız sınırlama sayaçları TTL'li merkezi **Redis** anahtarlarında (`userID + endpoint`) atomik Lua script ile tutulur; LB'ye DB bağlanmaz. |
| **RULE-DIST-02** | `[CRITICAL]` | Medya & CDN | Ağır medya yüklemeleri (~50 MB/sn) API RAM'i yerine Pre-signed URL ile doğrudan **S3/MinIO**'ya alınır, okumalar **CDN + WS/SSE** ile sunulur. |
| **RULE-DIST-03** | `[CRITICAL]` | Bekleme Odası | Yüksek talepli satışlarda bot blokajına karşı **Pending List / Bekleme Odası**, süreli anketlerde sunucu zaman penceresi ve dağıtık kilit uygulanır. |
| **RULE-DIST-04** | `[BLOCKER]` | Idempotency | İade (`orders/cancel`), ödeme, webhook ve consumer uçlarında gerçek DB durum/ID kontrolü ve sunucu taraflı tutar doğrulaması zorunludur. |
| **RULE-DIST-05** | `[CRITICAL]` | RabbitMQ | Yayınlar **Exchange**'e yapılır; Manual ACK, QoS, **Quorum Queue**, `DLX`, sağlayıcı *fallback* ve kampanya/işlem ayrımı için **Priority/İzole Kuyruk** kullanılır. |
| **RULE-KAFKA-01** | `[CRITICAL]` | Kafka KRaft | Kafka 4+ Kubernetes kurulumlarında ZooKeeper yerine **Strimzi + KRaft** mimarisi kullanılır. |
| **RULE-KAFKA-02** | `[CRITICAL]` | Rebalance | Sıralama için tutarlı **partition key**, kesintisiz ölçeklenme için **Cooperative Sticky** rebalance kullanılır. |
| **RULE-KAFKA-03** | `[BLOCKER]` | ISR & Inbox | `min.insync.replicas >= 2`, idempotent producer ve DB benzersiz anahtarlı (*Inbox*) consumer idempotency uygulanır. |
| **RULE-KAFKA-04** | `[CRITICAL]` | Retry & DLQ | `manual_immediate` ack kullanılır; hatalı mesajlar partition'ı tıkamadan `@RetryableTopic` ve `@DltHandler` ile **DLQ**'ya aktarılır. |
| **RULE-REDIS-01** | `[BLOCKER]` | Redis Stream | Kaybı zarar doğuracak olaylarda Pub/Sub yerine **Redis Streams** (`XADD`, `MAXLEN ~`, `XREADGROUP`, `XACK`, periyodik `XAUTOCLAIM`) kullanılır. |
| **RULE-REDIS-02** | `[CRITICAL]` | Cache Hijyeni | Her cache anahtarına **TTL** (`SETEX`), client error handler, çakışmasız namespace (`service:user:id`) ve **Cache Invalidation** uygulanır. |
| **RULE-AUTH-01** | `[BLOCKER]` | IAM & JWKS | **Keycloak**/OIDC kullanılır; `aud` claim kontrolü, derleme zamanı güvenli extractor ve istemci (`401`) ile JWKS altyapı hatası (`500`) ayrımı yapılır. |
| **RULE-SEC-01** | `[BLOCKER]` | Log & Secret | Kart, `reset URL` ve token loglanmaz; sırlar **HashiCorp Vault** (dinamik secret) ve **External Secrets Operator (ESO)** ile yönetilir. |
| **RULE-SEC-02** | `[BLOCKER]` | OAuth2 BFF | Tarayıcıda (`localStorage`) token tutulmaz (**RFC 9700**); BFF + şifreli dağıtık Redis session store + **PKCE (`S256`) + OIDC** kullanılır. |
| **RULE-SEC-03** | `[BLOCKER]` | Cookie & CSRF | Session çerezi `HttpOnly`, `SameSite=Strict`, `Secure` yapılır; `XSRF-TOKEN` doğrulanır ve yetkisiz `/api/**` çağrısında `401` dönülür. |
| **RULE-SEC-04** | `[CRITICAL]` | Kullanıcı ID | Kullanıcılar DB'de token kolonu olmadan **`(provider, subject_id)`** ile saklanır; SPA ve API aynı origin/reverse proxy arkasında çalışır. |
| **RULE-SEC-05** | `[BLOCKER]` | Password Reset | Şifre sıfırlamada `404` yerine genel mesaj dönülür (*anti-enumeration*), CSPRNG token üretilir ve yalnızca hash/TTL ile saklanır. |
| **RULE-SEC-06** | `[BLOCKER]` | BFLA & Webhook | Admin/export uçlarında açık metot yetkisi (`@PreAuthorize`), harici webhook uçlarında HMAC imza ve replay penceresi zorunludur. |
| **RULE-SEC-07** | `[CRITICAL]` | Lazy Decrypt | Listelemede toplu şifre çözme yerine tekil **lazy decryption**, 15–30 dk access token, ~90 gün rotasyonlu/iptal edilebilir API key, private DB ve image signing uygulanır. |
| **RULE-K8S-01** | `[BLOCKER]` | Runtime & Probes | Production imajında `javac`/JDK bulunmaz (JRE/distroless, `runAsNonRoot`); `livenessProbe` harici DB'den izole edilir ve kullanıcı kodu çalıştıran pod'lar `gVisor` içine alınır. |
| **RULE-OBS-01** | `[CRITICAL]` | Observability | JSON yapılandırılmış log ve **OpenTelemetry** `trace_id` yayılımı (HTTP/Kafka/RabbitMQ) ile P50/P95/P99 metrik izlemesi zorunludur. |
| **RULE-JAVA-01** | `[STANDARD]` | Java 25 | Küçük *utility*/script dosyalarında `import module java.base;` (JEP 511), DTO'larda immutable `record` tercih edilir. |
| **RULE-GOV-01** | `[BLOCKER]` | AI Sandbox | Ajanlar yerleşik framework güvenliğini atlayamaz; **gVisor/microVM**, **mTLS**, kısa ömürlü `setup token` ve **PR + insan onayı (Dev/SecOps/DevOps)** ile çalışır. |
| **RULE-GOV-02** | `[STANDARD]` | Spec-Driven AI | Doğaçlama prompt yerine **`Spec -> Plan -> Build -> PR`** akışı işletilir; yapısal kurallar Checkstyle/linter'a bırakılır ve runner'lar merkezi **MCP + Knowledge Base** ile beslenir. |

## Bölüm 3: CMMI Seviye 4 Nicel Süreç ve Kalite Kontrol Matrisi

| Süreç / Risk Alanı | CMMI 4 Nicel Kalite Metriği | Hedef / Kontrol Sınırı (UCL/LCL) | Otomatik Doğrulama (CI / Runtime) |
| --- | --- | --- | --- |
| **Sınır İzolasyonu & Yetki (`DB-05`, `SEC-06`)** | OWASP API3 (BOPLA) & API5 (BFLA) zafiyet yoğunluğu | `0` kritik/yüksek bulgu | ArchUnit, Semgrep, OWASP ZAP (DAST), SecOps PR kapısı |
| **Sözleşme Kararlılığı (`DB-05`, `DB-08`)** | Şema değişikliği kaynaklı API *Breaking Change Rate* | `0` plansız kırılma / sürüm | `oasdiff`, Schema Registry, Expand & Contract lint |
| **ORM & Havuz Sağlığı (`DB-05`, `DB-07`)** | Uç başına SQL adedi & HikariCP/PgBouncer doygunluğu | Sabit `O(1)` sorgu; `HHH90003004 = 0`; Havuz `< %70` | Datasource-Proxy, Hibernate Stats, Prometheus APM |
| **Go & Eşzamanlılık (`CONC-01..06`)** | Veri yarışı, açık cursor ve goroutine sızıntı sayısı | `0` race; `0` açık `sql.Rows`; kararlı goroutine grafiği | `go test -race`, `golangci-lint` (`sqlclosecheck`, `rowserrcheck`) |
| **Mesajlaşma & Idempotency (`DIST`, `KAFKA`, `REDIS`)** | Kayıp olay oranı, `XPENDING` yaşı ve mükerrer finansal işlem | `0` kayıp mesaj; `0` çift iade/ödeme; işlem P99 `< SLA` | Consumer lag alarmları, `XAUTOCLAIM` & DLQ sayaçları, DB unique key |
| **Medya & Kriptografi Yükü (`DIST-02`, `SEC-07`)** | Pod başına RAM/CPU pik varyansı | Dosya yükleme ve liste uçlarında OOM / CPU spike olmaması | K8s HPA metrikleri, S3 doğrudan yükleme doğrulaması |
| **AI Ajan Yönetişimi (`GOV-01..02`)** | PR başına linter ihlali & üretim hata kaçış oranı | `%0` doğrudan `main` commit; `%100` Spec + CI + HITL onayı | Checkstyle, Branch Protection, Sandbox WORM denetim izi |

## Bölüm 4: Master PR Gate & Self-Review Kontrol Listesi

1. **Transaction & Session:** `@Transactional` Controller yerine harici çağrılan ilk `public` Service metodunda mı, içinde e-posta/HTTP çağrısı yok mu ve DB `session` istek bazlı mı?
2. **DTO, Projection & Export:** `open-in-view=false` ayarlı mı, okuma uçlarında **DTO Projection** kullanılmış mı, DTO'larda döngüsel referans veya iç katmanda `LocalDTO` yok mu; CSV export'ta açık Admin yetkisi + UTC tarih + streaming yazıcı var mı?
3. **Go, Rust & FastAPI:** Go'da `defer rows.Close()`, `rows.Err()`, SQL `LIMIT`, HTTP timeout, dinamik döngülerde Semaphore ve paralel çağrılarda `errgroup.WithContext` var mı; FastAPI/Tokio event loop bloklanmaktan korunmuş mu?
4. **Gerçek Idempotency & Mesajlaşma:** İade/ödeme/webhook/consumer uçları DB durum/ID kontrolü ve sunucu tutar doğrulaması yapıyor mu; kampanya kuyruğu işlem bildirimlerinden izole mi ve kalıcı akışlarda Pub/Sub yerine Stream (`XAUTOCLAIM`) / Quorum Queue / Kafka (KRaft + DLQ) seçilmiş mi?
5. **Medya, Bekleme Odası & Havuzlama:** Ağır yüklemeler (~50 MB/sn) S3/MinIO Pre-signed URL'e yönlendirilmiş mi, yüksek talepli satışlarda botlara karşı Sanal Bekleme Odası var mı ve autoscaling önünde `PgBouncer` konumlandırılmış mı?
6. **Zero-Trust Auth & Kriptografi:** Şifre sıfırlamada `404` *user enumeration* ve log'a `reset URL`/kart/token basılması engellenmiş mi; tarayıcıda token tutulmaması (BFF + CSRF), JWKS `aud` kontrolü (`401` vs `500`) ve listelerde **lazy decryption** uygulanmış mı?
7. **K8s Runtime & Spec-Driven AI:** Production imajı derleyicisiz (JRE/distroless) mi, `livenessProbe` harici DB'den ayrılmış mı, dış kod çalıştıran pod'lar `gVisor` içinde mi ve AI değişiklikleri `Spec -> Plan -> Build -> PR` + insan onayından geçti mi?

## Ek A: CMMI 4 Kural İstisnası (Tailoring) için Resmi ADR Şablonu

Markdown

```
### ADR-XXXX: [RULE-ID / Kural Adı] İstisna Talebi
- **Durum:** Önerildi / Onaylandı
- **Kapsam:** [Servis / Modül / Endpoint]
- **Gerekçe:** [Standart kural neden bu bağlamda orantısız maliyet üretiyor?]
- **Risk ve Telafi Kontrolleri:** [Örn: PII/yetki/bakiye alanı yok, iç ağ, açık allowlist aktif]
- **İzlenecek CMMI 4 Metriği:** [Örn: OWASP API3 = 0, Breaking Change Rate = 0]
- **Gözden Geçirme Tarihi:** [YYYY-AA-GG]
```
