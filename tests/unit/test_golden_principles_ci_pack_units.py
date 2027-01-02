"""Red-first TDD unit & acceptance tests for PLT-172:
Golden Principles CI Enforcement Pack (ArchUnit, Semgrep, gitleaks, golangci-lint for Go repos).

Trace: PLT-172 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-172 / UC-PLT-67 / PLT-FS-18 / PLT-F112
Gherkin: features/backlog/plt_172.feature & tests/acceptance/features/plt/112_golden_principles_ci_pack.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_172.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "112_golden_principles_ci_pack.feature"
POLICY_DIR = ROOT / "policy" / "golden-principles"
CI_PACK_DIR = POLICY_DIR / "ci-pack"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-172-golden-principles-ci-pack.md"


def test_plt_172_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@UC-PLT-67", "@PLT-FS-18", "@PLT-F112"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) >= 3
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_golden_principles_ci_pack_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.golden_principles_ci_pack_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-172"
    assert defaults["required_java_major"] == 25
    assert defaults["free_local_only"] is True
    assert defaults["policy_dir"].endswith("policy/golden-principles")
    assert defaults["go_linters"] == ("sqlclosecheck", "rowserrcheck")
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/golden-principles/production-ruleset-v4-governance/mvp-2/golden-principles-ci-pack/v01/run-archunit-rules"
    )

    over = config.golden_principles_ci_pack_env(
        {
            "CHIEF_GP_CI_PACK_ENABLED": "false",
            "CHIEF_GP_CI_PACK_JAVA_MAJOR": "25",
        }
    )
    assert over["enabled"] is False
    assert over["required_java_major"] == 25

    for bad_env in (
        {"CHIEF_GP_CI_PACK_ENABLED": "maybe"},
        {"CHIEF_GP_CI_PACK_JAVA_MAJOR": "21"},
        {"CHIEF_GP_CI_PACK_JAVA_MAJOR": "26"},
        {"CHIEF_GP_CI_PACK_JAVA_MAJOR": "27"},
        {"CHIEF_GP_CI_PACK_JAVA_MAJOR": "abc"},
        {"CHIEF_GP_CI_PACK_FREE_LOCAL_ONLY": "false"},
        {"CHIEF_GP_CI_PACK_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.golden_principles_ci_pack_env(bad_env)


def test_archunit_pack_flags_entity_leak_transactional_misuse_and_non_java25_while_clean_java25_passes(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, golden_principles_ci_pack as gpci

    policy = gpci.GoldenPrinciplesCiPackPolicy.from_env(config.golden_principles_ci_pack_env({}))

    # 1. Violating Java 25 Spring fixture: @Entity returned/accepted by controller, @Transactional on controller,
    #    self-invoking @Transactional service, and read query missing readOnly = true.
    bad_repo = tmp_path / "bad-java-repo"
    src_dir = bad_repo / "src" / "main" / "java" / "com" / "example"
    src_dir.mkdir(parents=True)
    (bad_repo / "pom.xml").write_text(
        "<project><properties><maven.compiler.release>25</maven.compiler.release></properties></project>\n",
        encoding="utf-8",
    )
    (src_dir / "AccountEntity.java").write_text(
        "package com.example;\n"
        "import jakarta.persistence.Entity;\n"
        "@Entity\n"
        "public class AccountEntity { public Long id; }\n",
        encoding="utf-8",
    )
    (src_dir / "AccountController.java").write_text(
        "package com.example;\n"
        "import org.springframework.transaction.annotation.Transactional;\n"
        "import org.springframework.web.bind.annotation.*;\n"
        "@RestController\n"
        "public class AccountController {\n"
        "    @Transactional\n"
        "    @GetMapping(\"/accounts\")\n"
        "    public AccountEntity getAccount(@RequestBody AccountEntity body) {\n"
        "        return body;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    (src_dir / "AccountService.java").write_text(
        "package com.example;\n"
        "import org.springframework.stereotype.Service;\n"
        "import org.springframework.transaction.annotation.Transactional;\n"
        "@Service\n"
        "public class AccountService {\n"
        "    @Transactional\n"
        "    public String findBalance(Long id) {\n"
        "        return this.loadLedger(id);\n"
        "    }\n"
        "    @Transactional\n"
        "    public String loadLedger(Long id) {\n"
        "        return \"ok\";\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    bad_res = gpci.evaluate_archunit_java_rules(bad_repo, policy=policy)
    assert bad_res.passed is False
    joined = "\n".join(bad_res.findings)
    assert "[BLOCKER][RULE-DB-05]" in joined
    assert "[BLOCKER][RULE-DB-01]" in joined
    assert "[CRITICAL][RULE-DB-02]" in joined
    assert any("self-invocation" in f.lower() for f in bad_res.findings)

    # 2. Clean Java 25 Spring fixture passes with 0 findings.
    clean_repo = tmp_path / "clean-java-repo"
    clean_src = clean_repo / "src" / "main" / "java" / "com" / "example"
    clean_src.mkdir(parents=True)
    (clean_repo / "pom.xml").write_text(
        "<project><properties><maven.compiler.release>25</maven.compiler.release></properties></project>\n",
        encoding="utf-8",
    )
    (clean_src / "AccountEntity.java").write_text(
        "package com.example;\n@Entity\npublic class AccountEntity {}\n",
        encoding="utf-8",
    )
    (clean_src / "AccountDto.java").write_text(
        "package com.example;\npublic record AccountDto(Long id) {}\n",
        encoding="utf-8",
    )
    (clean_src / "AccountController.java").write_text(
        "package com.example;\n"
        "@RestController\n"
        "public class AccountController {\n"
        "    @GetMapping(\"/accounts\")\n"
        "    public AccountDto getAccount(@RequestBody AccountDto body) { return body; }\n"
        "}\n",
        encoding="utf-8",
    )
    (clean_src / "AccountService.java").write_text(
        "package com.example;\n"
        "@Service\n"
        "public class AccountService {\n"
        "    @Transactional(readOnly = true)\n"
        "    public AccountDto findAccount(Long id) { return new AccountDto(id); }\n"
        "}\n",
        encoding="utf-8",
    )
    clean_res = gpci.evaluate_archunit_java_rules(clean_repo, policy=policy)
    assert clean_res.passed is True, f"unexpected findings: {clean_res.findings}"
    assert clean_res.findings == ()

    # 3. Non-LTS Java 26/27 in pom.xml fails closed (DEC-02).
    (clean_repo / "pom.xml").write_text(
        "<project><properties><maven.compiler.release>26</maven.compiler.release></properties></project>\n",
        encoding="utf-8",
    )
    java26_res = gpci.evaluate_archunit_java_rules(clean_repo, policy=policy)
    assert java26_res.passed is False
    assert any("RULE-JAVA-01" in f for f in java26_res.findings)

    # 4. Canonical ArchUnit Java source template exists in policy/golden-principles/ci-pack/archunit/
    arch_java = CI_PACK_DIR / "archunit" / "GoldenPrinciplesArchTest.java"
    assert arch_java.is_file()
    arch_text = arch_java.read_text(encoding="utf-8")
    for token in ("RULE-DB-05", "RULE-DB-01", "RULE-DB-02", "@Entity", "@Transactional"):
        assert token in arch_text


def test_semgrep_pack_and_gitleaks_config_map_to_rules_index_and_emit_normalized_findings(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, golden_principles_ci_pack as gpci

    policy = gpci.GoldenPrinciplesCiPackPolicy.from_env(config.golden_principles_ci_pack_env({}))

    # Validate canonical Semgrep YAML pack and gitleaks TOML against rules-index.yaml
    pack_errors = gpci.validate_ci_pack_artifacts(POLICY_DIR)
    assert pack_errors == [], f"unexpected CI pack errors: {pack_errors}"

    # Verify rules-index.yaml & traceability.csv link back CI rules and traceability stays green
    from orchestrator import golden_principles as gp
    import yaml

    assert gp.validate_traceability(POLICY_DIR) == []
    idx_rules = {
        r["id"]: " ".join(str(t) for t in (r.get("targets") or []))
        for r in yaml.safe_load((POLICY_DIR / "rules-index.yaml").read_text(encoding="utf-8"))["rules"]
    }
    for enforced_id in (
        "RULE-DB-01",
        "RULE-DB-02",
        "RULE-DB-03",
        "RULE-DB-05",
        "RULE-DB-07",
        "RULE-DB-14",
        "RULE-AUTH-01",
        "RULE-SEC-01",
    ):
        assert "CI rule" in idx_rules[enforced_id], f"{enforced_id} missing CI rule target in rules-index.yaml"

    # Evaluate synthetic fixture with RULE-DB-03, RULE-AUTH-01, and RULE-SEC-01 (synthetic non-real values)
    repo = tmp_path / "mixed-repo"
    repo.mkdir()
    (repo / "PaymentService.java").write_text(
        "public class PaymentService {\n"
        "    @Transactional\n"
        "    public void settle() {\n"
        "        bankClient.capture(\"tx-1\");\n"
        "        log.info(\"Authorization: Bearer synthetic_demo_token_placeholder\");\n"
        "        log.info(\"resetUrl=https://example.test/reset?token=synthetic_reset_abc123456\");\n"
        "    }\n"
        "    public void parse(String jwt) {\n"
        "        Jwts.parser().parseClaimsJwt(jwt);\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    semgrep_res = gpci.evaluate_semgrep_pack(repo, policy=policy)
    assert semgrep_res.passed is False
    sg_joined = "\n".join(semgrep_res.findings)
    assert "[BLOCKER][RULE-DB-03]" in sg_joined
    assert "[BLOCKER][RULE-AUTH-01]" in sg_joined
    assert "[BLOCKER][RULE-SEC-01]" in sg_joined

    gitleaks_res = gpci.evaluate_gitleaks_rules(repo, policy=policy)
    assert gitleaks_res.passed is False
    gl_joined = "\n".join(gitleaks_res.findings)
    assert "[BLOCKER][RULE-SEC-01]" in gl_joined


def test_golangci_lint_emitted_only_for_go_repos_and_ci_pack_emitter_is_deterministic_with_drift_check(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, golden_principles_ci_pack as gpci

    policy = gpci.GoldenPrinciplesCiPackPolicy.from_env(config.golden_principles_ci_pack_env({}))

    # Go repository -> emits .golangci.yml with sqlclosecheck and rowserrcheck (RULE-DB-07)
    go_repo = tmp_path / "go-repo"
    go_repo.mkdir()
    (go_repo / "go.mod").write_text("module example.com/demo\n\ngo 1.24\n", encoding="utf-8")
    (go_repo / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")

    go_out = tmp_path / "go-out"
    emitted1 = gpci.emit_ci_pack(go_repo, go_out, policy=policy)
    emitted2 = gpci.emit_ci_pack(go_repo, go_out, policy=policy)
    assert emitted1 == emitted2  # byte-deterministic
    assert ".golangci.yml" in emitted1
    assert "sqlclosecheck" in emitted1[".golangci.yml"]
    assert "rowserrcheck" in emitted1[".golangci.yml"]
    assert "semgrep/golden-principles.yaml" in emitted1
    assert ".gitleaks.toml" in emitted1
    assert gpci.check_ci_pack_drift(go_repo, go_out, policy=policy) == []

    # Manual drift is caught fail-closed
    (go_out / ".golangci.yml").write_text("# drifted\n", encoding="utf-8")
    drift = gpci.check_ci_pack_drift(go_repo, go_out, policy=policy)
    assert any(".golangci.yml" in d for d in drift)

    # Non-Go repository (Java/Python only) -> MUST NOT emit .golangci.yml
    py_repo = tmp_path / "py-repo"
    py_repo.mkdir()
    (py_repo / "app.py").write_text("print('ok')\n", encoding="utf-8")

    py_out = tmp_path / "py-out"
    py_emitted = gpci.emit_ci_pack(py_repo, py_out, policy=policy)
    assert ".golangci.yml" not in py_emitted
    assert not (py_out / ".golangci.yml").exists()
    assert ".gitleaks.toml" in py_emitted
    assert gpci.check_ci_pack_drift(py_repo, py_out, policy=policy) == []


def test_negative_fail_closed_on_unknown_rule_id_disabled_policy_missing_pack_files_and_markdown_anonymity(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, golden_principles_ci_pack as gpci

    disabled_policy = gpci.GoldenPrinciplesCiPackPolicy.from_env(
        config.golden_principles_ci_pack_env({"CHIEF_GP_CI_PACK_ENABLED": "false"})
    )
    empty_repo = tmp_path / "empty"
    empty_repo.mkdir()
    assert gpci.evaluate_archunit_java_rules(empty_repo, policy=disabled_policy).passed is False
    assert gpci.evaluate_semgrep_pack(empty_repo, policy=disabled_policy).passed is False
    assert gpci.evaluate_gitleaks_rules(empty_repo, policy=disabled_policy).passed is False

    # Missing pack directory fails closed
    assert gpci.validate_ci_pack_artifacts(tmp_path / "missing-policy") != []

    # Unknown Semgrep RULE-ID not present in rules-index.yaml fails closed
    fake_policy = tmp_path / "fake-policy"
    (fake_policy / "ci-pack" / "semgrep").mkdir(parents=True)
    (fake_policy / "ci-pack" / "archunit").mkdir(parents=True)
    (fake_policy / "ci-pack" / "gitleaks").mkdir(parents=True)
    (fake_policy / "ci-pack" / "golangci").mkdir(parents=True)
    (fake_policy / "rules-index.yaml").write_text("rules:\n- id: RULE-SEC-01\n  severity: BLOCKER\n", encoding="utf-8")
    (fake_policy / "ci-pack" / "semgrep" / "golden-principles.yaml").write_text(
        "rules:\n- id: unknown-rule\n  severity: ERROR\n  message: bad\n  metadata:\n    rule_id: RULE-NONEXISTENT-99\n    gp_severity: BLOCKER\n",
        encoding="utf-8",
    )
    (fake_policy / "ci-pack" / "archunit" / "GoldenPrinciplesArchTest.java").write_text("class T {}\n", encoding="utf-8")
    (fake_policy / "ci-pack" / "gitleaks" / "gitleaks-golden-principles.toml").write_text(
        "[extend]\nuseDefault = true\n", encoding="utf-8"
    )
    (fake_policy / "ci-pack" / "golangci" / "golangci-golden-principles.yml").write_text(
        "linters:\n  enable:\n    - sqlclosecheck\n    - rowserrcheck\n", encoding="utf-8"
    )
    errs = gpci.validate_ci_pack_artifacts(fake_policy)
    assert any("RULE-NONEXISTENT-99" in e for e in errs)

    # Canonical PLT-172 dossier completeness and strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-172 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert gpci.validate_ci_pack_markdown(doc_text) == []
    assert gpci.validate_ci_pack_markdown("# Incomplete\n") != []
    assert any("anonymity" in e for e in gpci.validate_ci_pack_markdown(doc_text + "\nleak@gmail.com\n"))
