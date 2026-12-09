# 1. System context (C4 level 1)

**What it is.** chief-orchestrator is a Temporal-based orchestrator that watches the engineering "chiefs" (one Antigravity/Gemini
chief per product family) and the pull requests they produce, applies the merge gates (CI, architect approvals, TDD,
security, policy, release declaration), and manages release packages. The owner (Ali) is the only human actor.

**Read this first: what is live and what is not.**

* **Live today, inside this repo (`main`): Phase 0, dry run only.** The orchestrator reads Kaneo and GitHub, writes order
  files and decisions under `var/`, and records what it *would* do. It never merges, never sends to a chief, never writes to
  Kaneo, never pushes. Everything is explicit in `activities.py` (`dry_run` is hard-wired to true in `workflows.py`).
* **Live today, outside this repo:** the path that actually wakes agents when a Kaneo card is assigned (`kaneo-task-listener`
  and `agy-headless-runner`), the GitHub-to-Kaneo PR sync (`kaneo-gh-sync`), the 24 per-agent Kaneo MCP servers, and the CI runners.
  They are drawn here as *external* boxes; this repo does not contain or control them.
* **Only on a feature branch:** everything marked with a branch name in these documents (assign-only Kaneo client,
  platform-independent services, Artifact Steward, CVE rescan, AAA identity). See the status table in the root README.

```mermaid
flowchart LR
  ali(["Ali<br/>owner, release-manager"])
  chiefs["antigravity-chiefs<br/>Gemini chiefs per product family"]
  agents["Headless and squad agents<br/>one Kaneo identity each"]
  subgraph core["this repo"]
    orch["Temporal workers + gates<br/>+ release management + web GUI"]
  end
  kaneo["kaneo<br/>cards, assignments, comments"]
  github["github<br/>PRs, checks, reviews"]
  runners["github-runners<br/>self-hosted, free-only"]
  keychain["keychain<br/>tokens, hashes, keys"]
  ali -- "views GUI, plans, approves" --> orch
  orch -- "dry-run orders (send disabled in Phase 0)" --> chiefs
  chiefs -- "chief_report update: PR number" --> orch
  agents -- "own MCP server: read card, comment, status" --> kaneo
  kaneo -- "assignment wakes the agent (outside this repo)" --> agents
  agents -- "branch, PR" --> github
  github -- "checks run on" --> runners
  orch -- "read-only: PR, checks, reviews" --> github
  orch -- "read-only SQL on cards; assign-only on feature/kaneo-assign-only" --> kaneo
  orch -- "reads tokens" --> keychain
```

| Actor / system | Role | Where it lives |
|---|---|---|
| Ali | Owner; web GUI roles `viewer` / `release-manager` | human |
| `antigravity-chiefs` | Produce the work; receive orders | Antigravity IDE chats, driven by scripts outside this repo |
| Agents | Squad and headless agents, each with its own Kaneo account and MCP server | outside this repo |
| `kaneo` | Work tracker (cards, assignees, comments) | Docker, `agent-squads-kaneo-1` |
| `github` | Source of truth for PRs, checks, reviews | github.com |
| `github-runners` | Free, self-hosted CI (label `copur-free`) | Docker, `~/grok-handover/ci-runners` |
| `keychain` | Tokens and password hashes; `/run/secrets` inside containers | macOS keychain |
