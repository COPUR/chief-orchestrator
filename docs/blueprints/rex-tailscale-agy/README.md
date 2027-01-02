# Blueprint: Rex + Tailscale + `agy` Session Stack for `chief-orchestrator` (`ORCH-79`)

> **PROJECT TYPE: PLATFORM / INFRASTRUCTURE DESIGN (DOCS & TEMPLATES ONLY — NOTHING INSTALLED)**
> **Stage 6 Install & Validation Loop Status:** `not_started` (`require_owner_approval_for_install: true`, `allow_install_execution: false`).
> Nothing is installed, restarted, or opened on the host until the human owner explicitly approves decisions **D1–D5**.

- **Traceability**: `ORCH-79` / `UC-ORCH-BACKLOG` / `ORCH-FS-BACKLOG` / `ORCH-F-79`
- **Gherkin**: `features/backlog/orch_79.feature`
- **Turkish Summary**: [`OZET.tr.md`](./OZET.tr.md)
- **Templates**: [`templates/init.lua`](./templates/init.lua), [`templates/agy-hooks.json`](./templates/agy-hooks.json), [`templates/chief-status-SKILL.md`](./templates/chief-status-SKILL.md), [`templates/gate-guard.py`](./templates/gate-guard.py)
- **Verifier & Approval Gate**: `src/orchestrator/rex_stack_blueprint.py` (configured via `cfg["rex_stack_blueprint"]` in `src/orchestrator/config.py`)

---

## 1. Read-Only Verification of `Rex`, `agy`, and `Tailscale`

Read-only binary and capability checks were performed with **zero configuration changes, zero service restarts, and zero firewall modifications**:

| Component | Read-Only Verification Method | Observed Capability Baseline | Mutation Performed |
|---|---|---|---|
| **Rex multiplexer** | `which rex` & `rex --help` | Multiplexer CLI present (`new`, `ls`, `run`, `split`, `do` Lua scripting, `send`, `capture`, `kill`, `forward`) | **None (`0` writes)** |
| **Antigravity (`agy`)** | `which agy` & `agy --version` | `agy` CLI `1.6.7` present; supports `PreToolUse` / `Stop` hooks, skills, and isolated workspaces | **None (`0` writes)** |
| **Tailscale** | `which tailscale` & `tailscale --version` | Tailscale `1.106.6` WireGuard mesh client present; supports tailnet-only ACLs and Tailscale SSH | **None (`0` writes)** |
| **Existing Chief Bridge** | `deploy/chiefs/README-agy-in-rex.md` | Existing `agy-in-rex` wrapper pattern routes family runs to `chief-<family>` tabs with fallback to direct `agy` | **None (`0` writes)** |

---

## 2. Architecture Diagram (Mermaid)

```mermaid
flowchart TD
    subgraph Phone["Owner Mobile Plane (Phone over Tailscale)"]
        PhoneRex["Rex Mobile App (Session Inspect & Step-In)"]
        PhoneTg["Telegram Approval Client (D1-D5 & Gate Sign-Off)"]
    end

    subgraph Tailnet["Zero-Open-Port Tailscale Mesh (WireGuard + Owner ACL)"]
        TS["tailscale0 Interface (No Public WAN Ports Open)"]
    end

    subgraph Host["Orchestrator Host (Loopback + Tailnet Bind Only)"]
        RexSrv["Rex Server (init.lua: chief-plt, chief-den, chief-con, chief-opf, chief-msf, chief-lend, chief-cbdc)"]
        Agy["agy + Gemini Chiefs (Isolated Git Worktree per Order)"]
        Guard["PreToolUse gate-guard.py (Fail-Closed Policy & Zero-Port Guard)"]
        StatusSkill["Chief Status Skill & Stop Hook (working / blocked / done)"]
        TgBridge["Telegram Bridge (Masked Digest & Signed Owner Decisions)"]
        Temp["Temporal Orchestrator (Deterministic Workflows & Retries)"]
        Kaneo["Kaneo Backlog Board (System of Record, Loopback MCP)"]
        Gates["Gate A Reviewer + Gate B Independent Verifier"]
    end

    subgraph Validation["Post-Approval Validation Slice (Not Started)"]
        Chatlon["Chatlon Slice (Java 25 LTS + Spring Boot + PostgreSQL + BIAN Control Record)"]
    end

    PhoneRex -->|"Tailscale ACL (Owner Only)"| TS
    PhoneTg -->|"Masked Callback"| TgBridge
    TS -->|"Tailnet Interface Only"| RexSrv
    Temp -->|"Dispatch Order"| RexSrv
    RexSrv -->|"Tab per Run (Keep Last 8)"| Agy
    Agy -->|"PreToolUse"| Guard
    Agy -->|"Stop Hook & Skill"| StatusSkill
    StatusSkill -->|"State & Evidence"| Temp
    StatusSkill -->|"Card Comment & Column"| Kaneo
    TgBridge -->|"Owner Signal"| Temp
    Agy -->|"PR to main only"| Gates
    Gates -.->|"Only After Owner Approves D1-D5"| Chatlon
```

