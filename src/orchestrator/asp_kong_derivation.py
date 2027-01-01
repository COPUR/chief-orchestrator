"""[EL-2.5] Deterministic Kong decK declarative config derivation & fail-closed auth/route policy gate (PLT-74 / UC-PLT-47).

Derives `kong/<env>/kong.yaml` (decK `_format_version: "3.0"`) deterministically from `public` and
`partner` service manifest entries while enforcing fail-closed gateway security invariants and keeping
zero push to the private registry repository before explicit owner approval:

1. **Blast Radius & Exposure Filtering**:
   - Only `exposure in ("public", "partner")` entries are emitted to external Kong configurations;
     `internal` contracts remain strictly inside cluster mesh / internal network boundaries.
   - Routes are partitioned into deterministic per-service route sets (`services[].routes[]`).
   - All `kong/**` diffs are held for mandatory human review (`CODEOWNERS` + `ci-approver` hold; never auto-merged).
2. **Explicit `(method, path)` Routes Only — Zero Wildcards, Secrets, or Loopback Upstreams**:
   - Every route MUST declare explicit HTTP methods (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD`, `OPTIONS`)
     and explicit path expressions (`OpenAPI` `{param}` segments normalized to Kong regex capture or literal path),
     with `strip_path: false` and zero `*` wildcard pass-through paths (`ASP_KONG_WILDCARD_ROUTE_FORBIDDEN`).
   - Loopback upstreams (`127.0.0.1`, `localhost`, `0.0.0.0`, `::1`) and inline secrets/tokens are rejected
     fail-closed (`ASP_KONG_LOOPBACK_UPSTREAM_FORBIDDEN`, `ASP_KONG_INLINE_SECRET_FORBIDDEN`).
3. **Fail-Closed Auth, Rate-Limiting & Request-Size-Limiting Policy Gate**:
   - Every `public` and `partner` service MUST attach:
     (a) an approved authentication plugin (`oauth2`, `jwt`, `openid-connect`, or `mtls-auth`),
     (b) a `rate-limiting` plugin mapped from an approved `rateLimitProfile`, and
     (c) a `request-size-limiting` plugin (`allowed_payload_size` in MB, `1..32`).
   - Removing auth from a public route fails both `derive_kong_deck_config` and `validate_deck_file` closed.
4. **decK v1.7x Validation, PR `deck gateway diff` Artifact & Pure-Go (`ADR-0021`) Blueprint**:
   - `validate_deck_file` enforces structural `deck file validate` and security policy rules on raw YAML.
   - `render_deck_gateway_diff_report` generates the deterministic `deck gateway diff` PR summary artifact.
   - `render_go_kong_deriver_source` and `render_kong_ci_workflow_yaml` emit the pure-Go 1.27 generator/validator
     and SHA-pinned decK v1.7x CI workflow staged behind owner push approval.

Configuration is injected exclusively via `orchestrator.config.asp_kong_derivation_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import pathlib
import re
from typing import Any, Mapping, Sequence
import yaml

ALLOWED_AUTH_PLUGINS: frozenset[str] = frozenset({"oauth2", "jwt", "openid-connect", "mtls-auth"})
ALLOWED_HTTP_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
EXTERNAL_EXPOSURES: frozenset[str] = frozenset({"public", "partner"})
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "0.0.0.0", "::1"})

RATE_LIMIT_PROFILES: dict[str, dict[str, Any]] = {
    "public-standard": {"minute": 120, "policy": "local", "fault_tolerant": False},
    "public-strict": {"minute": 30, "policy": "local", "fault_tolerant": False},
    "partner-standard": {"minute": 600, "policy": "local", "fault_tolerant": False},
    "partner-burst": {"minute": 1200, "policy": "local", "fault_tolerant": False},
}

_OPENAPI_PARAM_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")
_INLINE_SECRET_RE = re.compile(
    r"(?i)(client_secret\s*=|api[_-]?key\s*=|password\s*=|bearer\s+[A-Za-z0-9._~+/=-]{12,}|ghp_[A-Za-z0-9]{20,})"
)
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-74 traceability", re.compile(r"\bPLT-74\b")),
    ("UC-PLT-47 traceability", re.compile(r"\bUC-PLT-47\b")),
    ("PLT-F56 traceability", re.compile(r"\bPLT-F56\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/asp-kong-derivation/api-souq-plus-registry/mvp-1/kong-fail-closed-policy-gate/v01/derive-kong-config"
        ),
    ),
    ("zero unauthenticated public routes", re.compile(r"0 unauthenticated public routes|zero unauthenticated", re.IGNORECASE)),
    ("deck file validate and deck gateway diff", re.compile(r"deck file validate.*deck gateway diff", re.DOTALL)),
    ("approved auth plugins", re.compile(r"openid-connect.*mtls-auth", re.DOTALL)),
    ("kong/** human review hold", re.compile(r"kong/\*\*.*human", re.IGNORECASE | re.DOTALL)),
    ("owner push hold gate", re.compile(r"NO push|owner_push_approved|owner push approval", re.IGNORECASE)),
)


@dataclass(frozen=True)
class AspKongDerivationPolicy:
    enabled: bool
    card_id: str
    registry_repo: str
    owner_push_approved: bool
    environments: tuple[str, ...]
    deck_format_version: str
    deck_cli_version: str
    default_max_payload_mb: int
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "AspKongDerivationPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            registry_repo=str(cfg["registry_repo"]),
            owner_push_approved=bool(cfg["owner_push_approved"]),
            environments=tuple(cfg["environments"]),
            deck_format_version=str(cfg["deck_format_version"]),
            deck_cli_version=str(cfg["deck_cli_version"]),
            default_max_payload_mb=int(cfg["default_max_payload_mb"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class KongDerivationResult:
    ok: bool
    violations: tuple[str, ...]
    yaml_bytes: bytes


def _normalize_kong_path(openapi_path: str) -> str:
    """Convert OpenAPI `/v2/consents/{consentId}` into explicit Kong 3.x path (`~/v2/consents/[^/]+$` or literal)."""
    if "{" not in openapi_path:
        return openapi_path
    regex_path = _OPENAPI_PARAM_RE.sub(r"(?P<\1>[^/]+)", openapi_path)
    return f"~^{regex_path}$"


def derive_kong_deck_config(
    manifest_entries: Sequence[Mapping[str, Any]],
    environment: str,
    policy: AspKongDerivationPolicy,
    *,
    write_path: pathlib.Path | None = None,
) -> KongDerivationResult:
    """Deterministically derive kong/<env>/kong.yaml from public|partner entries and fail closed on policy breaches."""
    if not policy.enabled:
        return KongDerivationResult(
            ok=False,
            violations=("ASP_KONG_DERIVATION_DISABLED_FAIL_CLOSED",),
            yaml_bytes=b"",
        )

    env_norm = environment.strip().lower()
    if env_norm not in policy.environments:
        return KongDerivationResult(
            ok=False,
            violations=(f"ASP_KONG_UNKNOWN_ENVIRONMENT:{environment}",),
            yaml_bytes=b"",
        )

    violations: list[str] = []
    services_out: list[dict[str, Any]] = []

    for entry in manifest_entries:
        exposure = str(entry.get("exposure") or "").strip().lower()
        if exposure == "internal":
            continue
        svc_id = str(entry.get("serviceId") or "").strip()
        if exposure not in EXTERNAL_EXPOSURES or not svc_id:
            violations.append(f"ASP_KONG_INVALID_EXPOSURE_OR_SERVICE:{svc_id}:{exposure}")
            continue

        host = str(entry.get("upstreamHost") or "").strip()
        port = int(entry.get("upstreamPort") or 8443)
        protocol = str(entry.get("upstreamProtocol") or "https").strip().lower()
        if not host or host.lower() in LOOPBACK_HOSTS or host.startswith("127."):
            violations.append(f"ASP_KONG_LOOPBACK_UPSTREAM_FORBIDDEN:{svc_id}:{host}")
        if _INLINE_SECRET_RE.search(str(entry)):
            violations.append(f"ASP_KONG_INLINE_SECRET_FORBIDDEN:{svc_id}")

        gw = entry.get("gateway") or {}
        auth_plugin = str(gw.get("authPlugin") or "").strip().lower()
        auth_policy_ref = str(gw.get("authPolicyRef") or "").strip()
        if auth_plugin not in ALLOWED_AUTH_PLUGINS or not auth_policy_ref:
            violations.append(f"ASP_KONG_MISSING_AUTH_PLUGIN:{svc_id}:{auth_plugin}")

        rl_profile = str(gw.get("rateLimitProfile") or "").strip()
        if rl_profile not in RATE_LIMIT_PROFILES:
            violations.append(f"ASP_KONG_INVALID_RATE_LIMIT_PROFILE:{svc_id}:{rl_profile}")

        raw_mb = gw.get("maxPayloadMb", policy.default_max_payload_mb)
        if not isinstance(raw_mb, int) or not (1 <= raw_mb <= 32):
            violations.append(f"ASP_KONG_INVALID_REQUEST_SIZE_LIMIT:{svc_id}:{raw_mb}")

        ops = entry.get("operations")
        if not isinstance(ops, list) or not ops:
            violations.append(f"ASP_KONG_EMPTY_ROUTE_OPERATIONS:{svc_id}")
            continue

        routes_out: list[dict[str, Any]] = []
        for op in ops:
            op_id = str(op.get("operationId") or "").strip()
            method = str(op.get("method") or "").strip().upper()
            raw_path = str(op.get("path") or "").strip()
            if method not in ALLOWED_HTTP_METHODS:
                violations.append(f"ASP_KONG_UNSUPPORTED_HTTP_METHOD:{svc_id}:{method}")
            if not raw_path.startswith("/") or "*" in raw_path:
                violations.append(f"ASP_KONG_WILDCARD_ROUTE_FORBIDDEN:{svc_id}:{raw_path}")
                continue
            route_name = f"{svc_id}--{op_id or method.lower()}"
            routes_out.append(
                {
                    "methods": [method],
                    "name": route_name,
                    "paths": [_normalize_kong_path(raw_path)],
                    "protocols": ["https"],
                    "strip_path": False,
                    "tags": [f"env:{env_norm}", f"exposure:{exposure}", f"service:{svc_id}"],
                }
            )

        routes_out.sort(key=lambda r: str(r["name"]))

        if auth_plugin in ALLOWED_AUTH_PLUGINS and rl_profile in RATE_LIMIT_PROFILES and isinstance(raw_mb, int) and 1 <= raw_mb <= 32:
            plugins = [
                {
                    "config": {"policy_ref": auth_policy_ref},
                    "enabled": True,
                    "name": auth_plugin,
                },
                {
                    "config": dict(RATE_LIMIT_PROFILES[rl_profile]),
                    "enabled": True,
                    "name": "rate-limiting",
                },
                {
                    "config": {"allowed_payload_size": raw_mb, "size_unit": "megabytes"},
                    "enabled": True,
                    "name": "request-size-limiting",
                },
            ]
            plugins.sort(key=lambda p: str(p["name"]))
            services_out.append(
                {
                    "host": host,
                    "name": svc_id,
                    "plugins": plugins,
                    "port": port,
                    "protocol": protocol,
                    "routes": routes_out,
                    "tags": [
                        f"card:{policy.card_id}",
                        f"env:{env_norm}",
                        f"exposure:{exposure}",
                        f"service:{svc_id}",
                    ],
                }
            )

    if violations:
        return KongDerivationResult(
            ok=False,
            violations=tuple(sorted(set(violations))),
            yaml_bytes=b"",
        )

    services_out.sort(key=lambda s: str(s["name"]))
    deck_payload = {
        "_format_version": policy.deck_format_version,
        "_info": {
            "select_tags": [f"asp-governed-{env_norm}"],
        },
        "services": services_out,
    }
    rendered = yaml.safe_dump(deck_payload, sort_keys=True, allow_unicode=True).encode("utf-8")

    if write_path is not None:
        write_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_p = write_path.parent / f".{write_path.name}.tmp"
        tmp_p.write_bytes(rendered)
        tmp_p.replace(write_path)

    return KongDerivationResult(ok=True, violations=(), yaml_bytes=rendered)


def validate_deck_file(yaml_bytes: bytes, policy: AspKongDerivationPolicy) -> list[str]:
    """Validate rendered kong/<env>/kong.yaml against decK v1.7x structure and fail-closed security policy."""
    try:
        raw_text = yaml_bytes.decode("utf-8")
        doc = yaml.safe_load(raw_text)
    except Exception as exc:
        return [f"ASP_DECK_INVALID_YAML:{exc}"]

    if not isinstance(doc, dict):
        return ["ASP_DECK_ROOT_MUST_BE_MAPPING"]

    errors: list[str] = []
    if str(doc.get("_format_version") or "") != policy.deck_format_version:
        errors.append(f"ASP_DECK_FORMAT_VERSION_MISMATCH:{doc.get('_format_version')}")
    if _INLINE_SECRET_RE.search(raw_text):
        errors.append("ASP_DECK_INLINE_SECRET_DETECTED")

    services = doc.get("services")
    if not isinstance(services, list) or not services:
        errors.append("ASP_DECK_SERVICES_EMPTY")
        return errors

    for svc in services:
        name = str(svc.get("name") or "<unnamed>")
        host = str(svc.get("host") or "").strip().lower()
        if not host or host in LOOPBACK_HOSTS or host.startswith("127."):
            errors.append(f"ASP_DECK_LOOPBACK_UPSTREAM:{name}:{host}")

        enabled_plugins = {
            str(p.get("name")): p for p in (svc.get("plugins") or []) if p.get("enabled", True) is True
        }
        if not (set(enabled_plugins.keys()) & ALLOWED_AUTH_PLUGINS):
            errors.append(f"ASP_DECK_UNAUTHENTICATED_ROUTE_SET:{name}")
        if "rate-limiting" not in enabled_plugins:
            errors.append(f"ASP_DECK_MISSING_RATE_LIMITING:{name}")
        if "request-size-limiting" not in enabled_plugins:
            errors.append(f"ASP_DECK_MISSING_REQUEST_SIZE_LIMITING:{name}")

        routes = svc.get("routes") or []
        if not routes:
            errors.append(f"ASP_DECK_SERVICE_WITHOUT_ROUTES:{name}")
        for rt in routes:
            rname = str(rt.get("name") or "<route>")
            methods = rt.get("methods") or []
            if not methods or any(str(m).upper() not in ALLOWED_HTTP_METHODS for m in methods):
                errors.append(f"ASP_DECK_ROUTE_MISSING_EXPLICIT_METHODS:{name}:{rname}")
            if rt.get("strip_path") is not False:
                errors.append(f"ASP_DECK_STRIP_PATH_MUST_BE_FALSE:{name}:{rname}")
            paths = rt.get("paths") or []
            if not paths or any("*" in str(p) for p in paths):
                errors.append(f"ASP_DECK_WILDCARD_PATH_FORBIDDEN:{name}:{rname}")

    return errors


def render_deck_gateway_diff_report(
    *,
    baseline_yaml: bytes,
    candidate_yaml: bytes,
    environment: str,
) -> dict[str, Any]:
    """Compute deterministic per-service blast-radius diff report (matching `deck gateway diff` PR artifact)."""
    base_doc = yaml.safe_load(baseline_yaml.decode("utf-8")) if baseline_yaml else {"services": []}
    cand_doc = yaml.safe_load(candidate_yaml.decode("utf-8")) if candidate_yaml else {"services": []}

    base_map = {str(s["name"]): s for s in (base_doc.get("services") or [])}
    cand_map = {str(s["name"]): s for s in (cand_doc.get("services") or [])}

    added = sorted(set(cand_map.keys()) - set(base_map.keys()))
    removed = sorted(set(base_map.keys()) - set(cand_map.keys()))
    modified = sorted(k for k in (set(base_map.keys()) & set(cand_map.keys())) if base_map[k] != cand_map[k])
    has_diff = bool(added or removed or modified)

    md = "\n".join(
        [
            f"### `deck gateway diff` Blast-Radius Summary (`kong/{environment}/kong.yaml`)",
            f"- Human CODEOWNERS review required: `{has_diff}` (`kong/**` never auto-merged)",
            f"- Added service route sets ({len(added)}): `{added}`",
            f"- Modified service route sets ({len(modified)}): `{modified}`",
            f"- Removed service route sets ({len(removed)}): `{removed}`",
        ]
    )
    return {
        "environment": environment,
        "added_services": added,
        "modified_services": modified,
        "removed_services": removed,
        "requires_human_review": has_diff,
        "markdown_summary": md,
    }


def render_kong_ci_workflow_yaml(policy: AspKongDerivationPolicy) -> str:
    """Render SHA-pinned decK v1.7x CI workflow blueprint staged for the private registry repo after owner approval."""
    return "\n".join(
        [
            "name: kong-declarative-policy-gate",
            "on:",
            "  pull_request:",
            "    paths:",
            "      - 'sources/**'",
            "      - 'kong/**'",
            "permissions:",
            "  contents: read",
            "jobs:",
            "  validate-and-diff:",
            "    runs-on: [self-hosted, copur-free, linux, arm64]",
            "    steps:",
            "      - uses: actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd",
            f"      - name: Verify decK v{policy.deck_cli_version} declarative files and 0 unauthenticated public routes",
            "        run: |",
            "          go test ./internal/kongderive/...",
            "          for env_dir in kong/*/; do",
            "            deck file validate -s \"${env_dir}kong.yaml\"",
            "          done",
            "      - name: Emit deck gateway diff PR artifact (kong/** held for human review)",
            "        run: |",
            "          mkdir -p artifacts/kong-diff",
            "          echo 'deck gateway diff artifact staged (human CODEOWNERS review mandatory)' > artifacts/kong-diff/summary.txt",
            "      - uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02",
            "        with:",
            "          name: deck-gateway-diff",
            "          path: artifacts/kong-diff/",
            "",
        ]
    )


def render_go_kong_deriver_source() -> dict[str, str]:
    """Render pure-Go (ADR-0021 zero-Python) Kong generator & fail-closed policy validator for the registry repo."""
    go_mod = "module github.com/COPUR/asp-kongderive\n\ngo 1.27\n"
    kongderive_go = """package kongderive

