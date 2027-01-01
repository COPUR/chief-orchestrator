"""Red-first TDD unit & acceptance tests for PLT-68:
[SEC-DEP] EV PnC dependency & pin hygiene: 20 repos missing dependabot.yml, unpinned Dockerfiles & Gradle/Go locks.

Trace: PLT-68 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-68 / UC-PLT-43 / PLT-FS-05 / PLT-F51
Gherkin: features/backlog/plt_68.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_68.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-68-evpnc-dependency-pin-hygiene.md"


def test_plt_68_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_68.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-68",
        "@SEC-DEP",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-68",
        "@UC-PLT-43",
        "@PLT-FS-05",
        "@PLT-F51",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_evpnc_pin_hygiene_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.evpnc_pin_hygiene_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-68"
    assert defaults["target_java_major"] == 25
    assert defaults["target_go_minor"] == "1.27"
    assert defaults["min_junit_bom"] == "5.12.2"
    assert defaults["caller_pr_el_signal"] is False
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/dependency-pin-hygiene/platform-security-resilience/mvp-1/dependabot-and-lock-pins/v01/enforce-dependency-pins"
    )

    signaled = config.evpnc_pin_hygiene_env(
        {
            "CHIEF_PIN_HYGIENE_ENABLED": "true",
            "CHIEF_PIN_HYGIENE_CALLER_PR_EL_SIGNAL": "true",
            "CHIEF_PIN_HYGIENE_JAVA_MAJOR": "25",
            "CHIEF_PIN_HYGIENE_GO_MINOR": "1.27",
        }
    )
    assert signaled["caller_pr_el_signal"] is True

    disabled = config.evpnc_pin_hygiene_env({"CHIEF_PIN_HYGIENE_ENABLED": "false"})
    assert disabled["enabled"] is False

    for bad_env in (
        {"CHIEF_PIN_HYGIENE_ENABLED": "maybe"},
        {"CHIEF_PIN_HYGIENE_CALLER_PR_EL_SIGNAL": "maybe"},
        {"CHIEF_PIN_HYGIENE_JAVA_MAJOR": "17"},
        {"CHIEF_PIN_HYGIENE_JAVA_MAJOR": "nan"},
        {"CHIEF_PIN_HYGIENE_GO_MINOR": "1.24"},
        {"CHIEF_PIN_HYGIENE_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.evpnc_pin_hygiene_env(bad_env)


def test_compliant_java_and_go_snapshots_dependabot_generator_and_el_signal_gate():
    from orchestrator import config, evpnc_pin_hygiene as ph

    assert DOC_PATH.is_file(), f"missing canonical PLT-68 doc: {DOC_PATH}"
    doc_errors = ph.validate_pin_hygiene_markdown(DOC_PATH.read_text(encoding="utf-8"))
    assert doc_errors == [], f"PLT-68 markdown errors: {doc_errors}"

    assert len(ph.CANONICAL_20_EVPNC_REPOS) == 20
    policy = ph.PinHygienePolicy.from_env(config.evpnc_pin_hygiene_env({}))

    dep_yml = ph.render_dependabot_yml(("github-actions", "gradle", "docker"))
    assert "package-ecosystem: \"github-actions\"" in dep_yml
    assert "package-ecosystem: \"gradle\"" in dep_yml
    assert "package-ecosystem: \"docker\"" in dep_yml
    # Idempotency of template generator
    assert ph.render_dependabot_yml(("github-actions", "gradle", "docker")) == dep_yml

    digest64 = "a" * 64
    sha40 = "d23441a48e516b6c34aea4fa41551a30e30af803"

    java_snap = ph.RepoPinSnapshot(
        repository="COPUR/EV_PNC_payments",
        dependabot_yml=dep_yml,
        dockerfile_text=(
            f"FROM eclipse-temurin:25-jdk-alpine@sha256:{digest64} AS build\n"
            f"FROM eclipse-temurin:25-jre-alpine@sha256:{digest64}\n"
        ),
        gradle_build_text=(
            "java { toolchain { languageVersion = JavaLanguageVersion.of(25) } }\n"
            "dependencies { testImplementation platform('org.junit:junit-bom:5.12.2') }\n"
        ),
        has_gradle_lockfile=True,
        gradle_wrapper_properties_text=f"distributionUrl=https\\://services.gradle.org/distributions/gradle-8.14-bin.zip\ndistributionSha256Sum={digest64}\n",
        workflow_texts=(f"steps:\n  - uses: actions/checkout@{sha40}\n",),
    )
    v_java = ph.evaluate_repo_pin_hygiene(java_snap, policy)
    assert v_java.compliant is True and v_java.violations == ()

    go_dep_yml = ph.render_dependabot_yml(("github-actions", "gomod", "docker"))
    go_snap = ph.RepoPinSnapshot(
        repository="COPUR/EV_PNC_planner",
        dependabot_yml=go_dep_yml,
        dockerfile_text=f"FROM golang:1.27.5-alpine@sha256:{digest64}\n",
        go_mod_text="module github.com/COPUR/EV_PNC_planner\n\ngo 1.27\n\nrequire gopkg.in/yaml.v3 v3.0.1\n",
        has_go_sum=True,
        workflow_texts=(f"steps:\n  - uses: actions/checkout@{sha40}\n",),
    )
    assert ph.evaluate_repo_pin_hygiene(go_snap, policy).compliant is True

    # Engineering Lead signal gate on caller review.yml / auditor.yml PRs:
    hold_snap = ph.RepoPinSnapshot(**{**go_snap.__dict__, "touches_caller_review_or_auditor_pr": True})
    v_hold = ph.evaluate_repo_pin_hygiene(hold_snap, policy)
    assert not v_hold.compliant and "CALLER_PR_AWAITS_EL_SIGNAL" in v_hold.violations

    signaled_policy = ph.PinHygienePolicy.from_env(
        config.evpnc_pin_hygiene_env({"CHIEF_PIN_HYGIENE_CALLER_PR_EL_SIGNAL": "true"})
    )
    assert ph.evaluate_repo_pin_hygiene(hold_snap, signaled_policy).compliant is True


def test_pin_hygiene_fails_closed_on_all_5_sec_dep_drift_categories():
    from orchestrator import config, evpnc_pin_hygiene as ph

    policy = ph.PinHygienePolicy.from_env(config.evpnc_pin_hygiene_env({}))
    dis_policy = ph.PinHygienePolicy.from_env(
        config.evpnc_pin_hygiene_env({"CHIEF_PIN_HYGIENE_ENABLED": "false"})
    )
    digest64 = "b" * 64

    # Disabled policy fails closed.
    v_dis = ph.evaluate_repo_pin_hygiene(
        ph.RepoPinSnapshot(repository="COPUR/EV_PNC_docs"), dis_policy
    )
    assert not v_dis.compliant and v_dis.violations == ("PIN_HYGIENE_DISABLED_FAIL_CLOSED",)

    # Unknown repo fails closed.
    v_unk = ph.evaluate_repo_pin_hygiene(
        ph.RepoPinSnapshot(repository="COPUR/unknown-repo"), policy
    )
    assert not v_unk.compliant and "PIN_HYGIENE_UNKNOWN_EVPNC_REPO" in v_unk.violations

    # Drift combination reproducing all 2026-12-04 Dependabot Watchdog findings:
    drifted = ph.RepoPinSnapshot(
        repository="COPUR/EV_PnC_Consent_testkit",
        dependabot_yml="",  # 1) missing dependabot.yml
        dockerfile_text="FROM eclipse-temurin:25-jre-alpine\n",  # 2) unpinned FROM without @sha256
        gradle_build_text=(
            "java { toolchain { languageVersion = JavaLanguageVersion.of(26) } }\n"  # Java 26 vs 25 mismatch
            "dependencies { testImplementation platform('org.junit:junit-bom:5.11.4') }\n"  # 4) old junit-bom
        ),
        has_gradle_lockfile=False,  # 4) missing gradle.lockfile
        gradle_wrapper_properties_text="distributionUrl=https\\://services.gradle.org/distributions/gradle-8.14-bin.zip\n",  # missing distributionSha256Sum
        go_mod_text="module x\n\ngo 1.24\n\nrequire example.com/pkg v1.0.0\n",  # 3) Go 1.24 + missing go.sum
        has_go_sum=False,
        workflow_texts=("steps:\n  - uses: actions/checkout@v4\n",),  # 5) unpinned @v4 action tag
    )
    v_drift = ph.evaluate_repo_pin_hygiene(drifted, policy)
    assert not v_drift.compliant
    for expected_code in (
        "MISSING_DEPENDABOT_YML",
        "DOCKERFILE_UNPINNED_BASE_IMAGE",
        "JAVA_VERSION_DRIFT_OR_MISMATCH",
        "GRADLE_LOCKFILE_MISSING",
        "GRADLE_WRAPPER_SHA256_MISSING",
        "JUNIT_BOM_BELOW_MINIMUM",
        "GO_TOOLCHAIN_VERSION_DRIFT",
        "GO_SUM_MISSING_FOR_DEPENDENCIES",
        "GITHUB_ACTION_NOT_SHA_PINNED",
    ):
        assert expected_code in v_drift.violations, f"missing {expected_code} in {v_drift.violations}"

    # Estate completeness check requires all 20 EV PnC repositories.
    partial_verdict = ph.evaluate_estate_completeness(["COPUR/EV_PNC_docs"])
    assert partial_verdict["complete"] is False and len(partial_verdict["missing_repositories"]) == 19
    full_verdict = ph.evaluate_estate_completeness(list(ph.CANONICAL_20_EVPNC_REPOS))
    assert full_verdict["complete"] is True and full_verdict["missing_repositories"] == []

    # Invalid ecosystem in render_dependabot_yml fails closed; markdown validator catches missing sections & PII.
    with pytest.raises(ValueError):
        ph.render_dependabot_yml(())
    with pytest.raises(ValueError):
        ph.render_dependabot_yml(("unknown-eco",))

    assert ph.validate_pin_hygiene_markdown("# Incomplete\n") != []
    good_md = DOC_PATH.read_text(encoding="utf-8")
    assert any(
        "anonymity" in err
        for err in ph.validate_pin_hygiene_markdown(good_md + f"\nLeak: user@gmail.com {digest64}\n")
    )
