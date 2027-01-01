# `[EL-2.5]` Kong Declarative Config Derivation & Fail-Closed Auth/Route Policy Gate (`PLT-74`)

- **Card**: `PLT-74` (`vtb8hn041t5epwqnd4t00nfn`)
- **Slice**: `EL-2.5` (Kong decK v1.7x Declarative Config Derivation & Fail-Closed Policy Gate)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-74` · `UC-PLT-47` / `PLT-FS-10` / `PLT-F56`
- **Workflow ID Pattern**: `/plt/asp-kong-derivation/api-souq-plus-registry/mvp-1/kong-fail-closed-policy-gate/v01/derive-kong-config`
- **Prerequisites**: `PLT-70` (`EL-2.1` manifest schema), `PLT-72` (`EL-2.3` `CODEOWNERS` & bot-PR `kong/**` human hold), and `PLT-73` (`EL-2.4` deterministic shard catalog)
- **Enforcement Module**: `src/orchestrator/asp_kong_derivation.py` (`orchestrator.config.asp_kong_derivation_env`) + pure-Go `1.27` generator/validator (`render_go_kong_deriver_source`)

---

## 1. Blast-Radius Isolation & Owner Push Hold Gate

1. **Owner Push Approval Hold (`NO push until owner approves`)**: While `CHIEF_ASP_REPO_PUSH_APPROVED` (`owner_push_approved`) defaults to `false`, zero commits or pushes are sent to the private registry repository; the deterministic Kong derivation engine, SHA-pinned decK `v1.7.x` CI workflow, and pure-Go `1.27` package (`ADR-0021` zero-Python) are verified in CI here and staged for immediate activation upon `product-owner` push sign-off.
2. **Per-Service Route Sets & Mandatory Human Review on `kong/**`**:
   - External Kong configurations (`kong/<env>/kong.yaml`, `_format_version: "3.0"`) are derived strictly from `exposure: public` and `exposure: partner` manifest entries; `internal` services are never exposed on the external gateway.
   - Each service owns an isolated route set (`services[].routes[]`) with explicit `(method, path)` routes and `strip_path: false`.
   - Every diff touching `kong/**` requires human `CODEOWNERS` review (`platform-agent` + `cicd-devsecops-agent` / `SEC`) and is always placed on `hold` by `evaluate_bot_registry_pr` — `kong/**` diffs can never be auto-merged.

---

## 2. Four Mandatory Fail-Closed Security & CI Invariants (`EL-2.5`)

1. **0 Unauthenticated Public Routes**: Every generated `public` and `partner` service route set MUST carry an enabled approved authentication plugin (`oauth2`, `jwt`, `openid-connect`, or `mtls-auth`), an approved `rate-limiting` profile, and a `request-size-limiting` cap (`1..32` MB).
2. **`deck file validate` & `deck gateway diff` PR Artifact**:
   - `validate_deck_file` and the SHA-pinned CI workflow run `deck file validate` (decK `v1.7.x`) across every `kong/<env>/kong.yaml` file and reject wildcard pass-through paths (`*`), missing HTTP methods, loopback upstreams (`127.0.0.1`, `localhost`), or inline secrets/tokens.
   - `render_deck_gateway_diff_report` generates the deterministic `deck gateway diff` blast-radius summary posted as a PR artifact for human reviewers.
3. **Removing Auth Fails CI Closed**: Any manifest or YAML change that removes or disables the authentication plugin, `rate-limiting`, or `request-size-limiting` on a `public` or `partner` route fails closed (`ASP_KONG_MISSING_AUTH_PLUGIN` / `ASP_DECK_UNAUTHENTICATED_ROUTE_SET`) without writing partial output.
4. **No Auto-Merge on `kong/**`**: Coupled directly with `PLT-72` (`asp_registry_repo_gov.evaluate_bot_registry_pr`), any PR whose changed paths include `kong/**` receives `verdict = "hold"` (`ASP_SENSITIVE_PATH_HUMAN_HOLD`), preventing automatic merge.
