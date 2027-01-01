"""Red-first TDD unit & acceptance tests for PLT-74:
[EL-2.5] Api-Souq-Plus Kong declarative config derivation + fail-closed auth/route
policy gate (kong/** human-reviewed).

Trace: PLT-74 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-74 / UC-PLT-47 / PLT-FS-10 / PLT-F56
Gherkin: features/backlog/plt_74.feature
"""

from __future__ import annotations

import copy
import pathlib
import shutil
import subprocess
import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_74.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-74-asp-kong-config-derivation.md"


def _sample_manifest_entries() -> list[dict]:
    return [
        {
            "product": "Consent",
            "repository": "COPUR/EV_PnC_Consent_registry",
            "serviceId": "consent-registry",
            "contractId": "consent-public-api",
            "version": "2.0.0",
            "exposure": "public",
            "upstreamHost": "consent-registry.ev-pnc.svc.cluster.local",
            "upstreamPort": 8443,
            "upstreamProtocol": "https",
            "gateway": {
                "basePath": "/api/v2/consents",
                "authPlugin": "openid-connect",
                "authPolicyRef": "evpnc-public-oidc",
                "rateLimitProfile": "public-standard",
                "maxPayloadMb": 2,
            },
            "operations": [
                {"operationId": "getConsent", "method": "GET", "path": "/api/v2/consents/{consentId}"},
                {"operationId": "createConsent", "method": "POST", "path": "/api/v2/consents"},
            ],
        },
        {
            "product": "Payments",
            "repository": "COPUR/EV_PNC_payments",
            "serviceId": "payments-gateway",
            "contractId": "payments-partner-api",
            "version": "1.4.0",
            "exposure": "partner",
            "upstreamHost": "payments-gateway.ev-pnc.svc.cluster.local",
            "upstreamPort": 8443,
            "upstreamProtocol": "https",
            "gateway": {
                "basePath": "/partner/v1/payments",
                "authPlugin": "mtls-auth",
                "authPolicyRef": "evpnc-partner-mtls",
                "rateLimitProfile": "partner-burst",
                "maxPayloadMb": 4,
            },
            "operations": [
                {"operationId": "authorizePayment", "method": "POST", "path": "/partner/v1/payments/authorize"},
            ],
        },
        {
            "product": "Telemetry",
            "repository": "COPUR/EV_PNC_telemetry",
            "serviceId": "telemetry-collector",
            "contractId": "telemetry-internal-api",
            "version": "1.0.0",
            "exposure": "internal",
            "upstreamHost": "telemetry.ev-pnc.svc.cluster.local",
            "upstreamPort": 8080,
            "upstreamProtocol": "http",
            "gateway": {},
            "operations": [
                {"operationId": "pushMetrics", "method": "POST", "path": "/internal/v1/metrics"},
            ],
        },
    ]


