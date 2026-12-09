"""Unit tests for the nightly cve-rescan (orchestrator.cverescan), the rollout helpers and the schedule config. Written BEFORE the code."""
import json, pathlib, subprocess, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest, yaml
from orchestrator import cverescan as C, rollout as R

TRIVY = json.dumps({"Results": [{"Target": "requirements.txt", "Vulnerabilities": [
    {"VulnerabilityID": "CVE-2020-14343", "PkgName": "pyyaml", "InstalledVersion": "5.3", "Severity": "CRITICAL"},
    {"VulnerabilityID": "CVE-9", "PkgName": "x", "InstalledVersion": "1", "Severity": "LOW"}]}]})


def test_policy_file_is_valid_and_lists_the_active_repos():
    t = C.load_targets()
    names = [r["repo"] for r in t["repos"]]
    for n in ("COPUR/daily-ev-news-agent", "COPUR/enterprise-loan-management-system", "COPUR/OPF_Agentive_Platform_V4",
              "COPUR/MasruFi_Framework", "COPUR/n8n-mcp", "COPUR/fintechbankx-lendingpayments-payment-orchestration-recurring-mandates"):
        assert n in names
    assert all(r["chief"] and r["branch"] for r in t["repos"])
    assert t["schedule"] == {"id": "cve-rescan", "cron": "30 2 * * *", "time_zone": "Asia/Dubai", "task_queue": "security-cve"}
    assert t["block"] == ["CRITICAL", "HIGH"] and t["images"]["running"] is True


@pytest.mark.parametrize("bad", [{"repos": [{"repo": "a/b"}]}, {"repos": []}, {"repos": [{"repo": "a/b", "chief": "X", "branch": "m"}], "block": ["SEVERE"]}])
def test_load_targets_validates(tmp_path, bad):
    p = tmp_path / "p.yaml"; p.write_text(yaml.safe_dump(bad))
    with pytest.raises(ValueError):
        C.load_targets(p)


def test_image_owner():
    owners = {"deliverable-den": "DEN", "deliverable-opf": "OPF", "agent-squads": "PLT"}
    assert C.image_owner("deliverable-den-app:local", owners, "PLT") == "DEN"
    assert C.image_owner("redis:8", owners, "PLT") == "PLT"


def test_slug():
    assert C.slug("COPUR/daily-ev-news-agent") == "daily-ev-news-agent" and C.slug("deliverable-den-app:local") == "deliverable-den-app-local"


def test_rescan_diff_new_then_quiet_and_baseline(tmp_path):
    f = [{"key": "trivy:pyyaml@5.3|CVE-2020-14343", "severity": "CRITICAL"}, {"key": "trivy:x@1|CVE-9", "severity": "LOW"}]
    d = C.rescan_diff("r", f, [], str(tmp_path), ["CRITICAL", "HIGH"])
    assert [x["key"] for x in d["new"]] == ["trivy:pyyaml@5.3|CVE-2020-14343"] and d["first_run"] is True and d["counts"]["CRITICAL"] == 1
    d = C.rescan_diff("r", f, [], str(tmp_path), ["CRITICAL", "HIGH"])
    assert d["new"] == [] and d["first_run"] is False
    d = C.rescan_diff("r2", f, ["trivy:pyyaml@5.3|CVE-2020-14343"], str(tmp_path), ["CRITICAL", "HIGH"])
    assert d["new"] == [] and d["baselined"] == 1


def test_write_fix_spec(tmp_path):
    s = C.write_fix_spec("DEN", "daily-ev-news-agent", [{"key": "trivy:pyyaml@5.3|CVE-1", "severity": "CRITICAL"}], str(tmp_path), "20261209")
    assert s["card"]["key"] == "CVE-daily-ev-news-agent-20261209" and s["spec"]["dir"].endswith("CVE-daily-ev-news-agent-20261209")
    req = pathlib.Path(s["spec"]["dir"], "requirements.md").read_text()
    assert "CVE-1" in req and "test first" in req.lower() and "dep-precheck" in req and "never delete" in req.lower()


class Fake:
    def __init__(self, fn):
        self.fn, self.calls = fn, []

    def __call__(self, cmd, cwd=None, timeout=None):
        self.calls.append(cmd)
        return self.fn(cmd)


def _trivy_writes(cmd):
    if cmd[0] == "trivy" and "--output" in cmd:
        pathlib.Path(cmd[cmd.index("--output") + 1]).write_text(TRIVY if "json" in cmd else "{}")
    return (0, "", "")


