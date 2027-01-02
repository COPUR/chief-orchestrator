"""Red-first TDD unit & acceptance tests for PLT-132:
[FS-ISAC #6] End-of-life: EOL tracking of runtimes, frameworks and components.

Trace: PLT-132 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-132 / UC-PLT-08 / PLT-FS-05 / PLT-F10
Gherkin: features/backlog/plt_132.feature
"""

from __future__ import annotations

import copy
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_132.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-132-fs-isac-6-eol-tracking.md"


def _make_fake_kaneo_client(tmp_path: pathlib.Path, *, writes_enabled: bool = True):
    from orchestrator import config, kaneo_assign

    cfg = copy.deepcopy(config.DEFAULTS)
    cfg["kaneo"]["writes_enabled"] = writes_enabled
    cfg["kaneo"]["audit_file"] = str(tmp_path / "kaneo-audit.jsonl")

    created_calls: list[dict] = []
    seq = {"n": 400}

    def fake_transport(method: str, path: str, body=None):
        if method == "POST" and path.startswith("/api/task/"):
            seq["n"] += 1
            num = seq["n"]
            created_calls.append({"method": method, "path": path, "body": dict(body or {})})
            return 201, {"id": f"task_{num}", "number": num}
        return 404, {"message": "not found"}

    return kaneo_assign.KaneoClient(cfg, transport=fake_transport), created_calls


