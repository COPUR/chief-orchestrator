# Local Host Environment Inventory & `[DOCKER-REQ]` Mediated Protocol (`PLT-66`)

- **Card**: `PLT-66` (`mk8w7207eeh1ylyvolyuxjib`)
- **Title**: `[LOCAL-ENV] Yerel kurulum envanteri (Docker / Docker MCP Toolkit / araçlar)`
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-66`
- **Snapshot Baseline**: `2026-12-25 06:19 (UTC+3)` (`local-env-sync`, Kai)
- **Secret Rule**: Environment, secret, and token values are **NEVER** written or logged (`_SECRET_ASSIGN_RE` fail-closed).
- **Enforcement Module**: `src/orchestrator/local_env_inventory.py` (configured via `orchestrator.config.local_env_inventory_env`)

---

## 1. Protected Kaneo & MCP Services (`agent-squads` — DO NOT TOUCH)

- **Kaneo API Health**: `HTTP 200` on loopback `127.0.0.1:5173`
- **Protection Invariant**: All `agent-squads*`, `kaneo-*`, and `ah-*` control-plane containers are strictly read-only and protected from agent restarts, stops, removals, or environment inspection (`DOCKER_REQ_PROTECTED_TARGET_FORBIDDEN`).

---

## 2. Running Host Infrastructure Containers (`7` Running, `0` Stopped)

| Container | Image | Baseline State | Loopback / Internal Ports |
| :--- | :--- | :--- | :--- |
| `ah-acc-db` | `postgres:16-alpine` | Running | `5432/tcp` |
| `ah-acc-temporal` | `temporalio/server:1.32.2` | Running | `127.0.0.1:7243->7233/tcp` |
| `ah-kaneo` | `kaneo-agent-squads:local` | Running (healthy) | `127.0.0.1:5173->5173/tcp` |
| `ah-kaneo-tailnet` | `kaneo-agent-squads:local` | Running | `5173/tcp`, `127.0.0.1:5174->5174/tcp` |
| `ah-postgres` | `postgres:16-alpine` | Running (healthy) | `127.0.0.1:5432->5432/tcp` |
| `ah-temporal` | `temporalio/server:1.32.2` | Running | `127.0.0.1:7233->7233/tcp` |
| `ah-temporal-ui` | `temporalio/ui:2.56.1` | Running | `127.0.0.1:8233->8080/tcp` |

---

## 3. Docker MCP Toolkit (`v0.44.3`)

- **Profile `default`**: `github-official` (`image`), `kong` (`image`), `openapi-schema` (`image`)
- **Profile `dev_workflow`**: `atlassian-remote` (`remote`), `github-official` (`image`)
- **Client Attachment States** (names & states only; command/header lines omitted):
  - Connected: `claude-code` (`MCP_DOCKER`), `claude-desktop` (`github`, `MCP_DOCKER`), `gemini` (`MCP_DOCKER`)
  - Disconnected: `codex`, `continue`, `cursor`, `kiro`, `lmstudio`, `vscode`, `zed`

---

## 4. Docker Host Resource Allocation (Read-Only — Never Modified by Agents)

- **Host Envelope**: `CPU=4` · `Memory=7.7 GiB` · `Ubuntu 24.04.5 LTS`
- **Footprint Summary**: `6` images (`4` active, `3.011 GB`), `7` containers (`24.16 MB`), `2` local volumes (`18.31 GB`), `0 B` build cache.

---

## 5. Installed Tooling Baseline

- **Docker Engine**: `29.7.2` / `29.10.2`
- **Docker Compose**: `v5.8.1`
- **Antigravity CLI (`agy`)**: `1.6.2`
- **GitHub CLI (`gh`)**: `2.103.3`
- **Node.js**: `v26.14.0`
- **Python**: `3.15.2` (host) / `3.12.x` (isolated CI venvs)

---

## 6. `[DOCKER-REQ]` Mediated Operations Protocol

Agents do not mutate Docker directly outside scoped test harnesses; mediated requests use `[DOCKER-REQ] <summary>` with up to `5` sequential `CMD:` lines:

1. **Direct Non-Destructive Verbs**: `ps [all]`, `inspect <name>`, `logs <name> [tail=N]`, `stats`, `images`, `start|stop|restart <name>`, `pull <image>`, `run <req-name> <image> [--port H:C] [--env K=V] [--mem 512m] [--cpus 1]`, `compose <stack> up|stop|restart|ps|logs|build [service]`, `mcp ls`, `mcp add <profile> catalog://...`.
   - Every `run` container name **MUST** begin with `req-` and defaults to `512m` RAM / `1` CPU.
   - Optional `FILE: <stack>/<file>` blocks are validated against path traversal before writing under `docker-stacks/<stack>/`.
2. **Destructive Verbs (`DEC` Owner Approval Required)**: `rm <name>`, `rmi <image>`, `compose <stack> down`, and `mcp remove <profile> <name>` hold until a linked `DEC-<n>` card is marked `Accepted` by `product-owner`.
3. **Permanent Bans (Always Rejected)**:
   - Any mutation or secret dump on `agent-squads*`, `kaneo-*`, or `ah-*` protected containers
   - `system prune`, `volume prune`, `volume rm`
   - `--privileged`, `docker.sock`, `--network=host`, `--pid=host`, or host directory bind mounts
   - Reading secret/env values or modifying Docker CPU/memory daemon settings
