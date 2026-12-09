"""Unit: config/artifact-lifecycle.yaml is loaded, defaulted and validated ONLY by config.py (single loader rule)."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest, yaml
from orchestrator import config as C

REQUIRED_MODULES = {"git_worktree", "gradle", "node", "python", "docker_images", "buildx_cache", "dind_volumes", "runner_work",
                    "codeql_db", "scanner_db", "kind", "release_package", "logs"}
REPORT_ONLY = {"local_models", "vm_disks", "backups"}


def lf(tmp_path, doc):
    p = tmp_path / "lf.yaml"; p.write_text(yaml.safe_dump(doc)); return p


def good():
    return yaml.safe_load((C.ROOT / "config/artifact-lifecycle.yaml").read_text())


def test_default_lifecycle_file_has_every_stack_module_and_report_only_modules():
    lc = C.load()["lifecycle"]
    assert REQUIRED_MODULES <= set(lc["modules"])
    assert {m for m, v in lc["modules"].items() if v["action"] == "report_only"} >= REPORT_ONLY


def test_every_deleting_module_declares_events_that_exist():
    lc = C.load_lifecycle()
    for name, m in lc["modules"].items():
        if m["action"] != "report_only":
            assert m["obsolete_on"], name
        for ev in m["obsolete_on"]:
            assert ev in lc["events"], f"{name}: unknown event {ev}"


def test_report_only_modules_cannot_declare_obsolete_events(tmp_path):
    d = good(); d["modules"]["local_models"]["obsolete_on"] = {"pr_closed": "x"}
    with pytest.raises(C.ConfigError, match="report_only"):
        C.load_lifecycle(lf(tmp_path, d))


def test_unknown_event_is_rejected(tmp_path):
    d = good(); d["modules"]["gradle"]["obsolete_on"]["no_such_event"] = "x"
    with pytest.raises(C.ConfigError, match="no_such_event"):
        C.load_lifecycle(lf(tmp_path, d))


def test_unknown_action_is_rejected(tmp_path):
    d = good(); d["modules"]["gradle"]["action"] = "yolo"
    with pytest.raises(C.ConfigError, match="action"):
        C.load_lifecycle(lf(tmp_path, d))


def test_denylist_and_protection_cannot_be_weakened(tmp_path):
    for mutate, msg in ((lambda d: d["safety"].update(denylist_paths=[]), "denylist"),
                        (lambda d: d["safety"]["protect"].update(rollback_pins=False), "rollback"),
                        (lambda d: d["safety"].update(require_clean_worktree=False), "clean"),
                        (lambda d: d["safety"].update(denylist_docker_volumes=[]), "volumes")):
        d = good(); mutate(d)
        with pytest.raises(C.ConfigError, match=msg):
            C.load_lifecycle(lf(tmp_path, d))


@pytest.mark.parametrize("plat", C.PLATFORMS)
def test_mandatory_denylist_entries_are_always_present_even_if_file_omits_them(tmp_path, plat):
    d = good(); d["safety"]["denylist_paths"] = ["${home}/only-this"]
    lc = C.load_lifecycle(lf(tmp_path, d), platform=plat)
    deny, v = lc["safety"]["denylist_paths"], lc["vars"]
    for need in ("kaneo-pm-work", "brain", "Documents", "Desktop", "Downloads"):
        assert f"{v['home']}/{need}" in deny
    assert v["keychain_dir"] in deny and f"{v['home']}/only-this" in deny


def test_darwin_denylist_protects_the_keychains_dir(monkeypatch):
    monkeypatch.setenv("HOME", "/Users/tester")
    assert "/Users/tester/Library/Keychains" in C.load_lifecycle(platform="darwin")["safety"]["denylist_paths"]


@pytest.mark.parametrize("plat", ("linux", "container"))
def test_linux_and_container_tables_contain_no_macos_paths(plat, monkeypatch):
    monkeypatch.setenv("HOME", "/home/tester")      # a linux-looking home, whatever machine runs the test
    lc = C.load_lifecycle(platform=plat, extra_vars={"orch_var": "/srv/chief/var"})   # (the repo checkout itself may live anywhere)
    blob = yaml.safe_dump({k: v for k, v in lc.items() if k != "platforms"})
    assert "/Library/" not in blob and "/Users/" not in blob and "diskutil" not in blob


def test_container_platform_resolves_to_container_roots():
    lc = C.load_lifecycle(platform="container")
    assert lc["modules"]["git_worktree"]["roots"][0].startswith("/workspace/")
    assert lc["platform"] == "container"


@pytest.mark.parametrize("env,sysp,exp", [({"CHIEF_PLATFORM": "linux"}, "darwin", "linux"), ({"CHIEF_IN_CONTAINER": "1"}, "darwin", "container"),
                                          ({}, "darwin", "darwin"), ({}, "linux", "linux")])
def test_platform_detection(env, sysp, exp, tmp_path):
    assert C.detect_platform(env, sysp, dockerenv=str(tmp_path / "nope")) == exp


def test_dockerenv_marks_container_and_bad_platform_rejected(tmp_path):
    f = tmp_path / ".dockerenv"; f.write_text("")
    assert C.detect_platform({}, "darwin", dockerenv=str(f)) == "container"
    with pytest.raises(C.ConfigError, match="CHIEF_PLATFORM"):
        C.detect_platform({"CHIEF_PLATFORM": "beos"})


def test_unknown_path_variable_and_missing_platform_table_are_rejected(tmp_path):
    d = good(); d["modules"]["logs"]["paths"].append("${nope}/x")
    with pytest.raises(C.ConfigError, match="nope"):
        C.load_lifecycle(lf(tmp_path, d), platform="darwin")
    d = good(); del d["platforms"]["linux"]
    with pytest.raises(C.ConfigError, match="platform linux"):
        C.load_lifecycle(lf(tmp_path, d), platform="linux")


def test_paths_are_expanded_and_absolute():
    lc = C.load_lifecycle()
    for m in lc["modules"].values():
        for p in m.get("roots", []) + m.get("paths", []):
            assert pathlib.Path(p).is_absolute(), p


def test_thresholds_validated(tmp_path):
    d = good(); d["triggers"]["threshold_free_gib"] = 10
    with pytest.raises(C.ConfigError, match="threshold"):
        C.load_lifecycle(lf(tmp_path, d))     # trigger must be above the 20 GiB heavy-job refusal level


def test_lifecycle_path_comes_from_main_config_not_hardcoded(tmp_path):
    other = lf(tmp_path, good())
    main = tmp_path / "o.yaml"; main.write_text(yaml.safe_dump({"paths": {"lifecycle": str(other)}}))
    assert C.load(main)["lifecycle"]["version"] == 1
