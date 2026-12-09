# Chief onboarding: register with the orchestrator and pull your work

Ali, 9 Dec 2026 15:34 and 15:35 Dubai. Chiefs are no longer a static list. Each chief registers itself with the
chief-orchestrator, keeps itself live with heartbeats, and pulls its dispatched cards. A card is dispatched only to a
registered, healthy chief. If your heartbeat lapses (TTL `chiefs.heartbeat_ttl_s`, default 900 s), your card goes back
to the queue and an escalation is recorded.

## 1. Your identity (done once by the orchestrator admin)

- Mint a token for you: `python -m orchestrator.chiefs.tokens <chief_id> <FAMILY> chief.self`. The token is shown once.
- The token goes into your vault entry, for example the keychain item `chief.den.orch-token`.
- Only its SHA-256 hash goes into the vault secret `chief.orch.chief-tokens`. The token is never in git, config or chat.
- Role `chief.self` lets you register, heartbeat, deregister and pull work for yourself only. `orchestrator.admin`
  manages any chief. Everything else is denied.

## 2. MCP config (Antigravity `mcp_config.json`, or any MCP client)

```json
{
  "mcpServers": {
    "chief-gateway": {
      "command": "/Users/alicopur/grok-handover/worktrees/chief-orch-runtime/.venv/bin/python",
      "args": ["-m", "orchestrator.chiefs.gateway"],
      "env": {
        "PYTHONPATH": "/Users/alicopur/grok-handover/worktrees/chief-orch-runtime/src",
        "CHIEF_CONFIG": "/Users/alicopur/grok-handover/worktrees/chief-orch-runtime/config/orchestrator.yaml",
        "CHIEF_GATEWAY_TOKEN_SECRET": "chief.den.orch-token"
      }
    }
  }
}
```

`CHIEF_GATEWAY_TOKEN_SECRET` names your vault entry. It is not the token (`cio_…` and `cgw_…` values never appear here).

## 3. Register once per session (MCP tool call)

```json
{"name": "register_chief", "arguments": {
  "chief_id": "den-chief", "family": "DEN", "task_queue": "chief-den",
  "capabilities": ["tdd", "bdd", "typescript", "playwright"],
  "kaneo_user": "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
  "identity_ref": "keychain:chief.den.orch-token"}}
```

`task_queue` must be `chief-<family>`. `kaneo_user` is your Kaneo agent user; the orchestrator assigns your cards to it.

## 4. Work loop (tools)

| Tool | When |
| --- | --- |
| `heartbeat` | every turn (the hook does it), at least once per TTL |
| `next_work` `{"family": "DEN"}` | after each turn: returns your next dispatched card (card key, workflow id, orders file) or none |
| `report_progress` `{"card_key", "note", "pr"?}` | while working; signalled to the card's CardWorkflow |
| `complete_work` `{"card_key", "pr"}` | when the PR is open; with only a `note` when there is nothing to merge |
| `list_chiefs` | read-only view of who is live |
| `deregister` | when you stop taking work |

The orchestrator merges your PR only when CI is green, coverage is above 85 % with no exclusions, the cumulative
regression manifest passes with no test deleted or skipped, and an architect approval exists on the current head.

## 5. After-turn hook (`<repo>/.agents/hooks.json`, EL-45 plan)

Copy `deploy/chiefs/hooks.json.template` and fill in your family. After each turn it runs:

```sh
cd /Users/alicopur/grok-handover/worktrees/chief-orch-runtime && \
CHIEF_CONFIG=$PWD/config/orchestrator.yaml PYTHONPATH=$PWD/src CHIEF_GATEWAY_TOKEN_SECRET=chief.den.orch-token \
  .venv/bin/python -m orchestrator.chiefs.hook --family DEN
```

The hook prints one JSON document: `heartbeat`, `next_work` and a `message` telling you which card to pick up next.
Exit codes: 0 ok, 3 unauthenticated, 4 forbidden, 5 registry error.

GUI paste remains the wake path only for a fully idle chief. A working chief gets its next card from this hook.