---

## 3. Install and Hardening Checklist (Zero Open Firewall Ports)

> **Hard Invariant**: Zero inbound public/WAN TCP or UDP ports are opened on the host or cloud security group. Wildcard listeners on all interfaces are strictly forbidden (`allow_open_firewall_ports: false`).

1. **Firewall Default-Deny Inbound WAN**:
   - Host firewall (`nftables` / `ufw`) keeps default inbound policy `DROP` / `deny (incoming)` on all public Ethernet/WAN interfaces.
   - No inbound port rules are added for Rex (`7297`), Temporal (`7233`), Kaneo, or PostgreSQL (`5432`).
2. **Loopback & Tailnet-Only Listener Binding**:
   - Internal services (Temporal, Kaneo MCP ports `7100..7107`, PostgreSQL) bind strictly to `127.0.0.1`.
   - Rex server binds strictly to `127.0.0.1` and the host's private `tailscale0` IP (`100.x.y.z`) — never wildcard all-interfaces.
3. **Tailscale ACL Hardening**:
   - Tailnet ACL restricts access to the Rex port (`7297`) and Tailscale SSH exclusively to `autogroup:owner` devices (owner phone and workstation).
   - MagicDNS + Tailscale TLS certificates protect session transport end to end.
4. **Secret Isolation & Vault References**:
   - Secret-bearing environment variables (`*TOKEN*`, `*SECRET*`, `*KEY*`, `*PASSWORD*`) are stripped before `rex run --env` (only `SSH_CONNECTION` and non-secret `CHIEF_*` metadata pass through).
   - Hooks resolve credentials exclusively via vault/keychain secret names (`CHIEF_GATEWAY_TOKEN_SECRET`).
5. **PreToolUse Gate-Guard Enforcement**:
   - `templates/gate-guard.py` blocks firewall-opening commands, wildcard listeners, test skipping, `PR` self-merge/self-approval, and unapproved install scripts before execution.

---

## 4. Templates Included in This Blueprint

| Template File | Purpose | Key Guardrails |
|---|---|---|
| [`templates/init.lua`](./templates/init.lua) | Rex server & session bootstrap for `chief-<family>` | Loopback/tailnet-only bind, 7 chief sessions, last-8 finished tab retention, `working`/`blocked`/`done` status bar, secret env stripping |
| [`templates/agy-hooks.json`](./templates/agy-hooks.json) | `agy` `PreToolUse` + `Stop` hook configuration | Wires `gate-guard.py` on `run_command`/`write_file`/`edit_file` and reports turn completion via vault secret reference |
| [`templates/chief-status-SKILL.md`](./templates/chief-status-SKILL.md) | `agy` skill for `working` / `blocked` / `done` lifecycle | Enforces Kaneo START/PROGRESS/BLOCKED/DONE evidence protocol, Temporal state sync, and zero self-merge/Done move |
| [`templates/gate-guard.py`](./templates/gate-guard.py) | Executable fail-closed `PreToolUse` policy guard | Blocks firewall port opens, wildcard binds, test-skip flags, `gh pr merge`/`--approve`, and unapproved installs |

---

## 5. Operational Runbook (Phone Session Handling & Approvals)

1. **Inspecting a Running Chief from the Phone**:
   - Connect the owner phone to Tailscale -> open the Rex mobile app -> select the tailnet host -> attach to `chief-plt`, `chief-den`, `chief-con`, `chief-opf`, `chief-msf`, `chief-lend`, or `chief-cbdc`.
   - Active run tabs show `[working] <CARD-ID>`; finished tabs drop to an interactive shell (up to 8 retained tabs per family) for read-only inspection or manual recovery.
2. **Handling `working` / `blocked` / `done` Transitions**:
   - **`working`**: Claimed card in isolated worktree (`var/agy-workspaces/<FAMILY>/run-<id>`), RED Gherkin + failing unit test committed first.
   - **`blocked`**: Chief posts structured `BLOCKED` reason + decision options via `chief-status-SKILL.md` -> Temporal pauses workflow and notifies the owner via the masked Telegram bridge.
   - **`done` (PR Ready for Review)**: Chief verifies `coverage >= 85%`, `gitleaks` 0 leaks, pushes feature branch, opens PR to `main`, posts `DONE` evidence comment, and leaves card in `In Review` for Gate A + Gate B (`cicd-agent` owns final merge).
3. **Approving from the Phone**:
   - When a card enters `Decision Needed` or `blocked`, the owner reviews the masked summary on Telegram (or inspects the live tab in Rex mobile) and sends a signed decision signal back to Temporal without opening any inbound ports.