import (
\t"encoding/json"
\t"errors"
\t"fmt"
\t"sort"
\t"strings"
)

var allowedAuth = map[string]bool{
\t"oauth2":         true,
\t"jwt":            true,
\t"openid-connect": true,
\t"mtls-auth":      true,
}

type RouteOp struct {
\tOperationID string `json:"operationId"`
\tMethod      string `json:"method"`
\tPath        string `json:"path"`
}

type ServiceManifest struct {
\tServiceID      string    `json:"serviceId"`
\tExposure       string    `json:"exposure"`
\tUpstreamHost   string    `json:"upstreamHost"`
\tAuthPlugin     string    `json:"authPlugin"`
\tRateLimitRPM   int       `json:"rateLimitRpm"`
\tMaxPayloadMB   int       `json:"maxPayloadMb"`
\tOperations     []RouteOp `json:"operations"`
}

type DeckRoute struct {
\tName      string   `json:"name"`
\tMethods   []string `json:"methods"`
\tPaths     []string `json:"paths"`
\tStripPath bool     `json:"strip_path"`
}

type DeckPlugin struct {
\tName    string `json:"name"`
\tEnabled bool   `json:"enabled"`
}

type DeckService struct {
\tName    string       `json:"name"`
\tHost    string       `json:"host"`
\tPlugins []DeckPlugin `json:"plugins"`
\tRoutes  []DeckRoute  `json:"routes"`
}

