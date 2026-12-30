from __future__ import annotations

import pathlib
import subprocess

import pytest
import yaml

from orchestrator import chief_feed as CF

ROOT = pathlib.Path(__file__).resolve().parents[2]
REFS = ROOT / "config" / "ba-choreography-refs.yaml"


def cbdc_checkout(tmp_path):
    repo = tmp_path / "cbdc"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "master"], check=True)
    (repo / "use-case.feature").write_text("@UC-CB-03\nFeature: CBDC sweep\n")
    build = repo / "module" / "build"
    build.mkdir(parents=True)
    (build / "old.feature").write_text("@UC-ELMS-23 @ELMS-FS-23 @ELMS-F23\nFeature: Other\n")
    return repo


def test_cbdc_does_not_reuse_another_use_cases_feature_ids():
    inc = yaml.safe_load(REFS.read_text())["families"]["CBDC"]["increments"][0]
    assert inc["use_case_id"] == "UC-CB-03"
    assert inc["spec_status"] == "spec_missing"
    assert inc["feature_set_id"] is None
    assert inc["feature_id"] is None


@pytest.mark.parametrize("with_checkout", [True, False])
def test_cbdc_reports_spec_missing_and_creates_no_work(tmp_path, with_checkout):
    repo = cbdc_checkout(tmp_path)
    # Even a matching-looking source file cannot override the explicit missing state.
    (repo / "claimed.feature").write_text("@UC-CB-03 @CBDC-FS-03 @CBDC-F03\n")
    roots = {"CBDC": repo} if with_checkout else None
    check = CF.verify_ba_refs_ids(REFS, family_repo_roots=roots, family="CBDC")
    assert not check["ok"]
    assert "spec missing" in " ".join(check["errors"])

    calls = []
    orders = tmp_path / "orders"
    res = CF.generate_ba_mvp_iteration(
        family="CBDC",
        ba_refs_path=REFS,
        intake_dir=orders,
        family_repo_root=repo if with_checkout else None,
        kaneo_creator=lambda **kw: calls.append(kw) or {"card_key": "ELMS-999", "task_id": "x"},
    )
    assert res["status"] == "spec_missing", res
    assert res["route_via_gate_a"] is False
    assert calls == []
    assert list(orders.iterdir()) == []


@pytest.mark.parametrize("generated", ["build", "target", "dist", "out", "coverage", "node_modules", ".gradle"])
def test_generated_output_cannot_satisfy_spec_verification(tmp_path, generated):
    repo = tmp_path / "repo"
    folder = repo / "module" / generated / "resources"
    folder.mkdir(parents=True)
    content = "@UC-OPF-03 @OPF-FS-03 @OPF-F11\nFeature: Generated\n"
    (folder / "generated.feature").write_text(content)
    (folder / "generated.md").write_text(content)
    refs = tmp_path / "refs.yaml"
    refs.write_text(yaml.safe_dump({"families": {"OPF": {
        "repo": "COPUR/example",
        "increments": [{"slug": "x", "use_case_id": "UC-OPF-03", "feature_set_id": "OPF-FS-03", "feature_id": "OPF-F11"}],
    }}}))
    assert CF._scan_repo_spec_ids(repo) == {"uc": set(), "fs": set(), "f": set()}
    assert not CF.verify_ba_refs_ids(refs, family_repo_roots={"OPF": repo}, family="OPF")["ok"]

    (repo / "source.feature").write_text(content)
    assert CF.verify_ba_refs_ids(refs, family_repo_roots={"OPF": repo}, family="OPF")["ok"]


def test_scan_does_not_exclude_sources_because_parent_directory_is_named_build(tmp_path):
    repo = tmp_path / "build" / "repo"
    repo.mkdir(parents=True)
    (repo / "source.feature").write_text("@UC-OPF-03 @OPF-FS-03 @OPF-F11\n")
    assert CF._scan_repo_spec_ids(repo)["uc"] == {"UC-OPF-03"}