4. **Emergency Halt & Fallback**:
   - Setting `AGY_IN_REX=0` cleanly falls back to direct `agy` subprocess execution without losing Temporal durability.
   - Sending the Temporal halt signal pauses new chief dispatches immediately while preserving in-flight worktrees.

---

## 6. Validation Slice Specification: `Chatlon` (Java 25 Spring Boot + PostgreSQL + BIAN)

Instead of the upstream template's Go sample app, post-approval end-to-end validation uses **`Chatlon`**, a banking-grade **Java 25 LTS + Spring Boot + PostgreSQL** slice governed by our BIAN, TDD, and Gate A/B rules:

- **Runtime & Toolchain**: **Java 25 LTS** (never Java 26), Spring Boot 3.5+/4.x, PostgreSQL 18 (Testcontainers in CI), Flyway migrations, Twelve-Factor environment configuration.
- **BIAN Service Domain & Control Record**:
  - Service Domain: **Customer Dialogue (`ChatlonDialogue`)** owning its dedicated schema (`chatlon_dialogue`) and Control Record `InteractiveDialogueSession`.
  - Explicit Control Record state model: `Initiated` -> `Booked` -> `Settled`, plus compensating `Reversed` transition (each state transition persisted in its own committed transaction; illegal transitions throw a checked business exception with `@Transactional(rollbackFor = ChatlonDomainException.class)`).
  - **Single-Domain Transaction Boundary**: `@Transactional` stays strictly inside `ChatlonDialogue` (zero XA / 2PC, zero cross-domain foreign keys, zero synchronous cross-domain HTTP/gRPC calls inside an open transaction).
  - **Concurrency, Audit & Reads**: Ledger/session quota updates use `Isolation.READ_COMMITTED` with `@Version` optimistic locking; immutable audit entries use `Propagation.REQUIRES_NEW` so audit survives business rollback; `Retrieve` queries use `@Transactional(readOnly = true)`.
  - **Cross-Domain Outbox & Idempotency**: Every command stores a unique `idempotency_key` in the same local transaction alongside a `chatlon_outbox_event` row (`Transactional Outbox`); Temporal coordinates multi-domain sagas with idempotent `Reverse` compensations.
- **Quality & Verification Gates**:
  - Gherkin-first RED -> GREEN -> REFACTOR TDD (RED commit locked before GREEN).
  - JaCoCo line and branch **coverage `>= 85%`** bundle-wide and per module (0 tests deleted, skipped, or weakened).
  - Gate A architectural/BIAN review + Gate B HMAC-signed independent auditor verification.

---

## 7. Gaps and Owner Decisions (`D1`–`D5`) — Required Before Stage 6

| Decision ID | Topic | Options | Recommended Default | Current Status |
|---|---|---|---|---|
| **D1** | Tailscale bind & transport boundary for Rex | **(A)** Bind Rex strictly to `127.0.0.1` + `tailscale0` IP with `autogroup:owner` ACL; **(B)** Loopback-only Rex exposed via `tailscale serve` TLS proxy | **Option A** (direct WireGuard + owner ACL, zero public ports) | `pending_owner_approval` |
| **D2** | Phone approval authority & channel | **(A)** Telegram signed owner callback for decisions + Rex mobile for terminal step-in; **(B)** Chief Arena mobile web over Tailscale + Rex mobile | **Option A** (reuses hardened masked Telegram bridge + Rex) | `pending_owner_approval` |
| **D3** | Rex chief tab retention & post-run shell policy | **(A)** Keep last `8` finished tabs as read-only/step-in shells per `chief-<family>`; **(B)** Auto-close green tabs immediately, retain only `blocked`/`failed` tabs | **Option A** (matches `EL-127` last-8 forensics baseline) | `pending_owner_approval` |
| **D4** | `agy` hook & status skill enforcement mode | **(A)** Fail-closed `PreToolUse` `gate-guard.py` + mandatory `Stop` hook syncing `working`/`blocked`/`done` to Temporal & Kaneo; **(B)** Advisory warn-only hooks | **Option A** (fail-closed shift-left enforcement) | `pending_owner_approval` |
| **D5** | Post-approval validation loop target (`Chatlon`) | **(A)** Dedicated isolated sandbox repo/worktree running the Java 25 + Spring Boot + PostgreSQL BIAN `Chatlon` slice end-to-end through Rex + Gate A/B; **(B)** Dry-run contract harness inside `chief-orchestrator` | **Option A** (full Java 25 + PostgreSQL + BIAN end-to-end proof) | `pending_owner_approval` |

---

## 8. Stage 6 Gate: Install and Validation Loop (`not_started`)

- `install_and_validation_loop`: **`not_started`**
- Execution of host installation (`setup-agy-in-rex.sh`, `init.lua` deployment, Tailscale ACL apply) and the `Chatlon` Java 25 validation loop is **hard-blocked** by `rex_stack_blueprint.assert_install_loop_authorized()` until the human owner records explicit sign-off for **D1, D2, D3, D4, and D5**.
