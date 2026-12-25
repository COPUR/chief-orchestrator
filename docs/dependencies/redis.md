# Redis Dependency & Release-Notes Record (PLT-180 / UC-PLT-76)

## Pinned Versions
- **Container Image:** `redis:8.12.2-alpine@sha256:7c001f908c1ff6b7cb87fabf75dce17abea4de0f4a4a1e26d94a43a7c2a4ddb2`
- **Python Client:** `redis==8.2.1` (pinned in `requirements.txt`)

## Release Notes Review
- **New Features:** Redis 8.x consolidates core data structures with AOF persistence (`appendonly yes`, `appendfsync everysec`) and improved memory efficiency; `redis-py` 8.2.1 aligns with Redis 8.x RESP3/RESP2 commands and explicit socket timeouts.
- **Breaking Changes:** Reviewed Redis 8.x and `redis-py` 8.x breaking changes; our usage is limited to authenticated loopback `PING` / key-value operations with explicit timeouts (`RULE-CONC-02`).
- **Deprecations:** No deprecated commands or legacy auth flags are used; passwords are mounted via `/run/secrets/redis-password` (never passed in compose command args).
- **License:** Redis 8.x dual-licensed (AGPLv3 / RSALv2 / SSPLv1); `redis-py` is MIT licensed. Compatible with internal platform infrastructure.

## Adoption Rationale
- Adopted as a disabled-by-default, loopback-only (`127.0.0.1`), AOF-persisted, password-protected VM service for platform caching and coordination (`RULE-REDIS-01`, `RULE-REDIS-02`, `RULE-SEC-01`).
