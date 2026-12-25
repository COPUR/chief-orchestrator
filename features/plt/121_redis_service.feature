@UC-PLT-76 @PLT-FS-27 @PLT-F121 @RULE-REDIS-01 @RULE-REDIS-02 @RULE-SEC-01
Feature: Pinned, loopback-only, AOF-persisted, auth-protected VM Redis service
  As the platform squad
  I want a reproducible, idempotent Redis service bound to loopback with AOF persistence and auth
  So that platform components can opt into a secure local Redis instance without exposing secrets.

  Scenario: Setup brings up a healthy pinned Redis container bound to loopback with auth and AOF persistence
    Given deploy/redis/compose.redis.yml and deploy/redis/setup-redis.sh
    When setup-redis.sh runs
    Then the pinned image starts healthy on 127.0.0.1 only
    And unauthenticated PING returns NOAUTH while authenticated PING returns PONG
    And data survives a container restart and rerun is idempotent

  Scenario: Health check reports up then down without leaking password
    Given a running Redis container and password file
    When orchestrator.redis_health.check runs while up and while stopped
    Then it returns ok True when up and ok False without leaking the password when down
