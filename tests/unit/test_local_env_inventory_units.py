"""Red-first TDD unit & acceptance tests for PLT-66:
[LOCAL-ENV] Yerel kurulum envanteri (Docker / Docker MCP Toolkit / araçlar) & [DOCKER-REQ] safety gates.

Trace: PLT-66 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-66
Gherkin: features/backlog/plt_66.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_66.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-66-local-env-inventory.md"


def test_plt_66_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_66.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-66",
        "@LOCAL-ENV",
        "@DOCKER-REQ",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-66",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_local_env_inventory_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.local_env_inventory_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-66"
    assert defaults["max_commands"] == 5
    assert defaults["default_mem_limit"] == "512m"
    assert defaults["default_cpus"] == 1
    assert defaults["dec_board"] == "DEC"

    custom = config.local_env_inventory_env(
        {
            "CHIEF_LOCAL_ENV_ENABLED": "false",
            "CHIEF_LOCAL_ENV_MAX_CMDS": "3",
            "CHIEF_LOCAL_ENV_DEFAULT_MEM": "256m",
            "CHIEF_LOCAL_ENV_DEFAULT_CPUS": "2",
            "CHIEF_LOCAL_ENV_DEC_BOARD": "DEC",
        }
    )
    assert custom["enabled"] is False
    assert custom["max_commands"] == 3
    assert custom["default_mem_limit"] == "256m"
    assert custom["default_cpus"] == 2

    for bad_env in (
        {"CHIEF_LOCAL_ENV_ENABLED": "maybe"},
        {"CHIEF_LOCAL_ENV_MAX_CMDS": "0"},
        {"CHIEF_LOCAL_ENV_MAX_CMDS": "9"},
        {"CHIEF_LOCAL_ENV_MAX_CMDS": "nan"},
        {"CHIEF_LOCAL_ENV_DEFAULT_MEM": "16g"},
        {"CHIEF_LOCAL_ENV_DEFAULT_CPUS": "0"},
        {"CHIEF_LOCAL_ENV_DEC_BOARD": "   "},
    ):
        with pytest.raises(config.ConfigError):
            config.local_env_inventory_env(bad_env)


def test_baseline_inventory_direct_docker_req_and_destructive_dec_gate():
    from orchestrator import config, local_env_inventory as inv

    assert DOC_PATH.is_file(), f"missing canonical PLT-66 inventory doc: {DOC_PATH}"
    doc_errors = inv.validate_local_env_markdown(DOC_PATH.read_text(encoding="utf-8"))
    assert doc_errors == [], f"PLT-66 markdown errors: {doc_errors}"

    snap = inv.BASELINE_LOCAL_ENV_SNAPSHOT
    assert len(snap.running_containers) == 7
    assert "ah-kaneo" in snap.protected_containers
    assert "default" in snap.mcp_profiles and "dev_workflow" in snap.mcp_profiles

    policy = inv.LocalEnvPolicy.from_env(config.local_env_inventory_env({}))

    # 1. Direct non-destructive [DOCKER-REQ] with FILE: + bounded run req-* + compose + mcp ls.
    direct_text = "\n".join(
        [
            "[DOCKER-REQ] smoke check demo stack",
            "FILE: demo-stack/compose.yml",
            "```yaml",
            "services:",
            "  web:",
            "    image: nginx:1.27-alpine",
            "```",
            "CMD: ps all",
            "CMD: logs req-smoke tail=50",
            "CMD: run req-smoke alpine:3.20 --port 18080:8080",
            "CMD: compose demo-stack ps",
            "CMD: mcp ls",
        ]
    )
    verdict = inv.evaluate_docker_request(direct_text, policy)
    assert verdict.allowed is True
    assert verdict.requires_dec_approval is False
    assert verdict.violations == ()
    assert len(verdict.commands) == 5
    assert verdict.files == ("demo-stack/compose.yml",)
    assert verdict.default_mem_limit == "512m" and verdict.default_cpus == 1

    # 2. Destructive command (rm / rmi / compose down / mcp remove) without Accepted DEC -> holds for DEC approval.
    destructive_text = "\n".join(
        [
            "[DOCKER-REQ] tear down demo stack",
            "CMD: compose demo-stack down",
        ]
    )
    v_hold = inv.evaluate_docker_request(destructive_text, policy)
    assert v_hold.allowed is False
    assert v_hold.requires_dec_approval is True
    assert "DOCKER_REQ_DESTRUCTIVE_REQUIRES_DEC_ACCEPTED" in v_hold.violations

    # Once owner approves linked DEC card (Accepted), destructive command on non-protected target is permitted.
    v_approved = inv.evaluate_docker_request(
        destructive_text, policy, dec_card_id="DEC-51", dec_status="Accepted"
    )
    assert v_approved.allowed is True
    assert v_approved.requires_dec_approval is True
    assert v_approved.violations == ()


def test_docker_req_fails_closed_on_protected_prune_privileged_mount_prefix_and_limits():
    from orchestrator import config, local_env_inventory as inv

    policy = inv.LocalEnvPolicy.from_env(config.local_env_inventory_env({}))

    # Disabled policy fails closed.
    dis_policy = inv.LocalEnvPolicy.from_env(
        config.local_env_inventory_env({"CHIEF_LOCAL_ENV_ENABLED": "false"})
    )
    v_dis = inv.evaluate_docker_request("[DOCKER-REQ] check\nCMD: ps\n", dis_policy)
    assert not v_dis.allowed and v_dis.violations == ("LOCAL_ENV_POLICY_DISABLED_FAIL_CLOSED",)

    # Missing [DOCKER-REQ] header or 0 / >5 CMD lines fails closed.
    for bad_req, code in (
        ("CMD: ps\n", "DOCKER_REQ_HEADER_MISSING"),
        ("[DOCKER-REQ] empty\n", "DOCKER_REQ_NO_COMMANDS"),
        (
            "[DOCKER-REQ] too many\n" + "\n".join(["CMD: ps"] * 6),
            "DOCKER_REQ_MAX_COMMANDS_EXCEEDED",
        ),
    ):
        v = inv.evaluate_docker_request(bad_req, policy)
        assert not v.allowed and code in v.violations

    # Forbidden permanent bans: protected containers, system/volume prune, volume rm, privileged/docker.sock/host mount, env/secret read, resource mutation.
    forbidden_cases = [
        ("[DOCKER-REQ] touch kaneo\nCMD: restart agent-squads-kaneo", "DOCKER_REQ_PROTECTED_TARGET_FORBIDDEN"),
        ("[DOCKER-REQ] touch ah-kaneo\nCMD: stop ah-kaneo", "DOCKER_REQ_PROTECTED_TARGET_FORBIDDEN"),
        ("[DOCKER-REQ] prune\nCMD: system prune", "DOCKER_REQ_PRUNE_OR_VOLUME_RM_FORBIDDEN"),
        ("[DOCKER-REQ] vol rm\nCMD: volume rm kaneo_data", "DOCKER_REQ_PRUNE_OR_VOLUME_RM_FORBIDDEN"),
        (
            "[DOCKER-REQ] priv\nCMD: run req-bad alpine:3.20 --privileged",
            "DOCKER_REQ_PRIVILEGED_OR_HOST_MOUNT_FORBIDDEN",
        ),
        (
            "[DOCKER-REQ] sock\nCMD: run req-bad alpine:3.20 -v /var/run/docker.sock:/var/run/docker.sock",
            "DOCKER_REQ_PRIVILEGED_OR_HOST_MOUNT_FORBIDDEN",
        ),
        (
            "[DOCKER-REQ] secret\nCMD: inspect ah-postgres --format {{.Config.Env}}",
            "DOCKER_REQ_PROTECTED_TARGET_FORBIDDEN",
        ),
        (
            "[DOCKER-REQ] env dump\nCMD: logs req-a --dump-secrets",
            "DOCKER_REQ_SECRET_OR_RESOURCE_MUTATION_FORBIDDEN",
        ),
        (
            "[DOCKER-REQ] bad name\nCMD: run my-box alpine:3.20",
            "DOCKER_REQ_RUN_NAME_MUST_START_WITH_REQ_PREFIX",
        ),
        (
            "[DOCKER-REQ] unknown verb\nCMD: exec req-a sh",
            "DOCKER_REQ_UNSUPPORTED_COMMAND",
        ),
        (
            "[DOCKER-REQ] bad file\nFILE: ../escape/compose.yml\nCMD: ps",
            "DOCKER_REQ_INVALID_STACK_FILE_PATH",
        ),
    ]
    for text, expected_code in forbidden_cases:
        verdict = inv.evaluate_docker_request(text, policy)
        assert not verdict.allowed, f"expected rejection for: {text}"
        assert expected_code in verdict.violations, f"expected {expected_code}, got {verdict.violations}"


def test_docker_audit_ledger_idempotency_and_markdown_hygiene(tmp_path):
    from orchestrator import config, local_env_inventory as inv

    policy = inv.LocalEnvPolicy.from_env(config.local_env_inventory_env({}))
    ledger = inv.DockerAuditLedger(tmp_path / "docker-audit.json", policy=policy)

    req_text = "[DOCKER-REQ] check containers\nCMD: ps all\nCMD: stats\n"
    first = ledger.record(req_text, actor_squad="PLT")
    assert first["recorded"] is True and first["duplicate"] is False

    # Re-submitting identical request is idempotent.
    second = ledger.record(req_text, actor_squad="PLT")
    assert second["recorded"] is False and second["duplicate"] is True
    assert len(ledger.entries()) == 1

    # Rejected request is not written to the ledger.
    bad = ledger.record("[DOCKER-REQ] bad\nCMD: system prune\n", actor_squad="PLT")
    assert bad["recorded"] is False and bad["violations"]
    assert len(ledger.entries()) == 1

    # Markdown validator catches missing sections, leaked tokens, and PII emails.
    assert inv.validate_local_env_markdown("# Incomplete\n") != []
    good_md = DOC_PATH.read_text(encoding="utf-8")
    assert any(
        "anonymity" in err
        for err in inv.validate_local_env_markdown(good_md + "\nContact: test@gmail.com\n")
    )
    assert any(
        "secret" in err
        for err in inv.validate_local_env_markdown(good_md + "\nAPI_TOKEN=supersecretvalue123456\n")
    )
