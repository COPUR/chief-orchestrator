---
id: golden-20-go-rust-async
description: Concurrency safety, Go goroutines and race detection, Rust Axum/Tokio
  non-blocking tasks, FastAPI async event loop, HTTP client timeouts, retries/circuit
  breakers, Kubernetes SIGTERM graceful shutdown, ShedLock scheduled tasks, and Java
  25 ergonomics.
paths:
- '**/*.go'
- '**/go.mod'
- '**/*.rs'
- '**/Cargo.toml'
- '**/*.py'
- '**/pyproject.toml'
- '**/*Async*.java'
- '**/*Scheduler*.java'
- '**/*Client*.java'
- '**/*Config*.java'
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

# Concurrency, Async Runtimes, Resilience & Lifecycle Rules (`go-rust-async`)

## 1. Thread-Safety ve Bellek İçi Durum (State)
- **`[BLOCKER][RULE-CONC-01]` Eşzamanlı Veri Yapıları ve Stateless Servisler:**
  - **Go:** HTTP handler ve middleware'ler her istekte ayrı goroutine çalıştırır. Standart `map` üzerinde korumasız eşzamanlı okuma/yazma, `recover()` middleware'inin **yakalayamadığı** `fatal error: concurrent map read and map write` fırlatarak pod'u çökertir. Paylaşılan durumda `sync.RWMutex`, `sync.Mutex`, `sync.Map` veya `sync/atomic` kullan. Başlatılan her goroutine `ctx.Done()` ile sonlanabilmeli ve testler **`go test -race ./...`** ile koşulmalıdır.
  - **Spring:** Varsayılan `singleton` bean'lerde kullanıcı/istek bazlı mutable state (`HashSet`/`HashMap`) tutma. Yalnızca pod-yerel salt okunur/toleranslı önbellek için `ConcurrentHashMap`/Caffeine, çoklu replika tutarlılığı gereken kupon/sayaç/fiyat verileri için merkezi **Redis** kullan. Virtual Threads aktifken dış kaynak eşzamanlılığını `Semaphore` / Bulkhead ile sınırla.
- **`[BLOCKER][RULE-CONC-02]` Event Loop ve Async Runtime Bloklamama (FastAPI & Rust/Axum):**
  - **FastAPI:** `async def` tanımlı endpoint'ler içinde senkron/bloklayıcı çağrılar (`requests`, `time.sleep`, senkron `psycopg2`, ağır CPU döngüsü) çalıştırma; tek thread'li event loop donar ve Kubernetes probe'ları `context deadline exceeded` ile pod'u yeniden başlatır. `await` destekli istemciler (`httpx.AsyncClient`, `asyncpg`) kullan ya da senkron kütüphane zorunluysa fonksiyonu normal `def` olarak tanımla.
  - **Rust / Axum:** Tokio worker thread'lerini kilitleyecek CPU yoğun işleri (Argon2/bcrypt, büyük kripto/serileştirme) ve senkron FFI/dosya işlemlerini `tokio::task::spawn_blocking` havuzuna taşı. Handler içinde `.unwrap()` / `.expect()` ile panic üretmek yerine tipli hata (`IntoResponse` + RFC 9457 Problem Details) dön.
  - **Dil İçi DB Koruması:** `.go` dosyalarında her `sql.Rows` sonrası `defer rows.Close()` + `rows.Err()`, `.py` dosyalarında modül globali yerine `Depends(get_db)` istek bazlı session disiplinini koru.

## 2. Ağ Dayanıklılığı (Timeouts, Retry, Circuit Breaker)
- **`[BLOCKER][RULE-CONC-03]` Zorunlu HTTP / gRPC Client Timeout Politikası:**
  - Go'nun varsayılan `http.DefaultClient` (`http.Get`, `http.Post`) yapısında `Timeout: 0` (sınırsız) tanımlıdır; dış servis takıldığında on binlerce goroutine birikerek CPU ve belleği tüketir.
  - Go (`http.Client` + `http.Transport`), Spring (`RestClient`/`WebClient`), Python (`httpx.AsyncClient`) ve Rust (`reqwest::Client`) tarafında bağlantı havuzunu paylaşan istemciler oluştur; `Connect`, `TLS Handshake`, `ResponseHeader` ve toplam istek timeout değerlerini açıkça ata ve her çağrıya `context.WithTimeout` geçir.
- **`[CRITICAL][RULE-CONC-04]` Kontrollü Retry, Circuit Breaker ve Bulkhead:**
  - Yalnızca geçici hatalarda (`502`, `503`, `504`, bağlantı kopması) ve **idempotent** işlemlerde **Exponential Backoff + Full Jitter** ile sınırlı (tipik olarak 2–3 deneme) retry uygula. `4xx` hatalarında veya idempotency anahtarı olmayan `POST` çağrılarında otomatik retry yapma.
  - Üçüncü parti servis çağrılarını **Circuit Breaker** ve kaynak izolasyonu (**Bulkhead**) ile koru.

## 3. Yaşam Döngüsü, Shutdown ve Zamanlanmış Görevler
- **`[CRITICAL][RULE-CONC-05]` Kubernetes `SIGTERM` / `SIGKILL` ve Kalıcı Arka Plan İşleri:**
  - Pod kapanırken Kubernetes önce `SIGTERM`, süre dolunca `SIGKILL` gönderir. Kaybı kabul edilemeyen işleri (fatura, e-posta, ödeme bildirimi, medya işleme) FastAPI `BackgroundTasks`, Spring `@Async` bellek kuyruğu, başıboş goroutine veya `tokio::spawn` içinde tutma; **RabbitMQ, Kafka veya Redis Streams** kuyruğuna devret.
  - Sunucularda graceful shutdown (`server.shutdown=graceful`, `http.Server.Shutdown(ctx)`, `axum::serve(...).with_graceful_shutdown(...)`) ve Kubernetes `lifecycle.preStop` trafik tahliye beklemesi tanımla.
- **`[CRITICAL][RULE-CONC-06]` Dağıtık Zamanlanmış Görevler (`@Scheduled`):**
  - Çoklu replikada aynı işin tüm pod'larda tetiklenmesini önlemek için **ShedLock** (`lockAtMostFor`, `lockAtLeastFor`) veya Kubernetes `CronJob` (`concurrencyPolicy: Forbid`) kullan. Sessiz hataları yakalamak için süre, hata sayacı ve *dead-man's switch* alarmı ekle.
- **`[STANDARD][RULE-JAVA-01]` Java 25 Modül İmportu (JEP 511):**
  - Küçük *utility*, CLI ve script dosyalarında `java.base` altındaki çoklu paket importları yerine `import module java.base;` tercih et; büyük çok modüllü domain paketlerinde ad çakışmalarını (`List`, `Date`) önlemek için açık import standardını sürdür.

## Doğrulama Kontrolü
- Go için `go test -race ./...`, `go vet` ve `golangci-lint` (`noctx`, `errcheck`); Python için `ruff check` (`ASYNC` kuralları); Rust için `cargo clippy` kontrollerini çalıştır.
