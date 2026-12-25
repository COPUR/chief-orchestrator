---
id: golden-30-kafka-rabbitmq-redis
description: Distributed rate limiting, high-traffic CDN and Redis seat locking, RabbitMQ
  Exchanges and Quorum Queues, Apache Kafka 4 KRaft/Strimzi, non-blocking DLQ, Redis
  Streams (XADD/XREADGROUP/XAUTOCLAIM), and Redis cache hygiene.
paths:
- '**/*kafka*.*'
- '**/*rabbit*.*'
- '**/*amqp*.*'
- '**/*redis*.*'
- '**/*cache*.*'
- '**/*stream*.*'
- '**/*consumer*.*'
- '**/*producer*.*'
- '**/*listener*.*'
- '**/*webhook*.*'
- '**/*ratelimit*.*'
- '**/strimzi/**/*.yml'
- '**/strimzi/**/*.yaml'
- '**/rabbitmq/**/*.yml'
- '**/rabbitmq/**/*.yaml'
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

# Messaging, Event Streaming, Redis & Traffic Buffering Rules (`kafka-rabbitmq-redis`)

## 1. Merkezi Rate Limiting ve Yüksek Trafik Tamponlama
- **`[CRITICAL][RULE-DIST-01]` Atomik Redis Rate Limiting:**
  - Çoklu pod tutarlılığı için sayaçları pod belleğinde değil merkezi **Redis** üzerinde tut. `GET` + `INCR` yarış durumunu ve unutulan `EXPIRE` riskini önlemek için **atomik Redis Lua script** (Sliding Window, Token Bucket veya GCRA) kullan.
  - Anahtarı düşük kardinaliteli şablonla kur (`rl:<route_template>:<userID>`; anonim trafikte yalnızca güvenilir proxy arkasından doğrulanan istemci IP'si). Limit aşımında `429 Too Many Requests` + `Retry-After` dön; Redis kesintisi için `fail-open` / `fail-closed` stratejisini açıkça belirle.
- **`[CRITICAL][RULE-DIST-02]` Trafik Tamponlama, CDN ve Rezervasyon Kilitleri:**
  - Yoğun okunan statik verileri (ör. etkinlik/koltuk haritası varlıkları) **CDN** üzerinde cache'le; canlı durum değişimlerini **WebSocket** veya **SSE** ile aktar. Sıcak anahtar düşüşlerinde (*Cache Stampede*) **Singleflight** veya *stale-while-revalidate* uygula.
  - Ağır yazma işlerini (fotoğraf işleme, dışa aktarım) kuyruk ve ayrı worker havuzlarıyla asenkronlaştır.
  - Biletleme/koltuk tahsisinde sahte yükü elemek için *pending* sırası ve sahiplik token'lı Redis TTL kilidi (`SET lock:seat:<id> <uuid> NX PX 600000` + Lua kontrollü silme) uygula; nihai tekilliği DB `UNIQUE` kısıtıyla koru.

## 2. RabbitMQ Topolojisi ve Dayanıklılık
- **`[BLOCKER][RULE-DIST-03]` Exchange Zorunluluğu ve Publisher Confirms:**
  - Producer doğrudan kuyruğa değil her zaman bir **Exchange**'e yazmalıdır: iş paylaşımı için *Work Queue*, çoklu kopya dağıtımı için *Fanout*, tam anahtar eşlemesi için *Direct*, desen eşleme (`*` / `#`) için *Topic Exchange* seç.
  - Broker onayını doğrulamak için **Publisher Confirms** (`correlated`) ve `mandatory=true` kullan.
- **`[CRITICAL][RULE-DIST-04]` Quorum Queue, Manual ACK ve DLX:**
  - Yüksek erişilebilirlik gereken iş kuyruklarında **Quorum Queue** (`x-queue-type: quorum`, en az 3 node Raft) kullan; *Classic Mirrored Queue* kullanma.
  - Kuyrukları `durable=true`, `TTL`, `x-max-length`, **DLX (`x-dead-letter-exchange`)**, sonsuz döngüyü kesen **`x-delivery-limit`** ve bilinçli `x-overflow` (`reject-publish` / `reject-publish-dlx`) ile tanımla. Consumer'da `autoAck=false` (**Manual ACK**) ve OOM önleyici sınırlı **`prefetch_count` (QoS)** zorunludur.
- **`[CRITICAL][RULE-DIST-05]` Kuyruk İzolasyonu, Sağlayıcı Fallback ve Idempotency:**
  - Toplu pazarlama gönderimlerinin kritik OTP/ödeme bildirimlerini ezmesini veya düşürmesini önlemek için **ayrı kuyruk ve worker havuzları (Bulkhead)** ya da sınırlı seviyeli **Priority Queue** (`x-max-priority: 1..5`) kullan. Bildirim servisini çoklu replika çalıştır ve SMS/e-posta sağlayıcı kesintilerine karşı ikincil sağlayıcı **fallback** mekanizması kur.
  - *At-least-once* teslimat nedeniyle tüm consumer, sipariş iptal/iade (`refund`, `inventory release`) ve webhook uçlarını **idempotent** tasarla; webhook'larda ham gövde **HMAC imzası** ve **timestamp replay penceresi** doğrula.

## 3. Apache Kafka 4+ (KRaft, Sıralama ve Non-Blocking DLQ)
- **`[CRITICAL][RULE-KAFKA-01]` KRaft, Partition Key ve Rebalance:**
  - Kubernetes üzerinde Kafka 4+ kurulumlarını ZooKeeper olmadan **KRaft** (`KafkaNodePool` controller quorum) ve **Strimzi** CRD'leri ile yönet.
  - Sıralama gereken olaylarda aynı varlık için tutarlı **`partition key`** (`orderId`, `userId`) gönder; consumer gruplarında kesintisiz ölçeklenme için **`CooperativeStickyAssignor`** kullan.
- **`[BLOCKER][RULE-KAFKA-02]` ISR Dayanıklılığı ve Manuel Offset Commit:**
  - Kritik topic'lerde `replication.factor >= 3`, `min.insync.replicas >= 2` ve producer `acks=all` kullan.
  - Consumer'da `enable.auto.commit=false` ve `AckMode.MANUAL_IMMEDIATE` ayarla; `acknowledge()` çağrısını yalnızca iş mantığı ve DB kaydı tamamlandıktan sonra yap. Poll thread içinde `max.poll.interval.ms` süresini aşacak bloklayıcı bekleme yapma.
- **`[BLOCKER][RULE-KAFKA-03]` Çift Taraflı Idempotency:** Producer `enable.idempotence=true` açık olmalı; consumer işlenen `event_id` bilgisini iş verisiyle **aynı DB transaction'ında** `UNIQUE` kısıtlı inbox tablosuna yazmalıdır.
- **`[CRITICAL][RULE-KAFKA-04]` Retry Topic ve Poison Pill / DLQ:**
  - Bozuk mesajların (ör. `12,50` sayı parse hatası) partition'ı tıkamasına izin verme. `ErrorHandlingDeserializer` ve `@RetryableTopic` ile kademeli retry topic'lerine aktar; limit dolduğunda orijinal topic, partition, offset, deneme sayısı ve hata tipini header'larda tutarak **DLQ (`<topic>-dlq`)** topic'ine yönlendir (`@DltHandler` ile alarm üret). Kalıcı validasyon/parse hatalarını doğrudan DLQ'ya gönder.

## 4. Redis Streams ve Cache Hijyeni
- **`[BLOCKER][RULE-REDIS-01]` Pub/Sub Yasağı ve Redis Streams:**
  - Worker kapalıyken mesajı sıfır aboneye atıp yok eden `PUBLISH/SUBSCRIBE` yapısını ödeme, Stripe webhook veya fatura akışlarında kullanma. Kalıcı log yapısındaki **Redis Streams** (`XADD <stream> MAXLEN ~ <limit> * ...`) ve uygun AOF kalıcılığını kullan.
- **`[CRITICAL][RULE-REDIS-02]` Consumer Group, `XACK` ve `XAUTOCLAIM`:**
  - Her bağımsız iş kolu (abonelik aktivasyonu, faturalama vb.) için ayrı `Consumer Group` (`XREADGROUP ... >`) aç ve bitişte `XACK` gönder. Çöken worker'ların `XPENDING` listesinde bıraktığı onaylanmamış işleri periyodik **`XAUTOCLAIM`** döngüsüyle kurtar; maksimum deneme aşımını karantina stream'ine ayır ve event ID bazlı idempotency uygula.
- **`[CRITICAL][RULE-REDIS-03]` Cache Hijyeni:**
  - Her cache kaydına `SET ... EX` / `SETEX` ile **TTL (+ rastgele jitter)** ver, ad alanı standardı (`<servis>:<varlık>:<id>:v1`) kullan, çok alanlı nesnelerde `Hash` (`HSET`/`HMGET`) tercih et, canlıda `KEYS *` yerine **`SCAN`** kullan ve veri güncellendiğinde **Cache Invalidation** uygula. Çoklu pod'da değişen fiyat/bakiye verileri için pod-yerel Caffeine yerine merkezi Redis kullan ve ödeme anında DB doğrulaması yap.
