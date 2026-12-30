"""Family spec verification is independent of the branch checked out in a shared family repository."""
from __future__ import annotations

import pathlib
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
REFS = ROOT / "config" / "ba-choreography-refs.yaml"


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def family_repo(tmp_path):
    repo = tmp_path / "family"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "master")
    (repo / "opf").mkdir()
    (repo / "opf" / "other.feature").write_text("@UC-OPF-03 @OPF-FS-06 @OPF-F06\nFeature: Other\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    return repo


def refs(tmp_path, family="OPF", uc="UC-OPF-03", fs="OPF-FS-03", fi="OPF-F11", repo="COPUR/example"):
    p = tmp_path / "refs.yaml"
    p.write_text(yaml.safe_dump({"families": {family: {
        "repo": repo,
        "increments": [{"slug": "x", "use_case_id": uc, "feature_set_id": fs, "feature_id": fi}],
    }}}), encoding="utf-8")
    return p


def add_branch_spec(repo, text):
    git(repo, "checkout", "-qb", "feature")
    (repo / "opf" / "mapped.feature").write_text(text, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "mapped spec")
    commit = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "master")
    return commit


def test_committed_spec_on_another_branch_verifies_without_changing_checkout(tmp_path, family_repo):
    from orchestrator import chief_feed as CF

    add_branch_spec(family_repo, "@UC-OPF-03 @OPF-FS-03 @OPF-F11\nFeature: Mapped\n")
    (family_repo / "uncommitted.txt").write_text("keep", encoding="utf-8")
    before = git(family_repo, "status", "--porcelain")
    head = git(family_repo, "rev-parse", "HEAD")
    res = CF.verify_ba_refs_ids(refs(tmp_path), family_repo_roots={"OPF": family_repo}, family="OPF")
    assert res["ok"], res
    assert git(family_repo, "branch", "--show-current") == "master"
    assert git(family_repo, "rev-parse", "HEAD") == head
    assert git(family_repo, "status", "--porcelain") == before


def test_remote_tracking_branch_spec_verifies(tmp_path, family_repo):
    from orchestrator import chief_feed as CF

    commit = add_branch_spec(family_repo, "@UC-OPF-03 @OPF-FS-03 @OPF-F11\nFeature: Mapped\n")
    git(family_repo, "update-ref", "refs/remotes/origin/feature", commit)
    git(family_repo, "branch", "-D", "feature")
    res = CF.verify_ba_refs_ids(refs(tmp_path), family_repo_roots={"OPF": family_repo}, family="OPF")
    assert res["ok"], res


@pytest.mark.parametrize("content", [
    None,
    "@UC-OPF-03 @OPF-FS-03 @OPF-F110\nFeature: Different feature\n",
    "@UC-OPF-04 @OPF-FS-03 @OPF-F11\nFeature: Different use case\n",
])
def test_missing_or_mismatched_branch_spec_still_fails_closed(tmp_path, family_repo, content):
    from orchestrator import chief_feed as CF

    if content is not None:
        add_branch_spec(family_repo, content)
    res = CF.verify_ba_refs_ids(refs(tmp_path), family_repo_roots={"OPF": family_repo}, family="OPF")
    assert not res["ok"]
    assert any("not found in family specs" in e for e in res["errors"])


def test_deleted_branch_does_not_verify_without_catalog(tmp_path, family_repo):
    from orchestrator import chief_feed as CF

    add_branch_spec(family_repo, "@UC-OPF-03 @OPF-FS-03 @OPF-F11\nFeature: Mapped\n")
    git(family_repo, "branch", "-D", "feature")
    res = CF.verify_ba_refs_ids(refs(tmp_path), family_repo_roots={"OPF": family_repo}, family="OPF")
    assert not res["ok"]


def test_catalog_survives_branch_deletion_only_for_matching_repository(tmp_path, family_repo):
    from orchestrator import chief_feed as CF

    catalog = yaml.safe_load((ROOT / "config" / "ba-spec-catalog.yaml").read_text(encoding="utf-8"))
    item = next(x for x in catalog["specs"] if x["family"] == "OPF")
    p = refs(tmp_path, uc=item["use_case_id"], fs=item["feature_set_id"], fi=item["feature_id"], repo=item["repo"])
    git(family_repo, "remote", "add", "origin", "https://github.com/COPUR/another-repository.git")
    assert not CF.verify_ba_refs_ids(p, family_repo_roots={"OPF": family_repo}, family="OPF")["ok"]
    git(family_repo, "remote", "set-url", "origin", f"https://github.com/{item['repo']}.git")
    assert CF.verify_ba_refs_ids(p, family_repo_roots={"OPF": family_repo}, family="OPF")["ok"]
    bad = refs(tmp_path, fs="OPF-FS-999", repo=item["repo"])
    assert not CF.verify_ba_refs_ids(bad, family_repo_roots={"OPF": family_repo}, family="OPF")["ok"]


@pytest.mark.parametrize("family", ["PLT", "DEN", "CON", "OPF", "MSF", "LEND"])
def test_every_active_family_mapping_has_cataloged_spec(family):
    mapping = yaml.safe_load(REFS.read_text(encoding="utf-8"))["families"][family]
    catalog = yaml.safe_load((ROOT / "config" / "ba-spec-catalog.yaml").read_text(encoding="utf-8"))["specs"]
    known = {
        (x["repo"], x["use_case_id"], x["feature_set_id"], x["feature_id"])
        for x in catalog if x["family"] == family
    }
    for inc in mapping["increments"]:
        assert (mapping["repo"], inc["use_case_id"], inc["feature_set_id"], inc["feature_id"]) in known


def test_non_git_directory_does_not_read_parent_repository(tmp_path, family_repo):
    from orchestrator import chief_feed as CF

    add_branch_spec(family_repo, "@UC-OPF-03 @OPF-FS-03 @OPF-F11\nFeature: Mapped\n")
    nested = family_repo / "nested"
    nested.mkdir()
    assert CF._committed_feature_spec_exists(nested, "UC-OPF-03", "OPF-FS-03", "OPF-F11") is None


def test_catalog_accepts_named_github_remote_of_runtime(tmp_path, family_repo):
    from orchestrator import chief_feed as CF

    catalog = yaml.safe_load((ROOT / "config" / "ba-spec-catalog.yaml").read_text(encoding="utf-8"))
    item = next(x for x in catalog["specs"] if x["family"] == "OPF")
    p = refs(tmp_path, uc=item["use_case_id"], fs=item["feature_set_id"], fi=item["feature_id"], repo=item["repo"])
    git(family_repo, "remote", "add", "origin", "/tmp/bootstrap.bundle")
    git(family_repo, "remote", "add", "github", f"https://github.com/{item['repo']}.git")
    assert CF.verify_ba_refs_ids(p, family_repo_roots={"OPF": family_repo}, family="OPF")["ok"]