def test_plt_132_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_132.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-132",
        "@FS-ISAC-6",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-132",
        "@UC-PLT-08",
        "@PLT-FS-05",
        "@PLT-F10",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_eol_tracking_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.eol_tracking_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-132"
    assert defaults["warning_window_days"] == 90
    assert defaults["kpi_min_known_eol_pct"] == 100.0
    assert defaults["default_kaneo_project"] == "PLT"
    assert defaults["dry_run"] is False
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/eol-tracking/platform-security-resilience/mvp-1/eol-tracker/v01/evaluate-component-eol"
    )

    over = config.eol_tracking_env(
        {
            "CHIEF_EOL_TRACKING_ENABLED": "false",
            "CHIEF_EOL_WARNING_WINDOW_DAYS": "120",
            "CHIEF_EOL_DEFAULT_KANEO_PROJECT": "ORCH",
            "CHIEF_EOL_DRY_RUN": "true",
        }
    )
    assert over["enabled"] is False
    assert over["warning_window_days"] == 120
    assert over["default_kaneo_project"] == "ORCH"
    assert over["dry_run"] is True

    for bad_env in (
        {"CHIEF_EOL_TRACKING_ENABLED": "maybe"},
        {"CHIEF_EOL_DRY_RUN": "not-bool"},
        {"CHIEF_EOL_WARNING_WINDOW_DAYS": "0"},
        {"CHIEF_EOL_WARNING_WINDOW_DAYS": "800"},
        {"CHIEF_EOL_WARNING_WINDOW_DAYS": "abc"},
        {"CHIEF_EOL_KPI_MIN_KNOWN_PCT": "99.9"},
        {"CHIEF_EOL_KPI_MIN_KNOWN_PCT": "nan-val"},
        {"CHIEF_EOL_DEFAULT_KANEO_PROJECT": "UNKNOWN_BOARD"},
        {"CHIEF_EOL_WORKFLOW_ID": "/invalid/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.eol_tracking_env(bad_env)


def test_past_eol_and_warning_window_components_are_flagged_open_kaneo_cards_and_meet_kpi_100(tmp_path):
    from orchestrator import config, eol_tracker as et

    policy = et.EolTrackingPolicy.from_env(config.eol_tracking_env({}))
    kaneo_client, created_calls = _make_fake_kaneo_client(tmp_path)

    published_catalog = et.parse_eol_catalog_json(
        json.dumps(
            {
                "source": "endoflife.date-snapshot",
                "published_at": "2026-12-15",
                "products": {
                    "python": [
                        {"cycle": "3.8", "eol": "2024-10-07", "lts": False, "latest": "3.8.20"},
                        {"cycle": "3.12", "eol": "2028-10-31", "lts": False, "latest": "3.12.8"},
                    ],
                    "java": [
                        {"cycle": "17", "eol": "2027-02-15", "lts": True, "latest": "17.0.14"},
                        {"cycle": "21", "eol": "2029-09-30", "lts": True, "latest": "21.0.6"},
                        {"cycle": "25", "eol": "2033-09-30", "lts": True, "latest": "25.0.1"},
                    ],
                    "spring-boot": [
                        {"cycle": "3.2", "eol": "2025-06-30", "lts": False, "latest": "3.2.12"},
                        {"cycle": "3.5", "eol": "2027-06-30", "lts": False, "latest": "3.5.1"},
                    ],
                    "postgresql": [
                        {"cycle": "16", "eol": "2028-11-09", "lts": False, "latest": "16.6"},
                        {"cycle": "18", "eol": "2030-11-14", "lts": False, "latest": "18.1"},
                    ],
                },
            }
        )
    )

    tracker = et.EolTracker(
        policy=policy,
        catalog=published_catalog,
        ledger_path=tmp_path / "eol-card-ledger.json",
        audit_log_path=tmp_path / "eol-audit.jsonl",
    )

    # Evaluation date: 2026-12-15 (90-day warning window covers up to 2027-03-15):
    # 1. python 3.8.18 (runtime) -> EOL 2024-10-07 -> PAST_EOL (flagged=True, card opened in ORCH)
    # 2. spring-boot 3.2.9 (framework) -> EOL 2025-06-30 -> PAST_EOL (flagged=True, card opened in MSF)
    # 3. java 17.0.13 (runtime) -> EOL 2027-02-15 (62 days remaining <= 90d) -> WARNING_WINDOW (flagged=True, card opened in PLT)
    # 4. python 3.12.7 (runtime) -> EOL 2028-10-31 (686 days remaining) -> ACTIVE (flagged=False, no card)
    # 5. postgresql 18.1 (component) -> EOL 2030-11-14 (1430 days remaining) -> ACTIVE (flagged=False, no card)
    report = tracker.evaluate_and_open_cards(
        inventory=[
            {
                "repo": "COPUR/chief-orchestrator",
                "family": "ORCH",
                "category": "runtime",
                "product": "python",
                "version": "3.8.18",
            },
            {
                "repo": "COPUR/MasruFi_Framework",
                "family": "MSF",
                "category": "framework",
                "product": "spring-boot",
                "version": "3.2.9",
            },
            {
                "repo": "COPUR/SmartDock",
                "family": "PLT",
                "category": "runtime",
                "product": "java",
                "version": "17.0.13",
            },
            {
                "repo": "COPUR/chief-orchestrator",
                "family": "ORCH",
                "category": "runtime",
                "product": "python",
                "version": "3.12.7",
            },
            {
                "repo": "COPUR/SmartDock",
                "family": "PLT",
                "category": "component",
                "product": "postgresql",
                "version": "18.1",
            },
        ],
        as_of_date="2026-12-15",
        kaneo_client=kaneo_client,
    )

    assert report.accepted is True
    assert report.violations == ()
    assert report.kpi.kpi_met is True
    assert report.kpi.total_components == 5
    assert report.kpi.known_eol_components == 5
    assert report.kpi.components_with_known_eol_date_pct == 100.0
    assert report.kpi.past_eol_count == 2
    assert report.kpi.warning_window_count == 1
    assert report.kpi.flagged_count == 3

    by_key = {(item.product, item.matched_cycle): item for item in report.evaluations}
    assert by_key[("python", "3.8")].status == "PAST_EOL"
    assert by_key[("python", "3.8")].flagged is True
    assert by_key[("python", "3.8")].eol_date == "2024-10-07"

    assert by_key[("spring-boot", "3.2")].status == "PAST_EOL"
    assert by_key[("spring-boot", "3.2")].flagged is True
    assert by_key[("spring-boot", "3.2")].eol_date == "2025-06-30"

    assert by_key[("java", "17")].status == "WARNING_WINDOW"
    assert by_key[("java", "17")].flagged is True
    assert by_key[("java", "17")].eol_date == "2027-02-15"
    assert by_key[("java", "17")].days_until_eol == 62

    assert by_key[("python", "3.12")].status == "ACTIVE"
    assert by_key[("python", "3.12")].flagged is False
    assert by_key[("postgresql", "18")].status == "ACTIVE"
    assert by_key[("postgresql", "18")].flagged is False

    # Exactly 3 Kaneo cards opened — one for each flagged component, carrying EOL date & FS-ISAC #6 metadata.
    assert len(report.opened_cards) == 3
    assert len(created_calls) == 3
    assert {c.card_key.split("-")[0] for c in report.opened_cards} == {"ORCH", "MSF", "PLT"}
    assert all(c.created is True and c.duplicate is False for c in report.opened_cards)
    for call in created_calls:
        assert "[FS-ISAC #6][EOL]" in call["body"]["title"]
        assert "EOL Date:" in call["body"]["description"]

    assert tracker.verify_audit_chain() == []


def test_negative_fail_closed_on_unknown_eol_malformed_inputs_disabled_policy_kaneo_refusal_and_tampered_audit(
    tmp_path,
):
    from orchestrator import config, eol_tracker as et

    policy = et.EolTrackingPolicy.from_env(config.eol_tracking_env({}))
    disabled_policy = et.EolTrackingPolicy.from_env(
        config.eol_tracking_env({"CHIEF_EOL_TRACKING_ENABLED": "false"})
    )
    kaneo_client, created_calls = _make_fake_kaneo_client(tmp_path)

    catalog = et.parse_eol_catalog_json(
        json.dumps(
            {
                "products": {
                    "python": [{"cycle": "3.12", "eol": "2028-10-31", "lts": False}],
                }
            }
        )
    )

    # 1. Disabled policy fails closed with zero Kaneo cards.
    dis_tracker = et.EolTracker(
        policy=disabled_policy,
        catalog=catalog,
        ledger_path=tmp_path / "dis-ledger.json",
        audit_log_path=tmp_path / "dis-audit.jsonl",
    )
    dis_rep = dis_tracker.evaluate_and_open_cards(
        inventory=[
            {
                "repo": "COPUR/chief-orchestrator",
                "family": "PLT",
                "category": "runtime",
                "product": "python",
                "version": "3.12.7",
            }
        ],
        as_of_date="2026-12-15",
        kaneo_client=kaneo_client,
    )
    assert dis_rep.accepted is False
    assert dis_rep.violations == ("EOL_TRACKING_DISABLED_FAIL_CLOSED",)
    assert created_calls == []

    # 2. Malformed EOL catalog JSON payloads fail closed.
    for bad_catalog in (
        '{"not_products": {}}',
        json.dumps({"products": {"python": "not-a-list"}}),
        json.dumps({"products": {"python": [{"cycle": "", "eol": "2028-10-31"}]}}),
        json.dumps({"products": {"python": [{"cycle": "3.12", "eol": "not-a-date"}]}}),
        json.dumps({"products": {"python": [{"cycle": "3.12", "eol": True}]}}),
    ):
        with pytest.raises(ValueError):
            et.parse_eol_catalog_json(bad_catalog)

    # 3. Malformed inventory items fail closed atomically without opening partial cards.
    tracker = et.EolTracker(
        policy=policy,
        catalog=catalog,
        ledger_path=tmp_path / "neg-ledger.json",
        audit_log_path=tmp_path / "neg-audit.jsonl",
    )
    for bad_inv, expected_code in (
        ([], "EOL_EMPTY_INVENTORY"),
        (
            [
                {
                    "repo": "",
                    "family": "PLT",
                    "category": "runtime",
                    "product": "python",
                    "version": "3.12.7",
                }
            ],
            "EOL_INVALID_COMPONENT",
        ),
        (
            [
                {
                    "repo": "COPUR/chief-orchestrator",
                    "family": "PLT",
                    "category": "invalid-kind",
                    "product": "python",
                    "version": "3.12.7",
                }
            ],
            "EOL_INVALID_CATEGORY",
        ),
        (
            [
                {
                    "repo": "COPUR/chief-orchestrator",
                    "family": "PLT",
                    "category": "runtime",
                    "product": "python",
                    "version": "!!!",
                }
            ],
            "EOL_INVALID_VERSION",
        ),
        (
            [
                {
                    "repo": "COPUR/chief-orchestrator",
                    "family": "UNCONFIGURED_PROJECT",
                    "category": "runtime",
                    "product": "python",
                    "version": "3.12.7",
                }
            ],
            "EOL_UNCONFIGURED_KANEO_PROJECT",
        ),
    ):
        res = tracker.evaluate_and_open_cards(
            inventory=bad_inv,
            as_of_date="2026-12-15",
            kaneo_client=kaneo_client,
        )
        assert res.accepted is False
        assert any(expected_code in v for v in res.violations)
        assert created_calls == []

    # Invalid evaluation date fails closed.
    bad_date_res = tracker.evaluate_and_open_cards(
        inventory=[
            {
                "repo": "COPUR/chief-orchestrator",
                "family": "PLT",
                "category": "runtime",
                "product": "python",
                "version": "3.12.7",
            }
        ],
        as_of_date="not-an-iso-date",
        kaneo_client=kaneo_client,
    )
    assert bad_date_res.accepted is False
    assert "EOL_INVALID_EVALUATION_DATE" in bad_date_res.violations

    # 4. Unknown product or unknown release cycle violates KPI components_with_known_eol_date_pct >= 100
    #    and fails closed with zero partial Kaneo cards opened!
    unk_res = tracker.evaluate_and_open_cards(
        inventory=[
            {
                "repo": "COPUR/chief-orchestrator",
                "family": "PLT",
                "category": "runtime",
                "product": "python",
                "version": "3.12.7",
            },
            {
                "repo": "COPUR/SmartDock",
                "family": "PLT",
                "category": "framework",
                "product": "mystery-framework",
                "version": "1.4.2",
            },
        ],
        as_of_date="2026-12-15",
        kaneo_client=kaneo_client,
    )
    assert unk_res.accepted is False
    assert unk_res.kpi.kpi_met is False
    assert unk_res.kpi.components_with_known_eol_date_pct == 50.0
    assert any("EOL_UNKNOWN_EOL_DATE" in v for v in unk_res.violations)
    assert created_calls == []

    # 5. Kaneo client with writes_enabled=False fails closed cleanly if a flagged component tries to open a card.
    ro_kaneo, _ = _make_fake_kaneo_client(tmp_path, writes_enabled=False)
    past_catalog = et.parse_eol_catalog_json(
        json.dumps({"products": {"python": [{"cycle": "3.8", "eol": "2024-10-07"}]}})
    )
    ro_tracker = et.EolTracker(
        policy=policy,
        catalog=past_catalog,
        ledger_path=tmp_path / "ro-ledger.json",
        audit_log_path=tmp_path / "ro-audit.jsonl",
    )
    ro_res = ro_tracker.evaluate_and_open_cards(
        inventory=[
            {
                "repo": "COPUR/chief-orchestrator",
                "family": "PLT",
                "category": "runtime",
                "product": "python",
                "version": "3.8.20",
            }
        ],
        as_of_date="2026-12-15",
        kaneo_client=ro_kaneo,
    )
    assert ro_res.accepted is False
    assert any("EOL_KANEO_CARD_CREATION_FAILED" in v for v in ro_res.violations)

    # 6. Audit chain tamper detection catches altered JSONL records.
    ok_audit = tmp_path / "tamper-audit.jsonl"
    ok_tracker = et.EolTracker(
        policy=policy,
        catalog=past_catalog,
        ledger_path=tmp_path / "tamper-ledger.json",
        audit_log_path=ok_audit,
    )
    ok_rep = ok_tracker.evaluate_and_open_cards(
        inventory=[
            {
                "repo": "COPUR/chief-orchestrator",
                "family": "PLT",
                "category": "runtime",
                "product": "python",
                "version": "3.8.20",
            }
        ],
        as_of_date="2026-12-15",
        kaneo_client=kaneo_client,
    )
    assert ok_rep.accepted is True
    lines = ok_audit.read_text(encoding="utf-8").splitlines()
    ok_audit.write_text(lines[0].replace("3.8.20", "3.9.99") + "\n", encoding="utf-8")
    assert any("HASH_MISMATCH" in err for err in ok_tracker.verify_audit_chain())


def test_idempotent_rerun_manifest_extractors_dry_run_and_markdown_anonymity(tmp_path):
    from orchestrator import config, eol_tracker as et

    policy = et.EolTrackingPolicy.from_env(config.eol_tracking_env({}))
    kaneo_client, created_calls = _make_fake_kaneo_client(tmp_path)

    catalog = et.parse_eol_catalog_json(
        json.dumps(
            {
                "products": {
                    "java": [
                        {"cycle": "21", "eol": "2029-09-30", "lts": True},
                    ],
                    "go": [
                        {"cycle": "1.22", "eol": "2025-02-11", "lts": False},
                    ],
                    "nodejs": [
                        {"cycle": "18", "eol": "2025-04-30", "lts": True},
                    ],
                    "spring-boot": [
                        {"cycle": "3.5", "eol": "2027-06-30", "lts": False},
                    ],
                    "vue": [
                        {"cycle": "3", "eol": "2029-12-31", "lts": False},
                    ],
                    "python": [
                        {"cycle": "3.12", "eol": "2028-10-31", "lts": False},
                    ],
                    "postgresql": [
                        {"cycle": "16", "eol": "2028-11-09", "lts": False},
                    ],
                }
            }
        )
    )

    extracted = et.extract_inventory_from_repo_manifests(
        repo="COPUR/SmartDock",
        family="PLT",
        dockerfile_text=(
            "FROM eclipse-temurin:21.0.5_11-jre@sha256:" + ("a" * 64) + "\n"
            "FROM postgres:16.6-alpine@sha256:" + ("b" * 64) + "\n"
        ),
        go_mod_text="module example.com/svc\n\ngo 1.22.5\n",
        gradle_text=(
            "java { toolchain { languageVersion = JavaLanguageVersion.of(21) } }\n"
            'plugins { id("org.springframework.boot") version "3.5.1" }\n'
        ),
        package_json_text=json.dumps(
            {
                "engines": {"node": "18.20.4"},
                "dependencies": {"vue": "^3.5.13"},
            }
        ),
        python_version_text="3.12.8\n",
    )
    products = {(row["product"], row["category"]) for row in extracted}
    assert ("java", "runtime") in products
    assert ("postgresql", "component") in products
    assert ("go", "runtime") in products
    assert ("spring-boot", "framework") in products
    assert ("nodejs", "runtime") in products
    assert ("vue", "framework") in products
    assert ("python", "runtime") in products

    ledger_path = tmp_path / "idemp-ledger.json"
    audit_path = tmp_path / "idemp-audit.jsonl"
    tracker = et.EolTracker(
        policy=policy,
        catalog=catalog,
        ledger_path=ledger_path,
        audit_log_path=audit_path,
    )

    # First run: go 1.22 and nodejs 18 are PAST_EOL on 2026-12-15 -> 2 Kaneo cards opened.
    first = tracker.evaluate_and_open_cards(
        inventory=extracted,
        as_of_date="2026-12-15",
        kaneo_client=kaneo_client,
    )
    assert first.accepted is True
    assert first.kpi.components_with_known_eol_date_pct == 100.0
    assert first.kpi.flagged_count == 2
    assert len(created_calls) == 2
    assert all(c.created is True and c.duplicate is False for c in first.opened_cards)

    # Second run (even on a newly instantiated EolTracker sharing the persistent ledger):
    # ZERO duplicate Kaneo cards opened!
    tracker_reloaded = et.EolTracker(
        policy=policy,
        catalog=catalog,
        ledger_path=ledger_path,
        audit_log_path=audit_path,
    )
    second = tracker_reloaded.evaluate_and_open_cards(
        inventory=extracted,
        as_of_date="2026-12-15",
        kaneo_client=kaneo_client,
    )
    assert second.accepted is True
    assert second.kpi == first.kpi
    assert len(created_calls) == 2
    assert len(second.opened_cards) == 2
    assert all(c.created is False and c.duplicate is True for c in second.opened_cards)

    # Dry-run mode plans card creation without persisting ledger writes or invoking live POST transport.
    dry_policy = et.EolTrackingPolicy.from_env(
        config.eol_tracking_env({"CHIEF_EOL_DRY_RUN": "true"})
    )
    dry_client, dry_calls = _make_fake_kaneo_client(tmp_path)
    dry_tracker = et.EolTracker(
        policy=dry_policy,
        catalog=catalog,
        ledger_path=tmp_path / "dry-ledger.json",
        audit_log_path=tmp_path / "dry-audit.jsonl",
    )
    dry_rep = dry_tracker.evaluate_and_open_cards(
        inventory=extracted,
        as_of_date="2026-12-15",
        kaneo_client=dry_client,
    )
    assert dry_rep.accepted is True
    assert dry_calls == []
    assert len(dry_rep.opened_cards) == 2

    # Canonical PLT-132 dossier completeness & strict anonymity.
    assert DOC_PATH.is_file(), f"missing canonical PLT-132 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert et.validate_eol_tracking_markdown(doc_text) == []
    assert et.validate_eol_tracking_markdown("# Incomplete doc\n") != []
    assert any(
        "anonymity" in err
        for err in et.validate_eol_tracking_markdown(doc_text + "\nAuthor: dev@gmail.com\n")
    )