def test_rescan_repo_clones_then_fetches_and_scans_sbom(tmp_path, monkeypatch):
    fk = Fake(_trivy_writes); monkeypatch.setattr(C, "_run", fk)
    t = {"repo": "a/b", "chief": "X", "branch": "main", "url": "file:///x"}
    r = C.rescan_repo(t, str(tmp_path))
    assert fk.calls[0][:2] == ["git", "clone"] and r["sbom"].endswith(".cdx.json") and r["findings"][0]["severity"] == "CRITICAL"
    (tmp_path / "rescan/mirrors/b/.git").mkdir(parents=True)
    (tmp_path / "rescan/mirrors/b/.security").mkdir(parents=True)
    (tmp_path / "rescan/mirrors/b/.security/cve-baseline.json").write_text(json.dumps({"version": 1, "entries": [{"key": "k1", "severity": "HIGH"}]}))
    fk.calls.clear(); r = C.rescan_repo(t, str(tmp_path))
    assert fk.calls[0][:3] == ["git", "-C", str(tmp_path / "rescan/mirrors/b")] and "fetch" in fk.calls[0] and r["baseline"] == ["k1"]
    monkeypatch.setattr(C, "_run", Fake(lambda c: (1, "", "fatal: repository not found token=ghp_abcdefghijklmnopqrstuvwxyz")))
    with pytest.raises(RuntimeError) as e:
        C.rescan_repo(t, str(tmp_path / "other"))
    assert "ghp_" not in str(e.value)


def test_rescan_images_lists_running_and_scans_each(tmp_path, monkeypatch):
    def fn(cmd):
        if cmd[:2] == ["docker", "ps"]:
            return (0, "a:1\nb:2\na:1\n", "")
        return _trivy_writes(cmd)
    monkeypatch.setattr(C, "_run", Fake(fn))
    r = C.rescan_images({"running": True}, str(tmp_path))
    assert [x["image"] for x in r] == ["a:1", "b:2"] and r[0]["findings"][0]["key"] == "trivy:pyyaml@5.3|CVE-2020-14343"
    assert C.rescan_images({"running": False}, str(tmp_path)) == []
    assert [x["image"] for x in C.rescan_images({"running": False, "list": ["c:3"]}, str(tmp_path))] == ["c:3"]
    monkeypatch.setattr(C, "_run", Fake(lambda c: (1, "", "docker down")))
    with pytest.raises(RuntimeError):
        C.rescan_images({"running": True}, str(tmp_path))
    monkeypatch.setattr(C, "_run", Fake(lambda c: (0, "z:1\n", "") if c[0] == "docker" else (1, "", "trivy err")))
    assert C.rescan_images({"running": True}, str(tmp_path))[0]["error"].startswith("trivy")


def test_run_masks_and_times_out():
    rc, out, err = C._run(["sh", "-c", "echo token=abcdefghijklmnop >&2; exit 4"])
    assert rc == 4 and "abcdefghijklmnop" not in err


def test_record_rescan(tmp_path):
    C.record_rescan({"state": "done", "x": "token=abcdefghijklmnop"}, str(tmp_path))
    line = (tmp_path / "cve-rescan/runs.jsonl").read_text()
    assert '"done"' in line and "abcdefghijklmnop" not in line


def test_var_dir_default():
    assert C.var_dir(None).endswith("/var") and C.var_dir("/tmp/x") == "/tmp/x"


def test_render_workflow_private_and_public():
    pub = R.render_workflow(private=False, default_branch="main")
    prv = R.render_workflow(private=True, default_branch="master")
    assert "runs-on: ubuntu-latest" in pub and "self-hosted" not in pub
    assert "runs-on: [self-hosted, linux, copur-free]" in prv and "branches: [master]" in prv
    assert R.render_workflow(private=False, default_branch="master", runs_on="${{ fromJSON(vars.X) }}").count("${{ fromJSON(vars.X) }}") == 2
    d = yaml.safe_load(pub)
    assert set(d["jobs"]) == {"deps-secrets-0security", "images-sbom"} and d["permissions"] == {"contents": "read"}


def test_rollout_cli(tmp_path, capsys):
    r = tmp_path / "r"; r.mkdir(); subprocess.run(["git", "init", "-q", str(r)], check=True)
    assert R.main(["hooks", str(r)]) == 0 and "pre-push" in capsys.readouterr().out
    assert R.main(["vendor", str(r), "--public", "--branch", "main", "--images", "", "--k8s", ""]) == 0
    assert (r / "scripts/security/shiftleft.py").exists()
    assert R.main(["vendor", str(r), "--private", "--branch", "master", "--images", "", "--k8s", "", "--runs-on", "[self-hosted]"]) == 0
    with pytest.raises(SystemExit):
        R.main(["bogus"])


