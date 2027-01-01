# `[EL-2.8]` Static API-First Scalar Portal (OpenAPI 3.1) (`PLT-77`)

- **Card**: `PLT-77` (`sm0nwi0jmsukit6qcitwnlvb`)
- **Slice**: `EL-2.8` (Static API-First Scalar Portal; Backstage Later Only If Needed)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-77` · `UC-PLT-48` / `PLT-FS-10` / `PLT-F59`
- **Workflow ID Pattern**: `/plt/asp-scalar-portal/api-souq-plus-registry/mvp-1/static-openapi31-portal/v01/build-scalar-portal`
- **Prerequisites**: `PLT-73` (`EL-2.4` deterministic catalog & lineage) and `PLT-76` (`EL-2.7` two-repo pilot)
- **Enforcement Module**: `src/orchestrator/asp_scalar_portal.py` (`orchestrator.config.asp_scalar_portal_env`)

---

## 1. Architecture Decision & Owner Push Hold Gate

1. **Scalar Static Portal (OpenAPI 3.1, API-First)**: The governed developer portal is a static site powered by pinned `@scalar/api-reference@1.28.12` (Backstage can be layered later only if needed, reading the exact same `/catalog.json`). It renders:
   - OpenAPI 3.1 interactive reference pages
   - AsyncAPI event channel pages (`/asyncapi/index.html`)
   - MCP server tool and resource index (`/mcp/index.html`)
   - `consumes[]` service integration lineage view (`/lineage/index.html`)
   - Machine-readable `/catalog.json` and `/specs/<product>/<service>/<contract>/<version>.json`
2. **Owner Push Approval Hold (`NO push until owner approves`)**: While `CHIEF_ASP_REPO_PUSH_APPROVED` (`owner_push_approved`) defaults to `false`, zero commits or live portal publishes are pushed to the private registry repository.

---

## 2. Five Mandatory Acceptance & Security Invariants (`EL-2.8`)

1. **Renders All Pilot Interfaces**: Every pilot OpenAPI 3.1, AsyncAPI, and MCP contract is rendered deterministically from `catalog/index.json`, `catalog/lineage.json`, and content-addressed contract blobs.
2. **Link & Asset Smoke Check Green**: `verify_portal_smoke_and_isolation` crawls every generated HTML `href`, `src`, and `data-spec-url` reference to verify zero broken links or assets.
3. **Strict Public vs Internal OIDC Isolation**:
   - The internal bundle requires an **OIDC-authenticated host** (`ASP_PORTAL_INTERNAL_OIDC_HOST_REQUIRED`).
   - The public bundle contains strictly **`exposure:public`** sanitized artifacts — internal and partner specs are absent from `/catalog.json`, `/specs/**`, HTML pages, and the lineage view (`ASP_PORTAL_PUBLIC_LEAK_NON_PUBLIC_EXPOSURE`).
4. **Deterministic `< 5 min` Build & Supply-Chain Security**: Builds are byte-identical across runs under the 300-second SLA, carry **zero runtime DB or GitHub token**, and run **SBOM (CycloneDX), `gitleaks`, and `Trivy`** in SHA-pinned CI.
5. **Default `latest` Alias, Queryable Historical Versions & `oasdiff` Breaking Changelogs**: Every service's default portal entry point (`/services/<product>/<service>/<contract>/latest/index.html` and `/specs/<product>/<service>/<contract>/latest.json`) resolves to the highest stable version published from `main`, keeps older and pre-release versions queryable by explicit version URL, and displays each version's `oasdiff` / event / MCP breaking-change changelog alongside the service.
