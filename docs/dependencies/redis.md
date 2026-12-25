# Redis Dependency & Release-Notes Record (PLT-182 / UC-PLT-78)

## Pinned Versions
- **Container Image:** `redis:8.12.2-alpine@sha256:7c001f908c1ff6b7cb87fabf75dce17abea4de0f4a4a1e26d94a43a7c2a4ddb2`
- **Python Client:** `redis==8.2.1` (pinned in `requirements.txt`)

## Release Notes Review
- **New Features:** Redis 8.x provides atomic Lua `EVAL` scripting for shared token-bucket rate limiting and epoch-fenced read-through caching; `redis-py` 8.2.1 aligns with Redis 8.x.
- **Breaking Changes & Deprecations:** Reviewed; our cache/rate-limiter uses explicit positive socket timeouts and never stores API keys in Redis (`RULE-CONC-02`, `RULE-DIST-01`, `RULE-SEC-01`).
- **License:** Redis 8.x dual-licensed (AGPLv3 / RSALv2 / SSPLv1); `redis-py` MIT.
- **Adoption:** Disabled-by-default shared Kaneo read-through cache and rate limiter (`RULE-REDIS-01`, `RULE-REDIS-02`).
