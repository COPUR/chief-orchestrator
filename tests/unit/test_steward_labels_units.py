"""Unit (Step 2): every artifact is tagged at creation with repo/branch/SHA/PR/package so cleanup is precise and never guesses."""
import json, pathlib, subprocess, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator.steward import labels as L

OWNER = {"repo": "COPUR/daily-ev-news-agent", "branch": "feature/x", "sha": "a" * 40, "pr": 31, "package": None, "producer": "ci"}


def test_docker_labels_use_the_configured_keys_and_skip_empty_values():
    lab = L.docker_labels(OWNER, created="2026-12-09T10:00:00Z")
    assert lab["org.copur.repo"] == "COPUR/daily-ev-news-agent" and lab["org.copur.pr"] == "31"
    assert lab["org.copur.sha"] == "a" * 40 and "org.copur.package" not in lab and lab["org.copur.created"].startswith("2026")


def test_build_args_render_label_flags_in_order():
    args = L.build_args(OWNER, created="t")
    assert args[0] == "--label" and "org.copur.branch=feature/x" in args and len(args) == 2 * len(L.docker_labels(OWNER, created="t"))


def test_labels_round_trip_to_owner():
    assert L.owner_from_labels(L.docker_labels(OWNER, created="t"))["pr"] == 31
    assert L.owner_from_labels({"com.docker.compose.project": "x"}) is None    # unlabelled = unknown owner, never guessed


@pytest.mark.parametrize("bad", [{"repo": ""}, {"sha": "nothex"}, {"pr": "x"}, {"repo": "a b"}])
def test_owner_validation_rejects_bad_values(bad):
    with pytest.raises(L.LabelError):
        L.docker_labels({**OWNER, **bad}, created="t")


def test_manifest_is_written_and_read_back(tmp_path):
    d = tmp_path / "build"; d.mkdir()
    f = L.write_manifest(d, OWNER, created="t")
    assert f.name == ".artifact-manifest.json" and json.loads(f.read_text())["owner"]["sha"] == "a" * 40
    assert L.read_manifest(d)["owner"]["branch"] == "feature/x"


def test_manifest_lookup_walks_up_to_the_nearest_build_dir(tmp_path):
    d = tmp_path / "wt/build"; (d / "libs/x").mkdir(parents=True); L.write_manifest(d, OWNER, created="t")
    assert L.find_manifest(d / "libs/x", stop=tmp_path)["owner"]["pr"] == 31
    assert L.find_manifest(tmp_path / "wt", stop=tmp_path) is None


def test_corrupt_manifest_is_treated_as_unknown(tmp_path):
    (tmp_path / ".artifact-manifest.json").write_text("{nope")
    assert L.read_manifest(tmp_path) is None


def test_owner_from_git_worktree(tmp_path):
    r = tmp_path / "r"; r.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True, text=True).stdout.strip()
    g("init", "-q", "-b", "feature/y"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
    g("remote", "add", "origin", "https://github.com/COPUR/MasruFi_Framework.git")
    (r / "a").write_text("a"); g("add", "-A"); g("commit", "-qm", "a")
    o = L.owner_from_git(r)
    assert o["repo"] == "COPUR/MasruFi_Framework" and o["branch"] == "feature/y" and len(o["sha"]) == 40


@pytest.mark.parametrize("url,exp", [("git@github.com:COPUR/x.git", "COPUR/x"), ("https://github.com/COPUR/y", "COPUR/y"),
                                     ("ssh://git@github.com/COPUR/z.git", "COPUR/z"), ("/tmp/local.git", None)])
def test_repo_slug_normalisation(url, exp):
    assert L.repo_slug(url) == exp


def test_cli_stamp_writes_manifest_and_prints_build_args(tmp_path, capsys):
    d = tmp_path / "dist"; d.mkdir()
    rc = L.main(["stamp", "--dir", str(d), "--repo", "COPUR/x", "--branch", "b", "--sha", "b" * 40, "--pr", "7", "--producer", "agent"])
    out = capsys.readouterr().out
    assert rc == 0 and (d / ".artifact-manifest.json").exists() and "--label org.copur.pr=7" in out


def test_cli_rejects_bad_owner(tmp_path, capsys):
    assert L.main(["stamp", "--dir", str(tmp_path), "--repo", "", "--sha", "zz"]) == 2
