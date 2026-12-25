# Redis Dependency & Release-Notes Record (PLT-181 / UC-PLT-77)

## Pinned Versions
- **Container Image:** `redis:8.12.2-alpine@sha256:7c001f908c1ff6b7cb87fabf75dce17abea4de0f4a4a1e26d94a43a7c2a4ddb2`
- **Python Client:** `redis==8.2.1` (pinned in `requirements.txt`)

## Release Notes Review
- **New Features:** Redis 8.x provides atomic Lua `EVAL` scripting and AOF persistence; `redis-py` 8.2.1 aligns with Redis 8.x.
- **Breaking Changes & Deprecations:** Reviewed; our distributed lock uses atomic `EVAL` scripts with explicit positive socket timeouts (`RULE-CONC-02/04/05`).
- **License:** Redis 8.x dual-licensed (AGPLv3 / RSALv2 / SSPLv1); `redis-py` MIT.
- **Adoption:** Disabled-by-default distributed lock with monotonic fencing tokens (`RULE-REDIS-01`, `RULE-REDIS-02`, `RULE-SEC-01`).
