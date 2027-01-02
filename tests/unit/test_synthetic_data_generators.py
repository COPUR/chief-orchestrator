"""RED-first unit and contract tests for ORCH-13 (UC-ORCH-BACKLOG / ORCH-F-13): Seeded production-scale synthetic data generators per product family."""
from __future__ import annotations

import pathlib
import re

from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "features" / "backlog" / "orch_13.feature"
FAMILIES = ("DEN", "CON", "MSF", "OPF", "CBDC", "LEND")


def test_orch_13_feature_file_parses_with_traceability():
    assert FEATURE.is_file(), f"missing Gherkin spec: {FEATURE}"
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    feat = doc["feature"]
    tags = {t["name"] for t in feat.get("tags") or []}
    for tag in ("@ORCH-13", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-13"):
        assert tag in tags
    scenarios = [ch["scenario"]["name"] for ch in feat["children"] if ch.get("scenario")]
    assert "ORCH-13 is implemented as described" in scenarios
    assert "Same family and seed produce identical production-scale datasets" in scenarios
    assert "Generated dataset exhibits realistic cardinality, child fan-out, skewed hot keys, and zero PII" in scenarios
    assert "Lifecycle events delete generated datasets from disk in bounded containers" in scenarios


def test_orch_13_single_loader_config_defaults_and_fail_closed_validation():
    from orchestrator import config as C

    assert hasattr(C, "synthetic_data_gen_env")
    cfg = C.synthetic_data_gen_env(env={})
    assert cfg["enabled"] is True
    assert cfg["default_total_records"] >= 2_000_000  # millions of records default
    assert 0.30 <= cfg["hot_key_share"] <= 0.80
    assert cfg["max_child_fanout"] >= 4
    assert cfg["min_free_disk_gb"] >= 5.0
    assert cfg["require_bounded_container"] is True
    assert cfg["container_cpu_limit"] <= 4.0
    assert cfg["container_mem_limit_mb"] <= 4096

    for bad_env in (
        {"SYNTH_GEN_ENABLED": "maybe"},
        {"SYNTH_GEN_TOTAL_RECORDS": "50"},
        {"SYNTH_GEN_TOTAL_RECORDS": "bad"},
        {"SYNTH_GEN_HOT_KEY_SHARE": "0.01"},
        {"SYNTH_GEN_HOT_KEY_SHARE": "1.5"},
        {"SYNTH_GEN_MAX_CHILD_FANOUT": "1"},
        {"SYNTH_GEN_MIN_FREE_DISK_GB": "0.1"},
        {"SYNTH_GEN_REQUIRE_BOUNDED_CONTAINER": "idk"},
        {"SYNTH_GEN_CONTAINER_CPUS": "16.0"},
        {"SYNTH_GEN_CONTAINER_MEM_MB": "65536"},
        {"SYNTH_GEN_CONTAINER_DISK_MB": "32"},
        {"SYNTH_GEN_WORKSPACE_DIR": "bad\x00dir"},
    ):
        with pytest.raises(C.ConfigError):
            C.synthetic_data_gen_env(env=bad_env)


def test_orch_13_deterministic_production_scale_millions_of_records_and_all_families(tmp_path):
    from orchestrator import synthetic_data_gen as SDG

    bounded_ctx = SDG.BoundedContainerContext(
        in_container=True,
        cpu_limit=1.0,
        mem_limit_mb=1024,
        disk_limit_mb=2048,
    )

    # 1. Production-scale (2,000,000 records = millions of records) streaming verification ran twice with same seed
    plan_run_1 = SDG.verify_production_scale_determinism(
        "CON",
        seed=20261231,
        total_records=2_000_000,
        sample_partitions=8,
        container_ctx=bounded_ctx,
    )
    plan_run_2 = SDG.verify_production_scale_determinism(
        "CON",
        seed=20261231,
        total_records=2_000_000,
        sample_partitions=8,
        container_ctx=bounded_ctx,
    )
    plan_diff_seed = SDG.verify_production_scale_determinism(
        "CON",
        seed=99999999,
        total_records=2_000_000,
        sample_partitions=8,
        container_ctx=bounded_ctx,
    )
    assert plan_run_1["total_records"] == 2_000_000
    assert plan_run_1["digest_sha256"] == plan_run_2["digest_sha256"]
    assert plan_run_1["partition_digests"] == plan_run_2["partition_digests"]
    assert plan_run_1["digest_sha256"] != plan_diff_seed["digest_sha256"]

    # 2. Every owner product family (DEN, CON, MSF, OPF, CBDC, LEND) materializes identical files for same seed
    for idx, fam in enumerate(FAMILIES):
        out_a = SDG.generate_family_dataset(
            fam,
            seed=4242,
            total_records=1500,
            run_id=f"run-a-{idx}",
            pr_number=100 + idx,
            workspace_dir=tmp_path / "ws_a",
            container_ctx=bounded_ctx,
        )
        out_b = SDG.generate_family_dataset(
            fam,
            seed=4242,
            total_records=1500,
            run_id=f"run-b-{idx}",
            pr_number=100 + idx,
            workspace_dir=tmp_path / "ws_b",
            container_ctx=bounded_ctx,
        )
        assert out_a.sha256 == out_b.sha256
        assert out_a.parent_count + out_a.child_count == 1500
        assert out_a.parent_file.read_bytes() == out_b.parent_file.read_bytes()
        assert out_a.child_file.read_bytes() == out_b.child_file.read_bytes()


def test_orch_13_realistic_cardinality_fanout_skewed_hot_keys_and_zero_pii(tmp_path):
    from orchestrator import synthetic_data_gen as SDG

    bounded_ctx = SDG.BoundedContainerContext(
        in_container=True,
        cpu_limit=1.0,
        mem_limit_mb=1024,
        disk_limit_mb=2048,
    )
    ds = SDG.generate_family_dataset(
        "OPF",
        seed=77,
        total_records=4000,
        run_id="inspect-opf",
        pr_number=245,
        workspace_dir=tmp_path,
        container_ctx=bounded_ctx,
    )
    report = SDG.inspect_generated_dataset(ds)
    assert report["total_records"] == 4000
    assert report["distinct_parents"] >= 600
    assert report["distinct_partition_keys"] >= 50
    assert report["max_child_fanout_observed"] >= 4
    assert report["mean_child_fanout"] >= 1.8
    # Skewed hot keys: top 5 keys carry >= 35% of all records
    assert report["top5_hot_key_share"] >= 0.35
    assert report["contains_real_customer_data"] is False
    assert report["pii_violations"] == []

    # Fail-closed PII guard catches injected email, TCKN/SSN-like digits, or real card PAN
    with pytest.raises(SDG.SyntheticDataSafetyError):
        SDG.assert_no_real_customer_data('{"customer_email": "real.customer@yahoo.com"}')
    with pytest.raises(SDG.SyntheticDataSafetyError):
        SDG.assert_no_real_customer_data('{"iban": "TR330006100519786457841326"}')


def test_orch_13_bounded_container_guard_free_disk_preflight_and_lifecycle_cleanup(tmp_path):
    from orchestrator import synthetic_data_gen as SDG

    # 1. Fails closed on unbounded host execution with zero partial state written
    empty_ws = tmp_path / "unbounded_ws"
    with pytest.raises(SDG.SyntheticDataContainerError):
        SDG.generate_family_dataset(
            "DEN",
            seed=1,
            total_records=500,
            run_id="unbounded",
            workspace_dir=empty_ws,
            container_ctx=SDG.BoundedContainerContext(in_container=False, cpu_limit=0.0, mem_limit_mb=0, disk_limit_mb=0),
        )
    assert not empty_ws.exists()

    # 2. Fails closed when container memory/CPU exceeds configured cap or disk space is below threshold
    bounded_ctx = SDG.BoundedContainerContext(
        in_container=True,
        cpu_limit=1.0,
        mem_limit_mb=1024,
        disk_limit_mb=2048,
    )
    over_mem_ctx = SDG.BoundedContainerContext(
        in_container=True,
        cpu_limit=1.0,
        mem_limit_mb=16384,
        disk_limit_mb=2048,
    )
    with pytest.raises(SDG.SyntheticDataContainerError):
        SDG.generate_family_dataset("MSF", seed=1, total_records=500, run_id="over-mem", workspace_dir=empty_ws, container_ctx=over_mem_ctx)

    with pytest.raises(SDG.SyntheticDataDiskError):
        SDG.generate_family_dataset(
            "LEND",
            seed=1,
            total_records=500,
            run_id="low-disk",
            workspace_dir=empty_ws,
            container_ctx=bounded_ctx,
            free_disk_bytes_fn=lambda _p: 100 * 1024 * 1024,  # 100 MiB < 5 GiB floor
        )
    assert not empty_ws.exists()

    # Unknown family or invalid total_records fails closed
    with pytest.raises(SDG.SyntheticDataConfigError):
        SDG.generate_family_dataset("UNKNOWN_FAM", seed=1, total_records=500, run_id="bad-fam", workspace_dir=empty_ws, container_ctx=bounded_ctx)
    with pytest.raises(SDG.SyntheticDataConfigError):
        SDG.generate_family_dataset("CBDC", seed=1, total_records=0, run_id="bad-cnt", workspace_dir=empty_ws, container_ctx=bounded_ctx)

    # Bounded Docker command helper enforces --network=none, --cpus, --memory, --read-only
    cmd = SDG.build_bounded_container_command("CBDC", seed=99, total_records=2_000_000)
    cmd_joined = " ".join(cmd)
    assert "--network=none" in cmd_joined
    assert "--cpus=" in cmd_joined
    assert "--memory=" in cmd_joined
    assert "--read-only" in cmd_joined

    # 3. Lifecycle cleanup deletes datasets on `suite_finished` and `pr_closed` and is idempotent
    live_ws = tmp_path / "lifecycle_ws"
    ds_suite = SDG.generate_family_dataset(
        "CBDC",
        seed=11,
        total_records=600,
        run_id="suite-77",
        pr_number=301,
        workspace_dir=live_ws,
        container_ctx=bounded_ctx,
    )
    ds_pr = SDG.generate_family_dataset(
        "LEND",
        seed=22,
        total_records=600,
        run_id="suite-88",
        pr_number=302,
        workspace_dir=live_ws,
        container_ctx=bounded_ctx,
    )
    assert ds_suite.dataset_dir.is_dir()
    assert ds_pr.dataset_dir.is_dir()

    c1 = SDG.handle_lifecycle_event("suite_finished", run_id="suite-77", workspace_dir=live_ws)
    assert c1["deleted_count"] == 1
    assert not ds_suite.dataset_dir.exists()
    assert ds_pr.dataset_dir.is_dir()

    # Re-firing suite_finished is idempotent
    c1_repeat = SDG.handle_lifecycle_event("suite_finished", run_id="suite-77", workspace_dir=live_ws)
    assert c1_repeat["deleted_count"] == 0
    assert c1_repeat["idempotent"] is True

    # pr_closed cleans up PR-scoped datasets
    c2 = SDG.handle_lifecycle_event("pr_closed", pr_number=302, workspace_dir=live_ws)
    assert c2["deleted_count"] == 1
    assert not ds_pr.dataset_dir.exists()

    # Unsupported lifecycle event fails closed
    with pytest.raises(SDG.SyntheticDataConfigError):
        SDG.handle_lifecycle_event("unknown_event", workspace_dir=live_ws)


def test_orch_13_zero_redis_and_single_loader_hygiene():
    gen_src = (ROOT / "src" / "orchestrator" / "synthetic_data_gen.py").read_text(encoding="utf-8")
    assert "import redis" not in gen_src.lower()
    env_pat = re.compile(r"os\.environ\.get\(\s*[\"']|os\.environ\[\s*[\"']|os\.getenv\(\s*[\"']")
    assert not env_pat.search(gen_src), "synthetic_data_gen.py must read env only through config.py"
