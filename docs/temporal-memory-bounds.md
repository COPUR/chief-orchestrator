# Temporal Server Memory Bounds and Audit Log Streaming (PLT-792)

This document defines the memory and history-cache bounds for the production (`compose.yml`) and acceptance (`compose.acceptance.yml`) Temporal server deployments (`temporalio/server:1.32.2`), along with the bounded-memory streaming guarantees for intake and Kaneo audit logs.

## 1. Container and Go Runtime Bounds

Both `compose.yml` (`temporal` service) and `compose.acceptance.yml` (`acc-temporal` service) enforce:

| Setting | Value | Rationale |
|---|---|---|
| `mem_limit` | `448m` | Hard cgroup memory ceiling per Temporal server container |
| `GOMEMLIMIT` | `350MiB` | Soft Go GC target (~78% of `mem_limit`), leaving ~98 MiB headroom for Go runtime and OS overhead to avoid OOM kills |
| `cpus` | `1.0` | Bounded CPU share |
| `NUM_HISTORY_SHARDS` | `4` | Keeps per-shard cache multiplier small (4x) |
| `SQL_MAX_CONNS` / `SQL_MAX_IDLE_CONNS` | `8` / `4` | Bounds primary persistence connection pool memory |
| `SQL_VIS_MAX_CONNS` / `SQL_VIS_MAX_IDLE_CONNS` | `4` / `2` | Bounds visibility persistence connection pool memory |
| `DYNAMIC_CONFIG_FILE_PATH` | `config/dynamicconfig/development-sql.yaml` | Loads verified history-cache caps at runtime |

## 2. Temporal History-Cache Dynamic Configuration (`temporalio/server:1.32.2`)

Every key below is supported by Temporal server `1.32.2` and configured in `config/dynamicconfig/development-sql.yaml`:

| Dynamic Config Key | Value | Default | Scope & Effect |
|---|---|---|---|
| `history.cacheInitialSize` | `32` | `128` | Initial mutable-state cache capacity per shard |
| `history.cacheMaxSize` | `64` | `512` | Max mutable-state entries cached per shard (4 shards x 64 = 256 host max) |
| `history.cacheTTL` | `15m` | `1h` | TTL for idle mutable-state cache entries |
| `history.eventsCacheInitialSize` | `32` | `128` | Initial history-events cache capacity per shard |
| `history.eventsCacheMaxSize` | `64` | `512` | Max history-events entries cached per shard (4 shards x 64 = 256 host max) |
| `history.eventsCacheTTL` | `15m` | `1h` | TTL for idle history-events cache entries |

## 3. Automated Validation

`src/orchestrator/temporal_memory_audit.py` validates:
- Both `compose.yml` (`temporal`) and `compose.acceptance.yml` (`acc-temporal`) define positive `mem_limit`, `GOMEMLIMIT` strictly below `mem_limit` (at most 90% of `mem_limit`), `NUM_HISTORY_SHARDS`, `DYNAMIC_CONFIG_FILE_PATH`, and a read-only dynamicconfig mount.
- `config/dynamicconfig/development-sql.yaml` defines all six supported history-cache keys with `initial <= max`, `max <= 512`, `num_shards * max <= 1024`, positive bounded TTLs (`<= 1h`), and no unrecognized `history.*Cache*` keys.

## 4. Bounded-Memory Audit Log Streaming

Both `IntakeStore` (`src/orchestrator/intake/store.py`) and Kaneo assignment audit (`src/orchestrator/kaneo_assign.py`) use streaming and bounded backward reads from `src/orchestrator/temporal_memory_audit.py`:
- **Append (`_last_hash`)**: seeks backward from EOF in fixed-size chunks instead of loading the entire file.
- **Verification (`verify_audit` / `verify_audit_chain`)**: streams line-by-line in O(1) memory, detects tampered entries and partial/truncated final lines, and preserves the exact existing hash-chain format.
- **Recent reads (`recent_audit`)**: reads backward in bounded chunks to return the most recent `limit` records without loading full history.