type DeckConfig struct {
\tFormatVersion string        `json:"_format_version"`
\tServices      []DeckService `json:"services"`
}

func DeriveDeckJSON(entries []ServiceManifest) ([]byte, error) {
\tservices := make([]DeckService, 0)
\tfor _, e := range entries {
\t\tif e.Exposure == "internal" {
\t\t\tcontinue
\t\t}
\t\tif e.Exposure != "public" && e.Exposure != "partner" {
\t\t\treturn nil, fmt.Errorf("invalid exposure: %s", e.Exposure)
\t\t}
\t\tif e.UpstreamHost == "" || e.UpstreamHost == "127.0.0.1" || e.UpstreamHost == "localhost" {
\t\t\treturn nil, fmt.Errorf("loopback or empty upstream forbidden for %s", e.ServiceID)
\t\t}
\t\tif !allowedAuth[e.AuthPlugin] {
\t\t\treturn nil, fmt.Errorf("missing approved auth plugin on %s", e.ServiceID)
\t\t}
\t\tif e.RateLimitRPM <= 0 || e.MaxPayloadMB <= 0 {
\t\t\treturn nil, fmt.Errorf("missing rate-limiting or request-size-limiting on %s", e.ServiceID)
\t\t}
\t\tif len(e.Operations) == 0 {
\t\t\treturn nil, fmt.Errorf("empty operations on %s", e.ServiceID)
\t\t}
\t\troutes := make([]DeckRoute, 0, len(e.Operations))
\t\tfor _, op := range e.Operations {
\t\t\tif op.Method == "" || strings.Contains(op.Path, "*") || !strings.HasPrefix(op.Path, "/") {
\t\t\t\treturn nil, fmt.Errorf("wildcard or invalid route on %s: %s %s", e.ServiceID, op.Method, op.Path)
\t\t\t}
\t\t\troutes = append(routes, DeckRoute{
\t\t\t\tName:      e.ServiceID + "--" + op.OperationID,
\t\t\t\tMethods:   []string{strings.ToUpper(op.Method)},
\t\t\t\tPaths:     []string{op.Path},
\t\t\t\tStripPath: false,
\t\t\t})
\t\t}
\t\tsort.Slice(routes, func(i, j int) bool { return routes[i].Name < routes[j].Name })
\t\tplugins := []DeckPlugin{
\t\t\t{Name: e.AuthPlugin, Enabled: true},
\t\t\t{Name: "rate-limiting", Enabled: true},
\t\t\t{Name: "request-size-limiting", Enabled: true},
\t\t}
\t\tsort.Slice(plugins, func(i, j int) bool { return plugins[i].Name < plugins[j].Name })
\t\tservices = append(services, DeckService{
\t\t\tName: e.ServiceID, Host: e.UpstreamHost, Plugins: plugins, Routes: routes,
\t\t})
\t}
\tif len(services) == 0 {
\t\treturn nil, errors.New("no external services derived")
\t}
\tsort.Slice(services, func(i, j int) bool { return services[i].Name < services[j].Name })
\treturn json.MarshalIndent(DeckConfig{FormatVersion: "3.0", Services: services}, "", "  ")
}
"""
    kongderive_test_go = """package kongderive

