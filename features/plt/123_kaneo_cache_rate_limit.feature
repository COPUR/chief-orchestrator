@UC-PLT-78 @PLT-FS-29 @PLT-F123 @RULE-REDIS-01 @RULE-DIST-01 @RULE-SEC-01
Feature: Shared Redis read-through cache and token-bucket rate limiter for Kaneo
  As the platform orchestrator
  I want a shared Redis read-through cache with single-flight, write-epoch invalidation, and a shared token bucket
  So that all workers share one Kaneo rate budget, honour Retry-After across processes, and never leak API keys to Redis.

  Scenario: Repeated reads hit cache, writes invalidate, and slow reads never overwrite newer writes
    Given a Redis-backed kaneo_cache transport
    When workers perform repeated reads, concurrent misses, and writes
    Then reads hit cache, concurrent misses coalesce into one upstream call, and writes invalidate stale reads

  Scenario: Shared token bucket and Retry-After coordinate across processes while failing closed when Redis is down
    Given two worker processes sharing one kaneo_cache namespace
    When they call Kaneo or encounter HTTP 429 or Redis downtime
    Then the shared token bucket and Retry-After are enforced, writes are never retried, and downtime raises CacheUnavailable
