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

description: v4.0 Distributed rate limiting, S3 pre-signed uploads, anti-bot waiting rooms, true idempotency, RabbitMQ Quorum/Priority queues, Kafka 4 KRaft/DLQ, and Redis Streams/Cache. globs:
- "/kafka.*"
- "/rabbit.*"
- "/redis.*"
- "/stream.*"
- "/consumer.*"
- "/producer.*"
- "/listener.*"
- "/webhook.*"
- "/payment.*"
- "/cancel.*"
- "/upload.*" alwaysApply: false
# Messaging, Redis, Idempotency & High-Traffic Rules (30-kafka-rabbitmq-redis v4.0)
- [CRITICAL][RULE-DIST-01] Merkezi Redis Rate Limiting: Çoklu replika tutarlılığı için sayaçları TTL'li merkezi Redis anahtarlarında (userID + endpoint) atomik Lua script ile tut (429 + Retry-After). Load Balancer katmanına doğrudan DB bağlama.
- [CRITICAL][RULE-DIST-02] Doğrudan S3/MinIO Yükleme & CDN: Yüksek hacimli medya yüklemelerini (ör. 50 MB/sn fotoğraf trafiği) API pod RAM'inden geçirme; Pre-signed URL ile doğrudan S3/MinIO'ya yükle, işlemeyi kuyruk + worker'a devret, okumaları CDN + WebSocket/SSE ile sun.
- [CRITICAL][RULE-DIST-03] Sanal Bekleme Odası & Zaman Penceresi: Yüksek talepli biletleme/satışlarda botların tüm koltukları TTL kilidiyle bloke etmesini önlemek için Pending List / Sanal Bekleme Odası kur. Süreli anket/oylama uçlarında sunucu bitiş zamanını ve dağıtık kilidi doğrula.
- [BLOCKER][RULE-DIST-04] Gerçek Idempotency & Sunucu Tutar Doğrulaması: Aynı isteğe yalnızca 200 OK dönüp arka planda 10 kez para iadesi (Refund) geçmek (sahte idempotency) yasaktır. Tüm ödeme, iade (orders/cancel), webhook ve consumer uçlarında DB durum/benzersiz ID kontrolü yap; iade tutarını (amount) istemci payload'ından değil sunucu kaydından oku.
- [CRITICAL][RULE-DIST-05] RabbitMQ Topolojisi & Kuyruk Açlığı Koruması: Producer daima Exchange'e (Work, Fanout, Direct, Topic) yazar. Manual ACK, QoS (prefetch_count), Quorum Queue ve DLX kullan. Milyonluk pazarlama kampanyalarının OTP/sipariş bildirimlerini ezmesini (queue starvation) önlemek için Priority Queue / izole kuyruklar ve çoklu SMS sağlayıcı fallback kur.
- [BLOCKER][RULE-KAFKA-01..04] Kafka 4 (KRaft) Standartları: ZooKeeper'sız Strimzi + KRaft, sıralama için tutarlı partition key, kesintisiz ölçeklenme için Cooperative Sticky rebalance, min.insync.replicas >= 2, enable-auto-commit=false + manual_immediate, DB Inbox idempotency ve partition bloklamayan @RetryableTopic -> @DltHandler (DLQ) uygula.
- [BLOCKER][RULE-REDIS-01..02] Redis Streams vs. Pub/Sub & Cache Disiplini: "Mesaj kaybolursa biri zarar görür mü?" sorusunun yanıtı evet ise (ör. Stripe ödeme webhook'u) dinleyici yokken mesaj yutan Pub/Sub yerine Redis Streams (XADD, MAXLEN ~, XREADGROUP >, XACK ve çöken worker işlerini kurtaran periyodik XAUTOCLAIM) kullan. Cache'te zorunlu TTL (SETEX), client error handler, çakışmasız namespace (service:user:id) ve Cache Invalidation uygula.
