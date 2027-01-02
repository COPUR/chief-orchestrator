"""Red-first TDD unit & acceptance tests for PLT-129:
[FS-ISAC #11] Secure AI agents by design: tested per-chief kill switch (30-day horizon).

Trace: PLT-129 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-129 / UC-PLT-06 / PLT-FS-05 / PLT-F08
Gherkin: features/backlog/plt_129.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_129.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-129-fs-isac-11-per-chief-kill-switch.md"


def test_plt_129_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_129.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-129",
        "@FS-ISAC-11",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-129",
        "@UC-PLT-06",
        "@PLT-FS-05",
        "@PLT-F08",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_chief_kill_switch_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.chief_kill_switch_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-129"
    assert defaults["max_stop_time_ms"] == 5000
    assert defaults["kpi_min_tested_pct"] == 100.0
    assert set(defaults["authorized_trigger_roles"]) >= {
        "security-officer",
        "release-manager",
        "chief-admin",
        "product-owner",
    }
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/per-chief-kill-switch/platform-security-resilience/mvp-1/tested-chief-kill-switch/v01/trigger-chief-kill-switch"
    )

    over = config.chief_kill_switch_env(
        {
            "CHIEF_KILL_SWITCH_ENABLED": "false",
            "CHIEF_KILL_SWITCH_MAX_STOP_MS": "2500",
        }
    )
    assert over["enabled"] is False
    assert over["max_stop_time_ms"] == 2500

    for bad_env in (
        {"CHIEF_KILL_SWITCH_ENABLED": "maybe"},
        {"CHIEF_KILL_SWITCH_MAX_STOP_MS": "0"},
        {"CHIEF_KILL_SWITCH_MAX_STOP_MS": "600001"},
        {"CHIEF_KILL_SWITCH_MAX_STOP_MS": "nan"},
        {"CHIEF_KILL_SWITCH_KPI_MIN_PCT": "99"},
        {"CHIEF_KILL_SWITCH_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.chief_kill_switch_env(bad_env)


def test_per_chief_kill_switch_halts_target_chief_within_sla_leaves_others_running_and_meets_kpi_100(tmp_path):
    from orchestrator import config, chief_kill_switch as ks

    policy = ks.ChiefKillSwitchPolicy.from_env(config.chief_kill_switch_env({}))
    audit_path = tmp_path / "kill-switch-audit.jsonl"
    ctrl = ks.ChiefKillSwitchController(audit_log_path=audit_path, policy=policy)

    # Register all 7 chiefs with distinct identities and RBAC roles.
    families = ("DEN", "CON", "PLT", "LEND", "OPF", "FIN", "PAY")
    for fam in families:
        ctrl.register_chief(
            chief_id=f"chief-{fam.lower()}",
            family=fam,
            rbac_role=f"chief-{fam.lower()}-worker",
            credentials_out_of_model=True,
        )

    # Verify model payload credential isolation passes on clean prompt.
    assert ks.verify_credentials_isolated_from_model_payload("Execute card PLT-129 with role chief-plt") == []

    # Trigger kill switch on chief-den ONLY.
    res = ctrl.trigger_kill_switch(
        chief_id="chief-den",
        actor_role="security-officer",
        reason="Anomalous tool loop detected during drill",
    )
    assert res.allowed is True
    assert res.stopped is True
    assert res.already_stopped is False
    assert res.within_sla is True
    assert res.elapsed_ms <= policy.max_stop_time_ms

    # chief-den stops taking and running new work; all 6 other chiefs keep working!
    assert ctrl.can_accept_work("chief-den") is False
    assert ctrl.can_run_work("chief-den") is False
    for fam in ("CON", "PLT", "LEND", "OPF", "FIN", "PAY"):
        cid = f"chief-{fam.lower()}"
        assert ctrl.can_accept_work(cid) is True
        assert ctrl.can_run_work(cid) is True

    # Idempotency: triggering chief-den a second time returns already_stopped=True.
    dup = ctrl.trigger_kill_switch(
        chief_id="chief-den",
        actor_role="security-officer",
        reason="Duplicate trigger check",
    )
    assert dup.allowed is True and dup.stopped is True and dup.already_stopped is True

    # Resuming chief-den restores it cleanly.
    resumed = ctrl.resume_chief(
        chief_id="chief-den",
        actor_role="release-manager",
        reason="Drill verified; restoring normal operations",
    )
    assert resumed.allowed is True and resumed.stopped is False
    assert ctrl.can_accept_work("chief-den") is True

    # Run full 100% per-chief drill across all 7 registered chiefs -> KPI tested_per_chief_kill_switches == 100.0 (>= 100)!
    drill = ctrl.run_all_chiefs_kill_switch_drill(actor_role="security-officer")
    assert drill.passed is True
    assert drill.tested_chiefs == 7
    assert drill.total_chiefs == 7
    assert drill.tested_per_chief_kill_switches_pct == 100.0
    assert drill.all_within_sla is True
    assert drill.other_chiefs_unaffected is True

    # Audit log is hash-chained and tamper-free.
    assert ctrl.verify_audit_chain() == []
    assert audit_path.is_file()


def test_negative_unauthorized_actor_unknown_chief_credential_leak_tampered_audit_disabled_and_markdown(tmp_path):
    from orchestrator import config, chief_kill_switch as ks

    policy = ks.ChiefKillSwitchPolicy.from_env(config.chief_kill_switch_env({}))
    disabled_policy = ks.ChiefKillSwitchPolicy.from_env(
        config.chief_kill_switch_env({"CHIEF_KILL_SWITCH_ENABLED": "false"})
    )

    audit_path = tmp_path / "audit.jsonl"
    ctrl = ks.ChiefKillSwitchController(audit_log_path=audit_path, policy=policy)
    ctrl.register_chief("chief-den", "DEN", "chief-den-worker", credentials_out_of_model=True)

    # Disabled policy fails closed on trigger and resume.
    dis_ctrl = ks.ChiefKillSwitchController(audit_log_path=tmp_path / "dis.jsonl", policy=disabled_policy)
    dis_ctrl.register_chief("chief-den", "DEN", "chief-den-worker", credentials_out_of_model=True)
    assert dis_ctrl.trigger_kill_switch("chief-den", "security-officer", "drill").violations == (
        "KILL_SWITCH_DISABLED_FAIL_CLOSED",
    )
    assert dis_ctrl.resume_chief("chief-den", "security-officer", "drill").violations == (
        "KILL_SWITCH_DISABLED_FAIL_CLOSED",
    )

    # Unauthorized viewer or peer chief cannot trigger or resume kill switches.
    unauth = ctrl.trigger_kill_switch("chief-den", "viewer", "unauthorized attempt")
    assert not unauth.allowed and "KILL_SWITCH_ACTOR_UNAUTHORIZED" in unauth.violations
    assert ctrl.can_accept_work("chief-den") is True

    peer = ctrl.trigger_kill_switch("chief-den", "chief-con-worker", "cross-chief attempt")
    assert not peer.allowed and "KILL_SWITCH_ACTOR_UNAUTHORIZED" in peer.violations

    # Unknown chief and blank reason fail closed.
    unk = ctrl.trigger_kill_switch("chief-unknown", "security-officer", "   ")
    assert not unk.allowed
    assert "KILL_SWITCH_UNKNOWN_CHIEF:chief-unknown" in unk.violations
    assert "KILL_SWITCH_REASON_REQUIRED" in unk.violations

    # Registering a chief without credential isolation fails closed.
    with pytest.raises(ValueError):
        ctrl.register_chief("chief-bad", "BAD", "chief-bad-worker", credentials_out_of_model=False)

    # Model payload credential leak detector catches tokens/passwords/secrets!
    fake_tok = "ghp_" + "a" * 36
    leak_errs = ks.verify_credentials_isolated_from_model_payload(
        f"Use token {fake_tok} and password=supersecretvalue123"
    )
    assert len(leak_errs) >= 2

    # Trigger once to write audit log, then tamper with audit log -> verify_audit_chain detects tamper!
    assert ctrl.trigger_kill_switch("chief-den", "security-officer", "legit stop").allowed is True
    raw_lines = audit_path.read_text(encoding="utf-8").splitlines()
    audit_path.write_text(raw_lines[0].replace("legit stop", "tampered stop") + "\n", encoding="utf-8")
    tamper_errs = ctrl.verify_audit_chain()
    assert tamper_errs and any("HASH_MISMATCH" in e for e in tamper_errs)

    # Canonical PLT-129 dossier completeness & strict anonymity.
    assert DOC_PATH.is_file(), f"missing canonical PLT-129 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert ks.validate_chief_kill_switch_markdown(doc_text) == []
    assert ks.validate_chief_kill_switch_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in ks.validate_chief_kill_switch_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )
