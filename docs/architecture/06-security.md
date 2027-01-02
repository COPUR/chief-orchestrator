# 6. Security

Rules in force (the owner): authN plus RBAC in every project; all configuration through one loader; no credential ever reaches
GitHub; tokens are masked in every log; the audit trail is append-only and hash-chained.

## 6.1 Identities and what each may do

| Identity | Authenticates with | May do | Status |
|---|---|---|---|
| the owner, web GUI user | PBKDF2-SHA256 hash in the keychain (`auth.mode: local`), or OIDC Authorization Code + PKCE (S256) against the ELMS Keycloak realm (`auth.mode: oidc`, realm not running yet) | role `viewer`: read; role `release-manager`: read and plan | `main` |
| Chief GitHub identity | Fine-grained PAT per chief in the keychain (`chief.<slug>.github-pat`), falls back to the gh login for read-only check reads | read-only `gh` calls in Phase 0 | `main` |
| Orchestrator on Kaneo | Own Kaneo account and key, held by its MCP container; **assign-only** | `GET /api/task/{id}` and `PUT /api/task/assignee/{id}`; assignee must be the owner the config expects; unassign refused | `feature/kaneo-assign-only` |
| Each agent on Kaneo | Own Kaneo account behind its own MCP server (ports 7100 to 7124) | Only what that agent's role allows | outside this repo |
| Agent identities (Keycloak realm `agents`) | `private_key_jwt`, tokens at most 300 s, RFC 8693 delegation checks | deny-by-default `authz.require`, every decision audited | `feature/agent-aaa`, audit mode |

Known gap (live, 9 Dec 2026): the orchestrator's Kaneo account still carries the older `member` role, so its key could
technically edit cards. Until that role is replaced by a narrower one, the assign-only client refuses every other operation
before any network call (tests prove it). Removing `member` would also stop the orchestrator's comments and daily card.

## 6.2 RBAC enforcement points

* `web.py`: every mutating request needs a server-side session (HttpOnly, SameSite=Strict cookie), the `X-CSRF-Token` header,
  and, for planning actions, the `release-manager` role (`403 release-manager role required`).
* `decisions.py`: one seam for every access decision and planner action; `feature/agent-aaa` plugs its audit in there.
* Merge authority: only the gates in `workflows.py` produce a decision, and in Phase 0 that decision is a record.
* Antigravity pre-tool-use hook draft (`hooks-draft/den/.agents/hooks/policy_gate.py`): denies force-push, `--no-verify`,
  self-merge, test deletion, secret writes and coverage weakening for a chief's tool calls.

## 6.3 Secrets

```mermaid
flowchart LR
  kc["keychain (darwin)"] --> ad["platform adapter secret()"]
  rs["/run/secrets (container)"] --> ad
  ad --> proc["process memory only"]
  proc --> mk["mask.py on every log line"]
  proc -. "never" .-> git["git, images, argv, config"]
```

* Tokens live in the macOS keychain (services `chief.<slug>.github-pat`, `chief.orch.temporal-db`, `chief.orch.web-users`) or
  in `/run/secrets` inside containers. `config/orchestrator.yaml` holds service names, never values.
* `mask.py` is applied to activity output, order and decision files, and process logs.
* `.gitignore` covers `.env*`, `*.env`, `tokens.env`, keys (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`), `bin/setup-*-pat.sh`, `var/`,
  `.venv`, build output and caches. `tests/unit/test_repo_hygiene.py` fails if that ever regresses or a credential-looking
  file is tracked.
* Gitleaks runs over the whole history in CI (`bin/ci-security.sh`) and before every push.

## 6.4 Audit trails

| Trail | Where | Tamper evidence | Status |
|---|---|---|---|
| Release events | Postgres `chief_release`, or JSONL with the same chain; export `.release/events.jsonl` | `sha256(prev_hash || body)`, trigger rejects UPDATE and DELETE, export verifiable offline | `main` |
| Kaneo assignments | orchestrator-side JSONL plus Kaneo's `assignee_changed` activity row | hash chain, `verify_audit_chain` | `feature/kaneo-assign-only` |
| IAM decisions | Postgres `iam_audit` | hash chain, no UPDATE/DELETE grants, TRUNCATE trigger | `feature/agent-aaa` |
| Artifact deletions | Postgres `artifact_steward` audit | hash chain, `no_mutation` trigger | `feature/disk-janitor` |

## 6.5 Supply chain and CI

Free-only: standard GitHub-hosted Linux runners when public, self-hosted runners when private, no paid API. Gates before any push: full local measurement
(`bin/measure.sh`), gitleaks over history, osv-scanner on lockfiles, trivy fs for critical findings. The CI workflow adds the
host-independent subset on the self-hosted runner.

## 6.6 Multi-source intake and reports (`feature/multi-source-intake`)

Every entry point authenticates and every action is authorised; the default is deny.

| Entry point | Authentication | Authorisation |
|---|---|---|
| Web chat (`/api/intake/chat`, `/api/intake/confirm`, `/api/intake/items`) | existing web session (HttpOnly, SameSite=Strict) + `X-CSRF-Token` | `intake.submit` (role `release-manager`) to draft and confirm, `intake.read` (`viewer` too) to list; confirm needs `confirm: true` |
| MCP (stdio, or streamable HTTP on `127.0.0.1:8770/mcp`) | per-agent bearer token; only its SHA-256 is stored (`chief.orch.intake-mcp-tokens`), compared in constant time; Origin must be loopback | per tool: `submit_work_item`, `refine_work_item`, `attach_design_ref` need `intake.submit`; `get_work_item_status`, `list_work_items` need `intake.read`; `intake.admin` all; items are owner-scoped |
| Jira webhook `/webhooks/jira` | HMAC-SHA256 `X-Hub-Signature` with `chief.orch.jira-webhook-secret` | only an enabled Jira source; rejected calls are audited |
| Figma webhook `/webhooks/figma` | Webhooks V2 passcode (`chief.orch.figma-webhook-passcode`), constant-time compare | only an enabled Figma source |
| Report sinks | caller identity | `report.engineering` → `engineering_daily`, `report.po` → `po_weekly`, `report.stakeholder` → `stakeholder_weekly`, `report.admin` all; each sink also lists the audiences it accepts |

* **Secrets** come only from `/run/secrets/<name>`, then `CHIEF_SECRET_<NAME>` read through `config.env_secret`, then the
  macOS keychain (`intake/vault.py`). The repo ships only the template `config/intake.env.example` (names, no values).
  `mask.py` masks `cio_…` MCP tokens, Atlassian `ATATT…` tokens, Figma `figd_…` tokens and `Basic` headers; the intake store
  audit is masked recursively before it is hash-chained.
* **No deletes, no paid APIs:** the HTTP client refuses every method except GET, POST and PUT; adapters never delete. No
  Vertex, no Gemini key; the optional chat model is a local Ollama on loopback, off by default.
* **Kaneo stays assign-only:** creating cards or posting comments is not on the allowlist, so the intake records
  `would_create_card` and the Kaneo sink refuses live writes until the owner extends the allowlist.
* **Queue guard:** the intake worker refuses `chief-*`, `security-cve`, `release` and `janitor` (`config.check_intake_queue`),
  and a static test proves intake code starts nothing on them; the chief hand-off is a recorded `would_start_card_workflow`.
