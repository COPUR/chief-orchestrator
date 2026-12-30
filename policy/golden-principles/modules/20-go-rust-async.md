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

description: v4.0 Concurrency safety, bounded Go goroutines (semaphore/errgroup), Rust Axum/Tokio, FastAPI event loop, HTTP client timeouts, SIGTERM shutdown, ShedLock, and Java 25 JEP 511. globs:
- "/*.go"
- "/go.mod"
- "/*.rs"
- "/Cargo.toml"
- "/*.py"
- "/pyproject.toml"
- "/Async.java"
- "/Scheduler.java"
- "/Client.java" alwaysApply: false
# Concurrency, Bounded Parallelism & Lifecycle Rules (20-go-rust-async v4.0)
- [BLOCKER][RULE-CONC-01] Paylaşılan Bellekte Thread-Safety, Lokal Akışta Yalınlık:
- Go HTTP goroutine'lerinde korumasız standart map okuma/yazması recover() ile yakalanamayan fatal error fırlatıp pod'u çökertir; paylaşılan durumda sync.RWMutex, sync.Mutex, sync.Map veya atomic kullan (go test -race ./...).
- Spring singleton bean'lerde paylaşılan durum için ConcurrentHashMap veya çoklu pod tutarlılığı için Redis kullan. Eşzamanlı erişim olmayan sıralı (sequential) lokal değişkenlerde ise kilit maliyeti yaratmamak için standart map/HashMap kullan.
- [BLOCKER][RULE-CONC-02] Zorunlu HTTP Timeout & Resilience: http.Get gibi timeout=0 varsayılan istemcileri kullanma (40.000 birikmiş goroutine ve CPU context switch kilitlenmesi yaratır). Açık timeout, context.WithTimeout, yalnızca idempotent çağrılarda Exponential Backoff + Full Jitter retry ve Circuit Breaker tanımla.
- [BLOCKER][RULE-CONC-03] Event Loop Bloklamama (FastAPI & Rust/Axum): FastAPI async def içinde senkron I/O (requests, psycopg2, time.sleep) çağırma (httpx.AsyncClient + await kullan veya ucu def yap). Rust Tokio'da ağır CPU/kripto işlerini tokio::task::spawn_blocking havuzuna taşı ve .unwrap() yerine tipli IntoResponse dön.
- [CRITICAL][RULE-CONC-04] Graceful Shutdown & Kalıcı Kuyruk: K8s SIGTERM -> SIGKILL geçişinde kaybolmaması gereken işleri BackgroundTasks veya başıboş goroutine yerine kalıcı mesaj kuyruğuna (RabbitMQ, Kafka, Redis Streams) devret.
- [CRITICAL][RULE-CONC-05] Dağıtık @Scheduled Kilitleri: Çoklu pod ortamında aynı işin 3 pod'da birden çalışıp müşteriye 3 kez iptal maili atmasını önlemek için ShedLock veya K8s CronJob (concurrencyPolicy: Forbid) + monitoring kullan.
- [BLOCKER][RULE-CONC-06] Sınırlı Goroutine (Semaphore) ve errgroup.WithContext: DB/kuyruktan dönen dinamik satır sayısı (ör. 1M kayıt) kadar sınırsız goroutine açma; Semaphore / Worker Pool ile üst sınır koy. Paralel downstream servis çağrılarında ham error channel yerine iptal yayılımı sağlayan errgroup.WithContext kullan.
- [STANDARD][RULE-JAVA-01] Java 25 Modül İmportu (JEP 511): Küçük utility ve script dosyalarında 54 paketi kapsayan import module java.base; bildirimini tercih et; büyük domain modüllerinde açık importları koru.