def test_plt_74_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_74.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-74",
        "@EL-2.5",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-74",
        "@UC-PLT-47",
        "@PLT-FS-10",
        "@PLT-F56",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_asp_kong_derivation_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.asp_kong_derivation_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-74"
    assert defaults["registry_repo"] == "COPUR/Api-Souq-Plus"
    assert defaults["owner_push_approved"] is False
    assert defaults["environments"] == ("staging", "prod")
    assert defaults["deck_format_version"] == "3.0"
    assert defaults["deck_cli_version"] == "1.7.0"
    assert defaults["default_max_payload_mb"] == 2
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/asp-kong-derivation/api-souq-plus-registry/mvp-1/kong-fail-closed-policy-gate/v01/derive-kong-config"
    )

    over = config.asp_kong_derivation_env(
        {
            "CHIEF_ASP_KONG_ENABLED": "false",
            "CHIEF_ASP_REPO_PUSH_APPROVED": "true",
            "CHIEF_ASP_KONG_ENVIRONMENTS": "dev,staging,prod",
            "CHIEF_ASP_KONG_MAX_PAYLOAD_MB": "5",
        }
    )
    assert over["enabled"] is False
    assert over["owner_push_approved"] is True
    assert over["environments"] == ("dev", "staging", "prod")
    assert over["default_max_payload_mb"] == 5

    for bad_env in (
        {"CHIEF_ASP_KONG_ENABLED": "maybe"},
        {"CHIEF_ASP_REPO_PUSH_APPROVED": "maybe"},
        {"CHIEF_ASP_KONG_ENVIRONMENTS": ""},
        {"CHIEF_ASP_KONG_ENVIRONMENTS": "prod,invalid env!"},
        {"CHIEF_ASP_KONG_DECK_VERSION": "2.0.0"},
        {"CHIEF_ASP_KONG_MAX_PAYLOAD_MB": "0"},
        {"CHIEF_ASP_KONG_MAX_PAYLOAD_MB": "999"},
        {"CHIEF_ASP_KONG_MAX_PAYLOAD_MB": "nan"},
        {"CHIEF_ASP_KONG_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.asp_kong_derivation_env(bad_env)


def test_kong_derivation_zero_unauth_public_routes_deck_validate_diff_and_human_hold(tmp_path):
    from orchestrator import config, asp_kong_derivation as kd, asp_registry_repo_gov as gov

    policy = kd.AspKongDerivationPolicy.from_env(config.asp_kong_derivation_env({}))
    entries = _sample_manifest_entries()

    out_file = tmp_path / "kong" / "prod" / "kong.yaml"
    res = kd.derive_kong_deck_config(entries, "prod", policy, write_path=out_file)
    assert res.ok is True, f"unexpected violations: {res.violations}"
    assert out_file.is_file()

    # AC(1) & AC(2): 0 unauthenticated public routes + deck file validate green!
    val_errors = kd.validate_deck_file(res.yaml_bytes, policy)
    assert val_errors == []

    deck_doc = yaml.safe_load(res.yaml_bytes.decode("utf-8"))
    assert deck_doc["_format_version"] == "3.0"
    # Internal service (telemetry-collector) MUST NOT be exposed on external Kong!
    svc_names = [s["name"] for s in deck_doc["services"]]
    assert svc_names == ["consent-registry", "payments-gateway"]

    for svc in deck_doc["services"]:
        assert "127.0.0.1" not in svc["host"] and "localhost" not in svc["host"]
        plugin_names = {p["name"] for p in svc["plugins"]}
        assert plugin_names & kd.ALLOWED_AUTH_PLUGINS, f"service {svc['name']} missing auth plugin"
        assert "rate-limiting" in plugin_names
        assert "request-size-limiting" in plugin_names
        for route in svc["routes"]:
            assert route["methods"], "explicit HTTP methods required"
            assert route["strip_path"] is False
            for p in route["paths"]:
                assert "*" not in p, f"wildcard pass-through forbidden: {p}"

    # Byte-identical determinism across reversed input shard order!
    res_rev = kd.derive_kong_deck_config(list(reversed(entries)), "prod", policy)
    assert res_rev.ok is True
    assert res_rev.yaml_bytes == res.yaml_bytes

    # PR `deck gateway diff` artifact report: compares baseline vs candidate per-service route sets!
    baseline_res = kd.derive_kong_deck_config(entries[:1], "prod", policy)
    diff_report = kd.render_deck_gateway_diff_report(
        baseline_yaml=baseline_res.yaml_bytes,
        candidate_yaml=res.yaml_bytes,
        environment="prod",
    )
    assert "payments-gateway" in diff_report["added_services"]
    assert diff_report["requires_human_review"] is True
    assert "deck gateway diff" in diff_report["markdown_summary"]

    # AC(4): kong/** diff CANNOT be auto-merged — integrates directly with PLT-72 bot-PR evaluator!
    gov_policy = gov.AspRepoGovPolicy.from_env(config.asp_registry_repo_gov_env({}))
    kong_pr = gov.BotRegistryPR(
        opener_login="asp-registry-sync[bot]",
        merger_login="cicd-agent[bot]",
        changed_paths=("sources/COPUR/EV_PnC_Consent_registry/shard.json", "kong/prod/kong.yaml"),
        adds_public_exposure=False,
        has_breaking_transition=False,
        all_required_checks_green=True,
    )
    pr_verdict = gov.evaluate_bot_registry_pr(kong_pr, gov_policy)
    assert pr_verdict.verdict == "hold"
    assert any("ASP_SENSITIVE_PATH_HUMAN_HOLD:kong/prod/kong.yaml" == r for r in pr_verdict.hold_reasons)


def test_negative_removing_auth_from_public_route_wildcard_loopback_secret_and_missing_limits_fail_closed(tmp_path):
    from orchestrator import config, asp_kong_derivation as kd

    policy = kd.AspKongDerivationPolicy.from_env(config.asp_kong_derivation_env({}))
    disabled_policy = kd.AspKongDerivationPolicy.from_env(
        config.asp_kong_derivation_env({"CHIEF_ASP_KONG_ENABLED": "false"})
    )

    base_entries = _sample_manifest_entries()
    no_write = tmp_path / "never" / "kong.yaml"

    # Disabled policy fails closed without writing partial output.
    r_dis = kd.derive_kong_deck_config(base_entries, "prod", disabled_policy, write_path=no_write)
    assert not r_dis.ok and r_dis.violations == ("ASP_KONG_DERIVATION_DISABLED_FAIL_CLOSED",)
    assert not no_write.exists()

    # Unknown target environment fails closed.
    r_env = kd.derive_kong_deck_config(base_entries, "unknown-env", policy, write_path=no_write)
    assert not r_env.ok and "ASP_KONG_UNKNOWN_ENVIRONMENT:unknown-env" in r_env.violations

    # AC(3): Manifest change that removes auth from a public route MUST fail CI closed!
    no_auth = copy.deepcopy(base_entries)
    no_auth[0]["gateway"]["authPlugin"] = ""
    r_no_auth = kd.derive_kong_deck_config(no_auth, "prod", policy, write_path=no_write)
    assert not r_no_auth.ok
    assert any("ASP_KONG_MISSING_AUTH_PLUGIN:consent-registry" in v for v in r_no_auth.violations)
    assert not no_write.exists()

    # Missing rateLimitProfile or invalid maxPayloadMb fails closed.
    no_rl = copy.deepcopy(base_entries)
    no_rl[0]["gateway"]["rateLimitProfile"] = "unknown-profile"
    no_rl[1]["gateway"]["maxPayloadMb"] = 0
    r_no_rl = kd.derive_kong_deck_config(no_rl, "prod", policy, write_path=no_write)
    assert not r_no_rl.ok
    assert any("ASP_KONG_INVALID_RATE_LIMIT_PROFILE" in v for v in r_no_rl.violations)
    assert any("ASP_KONG_INVALID_REQUEST_SIZE_LIMIT" in v for v in r_no_rl.violations)

    # Wildcard pass-through path, missing HTTP method, loopback 127.0.0.1 upstream, and secret leak all fail closed.
    bad_route = copy.deepcopy(base_entries)
    bad_route[0]["upstreamHost"] = "127.0.0.1"
    bad_route[0]["operations"].append({"operationId": "wildcardPass", "method": "GET", "path": "/api/v2/*"})
    bad_route[0]["operations"].append({"operationId": "badMethod", "method": "TRACE", "path": "/api/v2/consents"})
    bad_route[1]["gateway"]["authPolicyRef"] = "client_secret=superSecretInlineValue123"
    r_bad = kd.derive_kong_deck_config(bad_route, "prod", policy, write_path=no_write)
    assert not r_bad.ok
    for expected in (
        "ASP_KONG_LOOPBACK_UPSTREAM_FORBIDDEN",
        "ASP_KONG_WILDCARD_ROUTE_FORBIDDEN",
        "ASP_KONG_UNSUPPORTED_HTTP_METHOD",
        "ASP_KONG_INLINE_SECRET_FORBIDDEN",
    ):
        assert any(expected in v for v in r_bad.violations), f"expected {expected} in {r_bad.violations}"
    assert not no_write.exists()

    # Tampered raw deck YAML (e.g. hand-edited kong.yaml removing auth plugin or adding wildcard / 127.0.0.1) fails validate_deck_file!
    tampered_yaml = yaml.safe_dump(
        {
            "_format_version": "3.0",
            "services": [
                {
                    "name": "rogue-public-svc",
                    "host": "127.0.0.1",
                    "port": 8080,
                    "protocol": "http",
                    "tags": ["exposure:public", "service:rogue-public-svc"],
                    "plugins": [],
                    "routes": [
                        {
                            "name": "rogue-wildcard",
                            "methods": [],
                            "paths": ["/*"],
                            "strip_path": True,
                        }
                    ],
                }
            ],
        }
    ).encode("utf-8")
    tamper_errs = kd.validate_deck_file(tampered_yaml, policy)
    assert len(tamper_errs) >= 5
    assert kd.validate_deck_file(b":::not-yaml:::[", policy) != []
    assert kd.validate_deck_file(b"_format_version: '1.0'\nservices: []\n", policy) != []


def test_go_deriver_blueprint_ci_workflow_and_markdown_hygiene(tmp_path):
    from orchestrator import config, asp_kong_derivation as kd

    policy = kd.AspKongDerivationPolicy.from_env(config.asp_kong_derivation_env({}))

    # 1. Canonical PLT-74 dossier completeness & strict anonymity.
    assert DOC_PATH.is_file(), f"missing canonical PLT-74 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert kd.validate_asp_kong_markdown(doc_text) == []
    assert kd.validate_asp_kong_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in kd.validate_asp_kong_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )

    # 2. SHA-pinned decK v1.7x CI workflow blueprint verification.
    wf_yaml = kd.render_kong_ci_workflow_yaml(policy)
    wf_doc = yaml.safe_load(wf_yaml)
    assert wf_doc["permissions"] == {"contents": "read"}
    assert "deck file validate" in wf_yaml
    assert "deck gateway diff" in wf_yaml
    assert "1.7." in wf_yaml

    # 3. Pure-Go (ADR-0021 zero-Python) Kong generator & policy-gate blueprint compiles and passes `go test`!
    go_files = kd.render_go_kong_deriver_source()
    assert "go.mod" in go_files and "kongderive.go" in go_files and "kongderive_test.go" in go_files
    go_dir = tmp_path / "go-kongderive-verify"
    go_dir.mkdir(parents=True, exist_ok=True)
    for rel_name, content in go_files.items():
        target = go_dir / rel_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    go_bin = shutil.which("go") or str(pathlib.Path.home() / ".local" / "bin" / "go")
    proc = subprocess.run(
        [go_bin, "test", "-v", "./..."],
        cwd=str(go_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"Go Kong deriver failed go test:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
