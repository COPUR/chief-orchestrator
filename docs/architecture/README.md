# Architecture

How chief-orchestrator works, and how it fits with the agents, Kaneo, GitHub and CI. Written from the code and the live setup on
9 Dec 2026; every diagram is checked against `inventory.yaml` by `tests/unit/test_docs_architecture.py`.

| # | Document | Content |
|---|---|---|
| 1 | [System context](01-system-context.md) | C4 level 1: actors, what is live, what is outside this repo |
| 2 | [Containers and components](02-containers-components.md) | C4 levels 2 and 3, and the components that exist only on branches |
| 3 | [Sequences](03-sequences.md) | Card to agent to PR to merge, CVE rescan, release, Artifact Steward, acceptance isolation, intake per source (Kaneo, Jira, Figma, chat, MCP) and reports |
| 4 | [Activity flow](04-flow-activity.md) | CardWorkflow and the DEN sweep |
| 5 | [Deployment](05-deployment.md) | Today (launchd workers), target (container services, adapters) |
| 6 | [Security](06-security.md) | Identities, RBAC, secrets, hash-chained audit |
| - | [Adapters](adapters.md) | How to add a source or sink adapter: ports, registry, template, contract-test skeleton, RBAC/secrets checklist |
| - | [Decision index](adr/README.md) | The architecture decisions and where each is recorded |
| - | [Release management](../release-management.md) | Event-sourced features, packages, regression, verification, GUI |

## The short answer: how agents are called and how they reach Kaneo

1. **Agents reach Kaneo themselves.** Each agent has its own Kaneo account behind its own MCP server container
   (`agent-squads-mcp-<agent>-1`, 127.0.0.1:7100 to 7124, 24 live). The orchestrator has its own (port 7124) and, on
   `feature/kaneo-assign-only`, may only read a card and set its assignee.
2. **Assigning a card wakes the agent.** A database trigger records the change in `kai_task_events`; `kaneo-task-listener`
   (outside this repo) starts the assigned agent through the headless Antigravity runner. The orchestrator is not in that loop.
3. **The orchestrator watches and gates.** It reads cards (read-only SQL) and PRs (read-only `gh`), orders the chiefs
   (order files; the GUI send is disabled in Phase 0) and records merge decisions (dry run).
4. **GitHub to Kaneo** goes the other way through `kaneo-gh-sync` (outside this repo): PR link and CI roll-up on the card.
5. **Events back to Temporal** are polls by activities, Temporal Updates from a chief (`chief_report`) and Schedules. There
   is no webhook.

## Where the code differs from the flow as first described

* There is no Kaneo-to-Temporal trigger in this repo. `kaneo-gh-sync` syncs GitHub to Kaneo, not Kaneo to Temporal. A
  `CardWorkflow` is started by a client call today.
* Phase 0 is dry run: no order is sent, no merge is made, no Kaneo card is moved by the orchestrator.
* The orchestrator reads Kaneo with read-only SQL on `main`; the API route is assign-only and only on a branch.
* Chiefs (Antigravity chats) and headless agents are started by different mechanisms, both outside this repo.

- [EV PnC context repository registry](ev-pnc-context-registry.md)