def test_cron_of_structured_calendar():
    from temporalio.client import ScheduleSpec, ScheduleCalendarSpec, ScheduleRange
    from orchestrator import cve_schedule as CS
    full = lambda a, b: (ScheduleRange(a, b),)
    cal = ScheduleCalendarSpec(second=(ScheduleRange(0),), minute=(ScheduleRange(30),), hour=(ScheduleRange(2),),
                               day_of_month=full(1, 31), month=full(1, 12), day_of_week=full(0, 6))
    assert CS.cron_of(ScheduleSpec(calendars=[cal])) == ["30 2 * * *"]
    cal2 = ScheduleCalendarSpec(second=(ScheduleRange(0),), minute=(ScheduleRange(0),), hour=(ScheduleRange(7, 23),),
                                day_of_month=full(1, 31), month=full(1, 12), day_of_week=(ScheduleRange(1, 5),))
    assert CS.cron_of(ScheduleSpec(calendars=[cal2])) == ["0 7-23 * * 1-5"]
    assert CS.cron_of(ScheduleSpec(cron_expressions=["1 2 * * *"])) == ["1 2 * * *"]


def test_rollout_vendor_writes_prebuild_into_the_init_script(tmp_path):
    r = tmp_path / "r"; r.mkdir()
    assert R.main(["vendor", str(r), "--public", "--branch", "main", "--images", "a=.:Dockerfile", "--prebuild", "./gradlew bootJar"]) == 0
    assert ': "${SHIFT_LEFT_PREBUILD:=./gradlew bootJar}"' in (r / "scripts/security/shift-left-init.sh").read_text()


def test_render_workflow_concurrency_group_includes_workflow_and_ref():
    import yaml
    wf = yaml.safe_load(R.render_workflow(private=True, default_branch="main"))
    g = wf["concurrency"]["group"]
    assert "github.workflow" in g and "github.ref" in g and wf["concurrency"]["cancel-in-progress"] is True


def test_render_workflow_sets_up_java_only_for_jvm_prebuilds():
    import yaml
    plain = R.render_workflow(private=True, default_branch="main")
    assert "setup-java" not in plain and "__SETUP__" not in plain
    jvm = yaml.safe_load(R.render_workflow(private=True, default_branch="main", prebuild="./gradlew bootJar", java_version="26"))
    steps = jvm["jobs"]["images-sbom"]["steps"]
    sj = [s for s in steps if str(s.get("uses", "")).startswith("actions/setup-java")]
    assert sj and sj[0]["with"] == {"distribution": "temurin", "java-version": "26"}
    assert steps.index(sj[0]) < [i for i, s in enumerate(steps) if "image-scan" in str(s.get("run", ""))][0]
    assert "setup-java" in R.render_workflow(private=False, default_branch="main", prebuild="mvn -q package")


def test_vendor_passes_prebuild_into_workflow(tmp_path):
    R.vendor(tmp_path, private=True, default_branch="main", images="", k8s_paths="", prebuild="./gradlew bootJar", java_version="21")
    assert "java-version: \"21\"" in (tmp_path / ".github/workflows/shift-left-cve.yml").read_text()


def test_rollout_cli_java_version_flag(tmp_path):
    assert R.main(["vendor", str(tmp_path), "--private", "--branch", "main", "--prebuild", "./gradlew bootJar", "--java-version", "26"]) == 0
    assert 'java-version: "26"' in (tmp_path / ".github/workflows/shift-left-cve.yml").read_text()


def test_vendor_ships_contract_tests_and_workflow_runs_them(tmp_path):
    R.vendor(tmp_path, private=True, default_branch="main", images="", k8s_paths="")
    assert (tmp_path / "scripts/security/tests/test_shiftleft_vendored.py").exists()
    wf = (tmp_path / ".github/workflows/shift-left-cve.yml").read_text()
    assert "python3 -m unittest discover -s scripts/security/tests" in wf


def test_vendor_node_port_ships_mjs_and_no_python(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    files = R.vendor(tmp_path, private=True, default_branch="main", images="", k8s_paths="", lang="node")
    assert "scripts/security/shiftleft.mjs" in files and "scripts/security/tests/shiftleft.test.mjs" in files
    assert not [f for f in files if f.endswith(".py")]
    wf = (tmp_path / ".github/workflows/shift-left-cve.yml").read_text()
    assert "node scripts/security/shiftleft.mjs" in wf and "node --test \"scripts/security/tests/**/*.test.mjs\"" in wf and "python" not in wf
    assert "node " in (tmp_path / "scripts/security/shift-left-init.sh").read_text()
    hook = (R.TPL / "pre-push").read_text()   # installed by install_hook / bin/install-hooks; prefers the Node port when present
    assert 'runner=node; tool="$top/scripts/security/shiftleft.mjs"' in hook


def test_vendor_default_is_still_python(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    files = R.vendor(tmp_path, private=True, default_branch="main", images="", k8s_paths="")
    assert "scripts/security/shiftleft.py" in files and "scripts/security/shiftleft.mjs" not in files