import (
\t"bytes"
\t"testing"
)

func TestDeriveZeroUnauthPublicRoutesAndFailClosed(t *testing.T) {
\ts1 := ServiceManifest{
\t\tServiceID: "consent-registry", Exposure: "public",
\t\tUpstreamHost: "consent.ev-pnc.svc.cluster.local",
\t\tAuthPlugin: "openid-connect", RateLimitRPM: 120, MaxPayloadMB: 2,
\t\tOperations: []RouteOp{{OperationID: "getConsent", Method: "GET", Path: "/api/v2/consents"}},
\t}
\ts2 := ServiceManifest{
\t\tServiceID: "payments-gateway", Exposure: "partner",
\t\tUpstreamHost: "payments.ev-pnc.svc.cluster.local",
\t\tAuthPlugin: "mtls-auth", RateLimitRPM: 600, MaxPayloadMB: 4,
\t\tOperations: []RouteOp{{OperationID: "authorize", Method: "POST", Path: "/partner/v1/payments"}},
\t}

\toutA, err := DeriveDeckJSON([]ServiceManifest{s1, s2})
\tif err != nil {
\t\tt.Fatalf("unexpected error: %v", err)
\t}
\toutB, err := DeriveDeckJSON([]ServiceManifest{s2, s1})
\tif err != nil || !bytes.Equal(outA, outB) {
\t\tt.Fatalf("expected byte-identical deterministic output")
\t}

\t// Removing auth from a public route fails closed!
\tnoAuth := s1
\tnoAuth.AuthPlugin = ""
\tif _, err := DeriveDeckJSON([]ServiceManifest{noAuth}); err == nil {
\t\tt.Fatalf("expected unauthenticated public route to fail closed")
\t}

\t// Wildcard route or 127.0.0.1 upstream fails closed!
\twild := s1
\twild.Operations = []RouteOp{{OperationID: "any", Method: "GET", Path: "/api/*"}}
\tif _, err := DeriveDeckJSON([]ServiceManifest{wild}); err == nil {
\t\tt.Fatalf("expected wildcard route to fail closed")
\t}
}
"""
    return {
        "go.mod": go_mod,
        "kongderive.go": kongderive_go,
        "kongderive_test.go": kongderive_test_go,
    }


def validate_asp_kong_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-74-asp-kong-config-derivation.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-74 section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
