"""Unit tests for orchestrator.zerosec (0security + foxguard + decide-CVE adapter). Written BEFORE the code."""
import json, pathlib, stat, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import zerosec, canary

ZS = {"enabled": True,
      "foxguard": {"block_severities": ["critical"], "review_severities": ["high"]},
      "sbom": {"block_severities": ["high", "critical"], "block_malicious": True},
      "agent_config": {"block_severities": ["high", "critical"]},
      "decide_cve": {"decider": None}}

FOX = json.dumps({"findings": [
    {"rule_id": "js/no-eval", "severity": "critical", "file": "./a.js", "line": 3, "cwe": "CWE-95"},
    {"rule_id": "js/no-xss-innerhtml", "severity": "high", "file": "./b.js", "line": 7, "cwe": "CWE-79"},
    {"rule_id": "js/no-hardcoded-secret", "severity": "low", "file": "./c.js", "line": 1, "cwe": "CWE-798"}]})
SBOM = json.dumps({"checked": 3, "advisories": [
    {"purl": "pkg:npm/lodash@4.17.20", "id": "GHSA-35jh-r3h4-6jhm", "aliases": ["CVE-2021-23337"], "summary": "x",
     "severity": "high", "malicious": False, "fixed": ["4.17.21"], "fixedVersion": "4.17.21"},
    {"purl": "pkg:npm/evil@1.0.0", "id": "MAL-2026-1", "aliases": [], "summary": "m", "severity": "medium", "malicious": True, "fixed": []},
    {"purl": "pkg:npm/glob@10.5.0", "id": "GHSA-3g3m", "aliases": [], "summary": "g", "severity": "medium", "malicious": False, "fixed": []}],
    "withoutDetails": 0, "unresolved": []})
AC = json.dumps({"findings": [{"ruleId": "agent-config/hidden-unicode", "severity": "medium", "file": "AGENTS.md", "line": 1},
                              {"ruleId": "agent-config/secret", "severity": "high", "file": ".mcp.json", "line": 2}]})


def test_parse_foxguard():
    f = zerosec.parse_foxguard(FOX)
    assert [x["severity"] for x in f] == ["critical", "high", "low"]
    assert f[0]["rule"] == "js/no-eval" and f[0]["file"] == "a.js" and f[0]["line"] == 3


def test_parse_sbom_check_and_key():
    a = zerosec.parse_sbom_check(SBOM)
    assert len(a) == 3 and a[1]["malicious"] is True
    assert zerosec.advisory_key(a[0]) == "pkg:npm/lodash@4.17.20|GHSA-35jh-r3h4-6jhm"


def test_parse_agent_config():
    a = zerosec.parse_agent_config(AC)
    assert [x["severity"] for x in a] == ["medium", "high"] and a[1]["rule"] == "agent-config/secret"


def test_parse_rejects_garbage():
    with pytest.raises(ValueError):
        zerosec.parse_foxguard("not json")
    with pytest.raises(ValueError):
        zerosec.parse_sbom_check("{}")


def test_new_only_is_diff_by_key():
    base = zerosec.parse_sbom_check(SBOM)[2:]
    head = zerosec.parse_sbom_check(SBOM)
    new = zerosec.new_only(base, head, zerosec.advisory_key)
    assert [zerosec.advisory_key(x) for x in new] == ["pkg:npm/lodash@4.17.20|GHSA-35jh-r3h4-6jhm", "pkg:npm/evil@1.0.0|MAL-2026-1"]


def test_evaluate_blocks_critical_new_advisory_malicious_and_agent_config():
    r = zerosec.evaluate(ZS, zerosec.parse_foxguard(FOX), zerosec.parse_sbom_check(SBOM), zerosec.parse_agent_config(AC))
    codes = {v["code"] for v in r["violations"]}
    assert codes == {"foxguard_critical", "new_advisory", "malicious_package", "agent_config"}
    assert r["ok"] is False
    assert [x["rule"] for x in r["review"]] == ["js/no-xss-innerhtml"]  # high SAST = lead, recorded not blocking


def test_evaluate_clean_and_medium_advisory_ok():
    adv = [a for a in zerosec.parse_sbom_check(SBOM) if a["id"] == "GHSA-3g3m"]
    r = zerosec.evaluate(ZS, [], adv, [])
    assert r["ok"] and r["violations"] == []


def test_evaluate_disabled_fails_closed_when_required():
    r = zerosec.evaluate({**ZS, "enabled": False}, [], [], [])
    assert r["ok"] is False and r["violations"][0]["code"] == "zerosec_disabled"


def test_tool_path_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(zerosec, "BIN_DIRS", [tmp_path])
    assert zerosec.tool_path("foxguard") is None
    p = tmp_path / "foxguard-darwin-arm64"; p.write_text("#!/bin/sh\n"); p.chmod(0o755)
    assert zerosec.tool_path("foxguard") == str(p)
    assert zerosec.tool_path("0security") is None


def test_xpsd_verdicts_parse_and_waivable():
    raw = json.dumps([{"finding": {"id": "CVE-2021-23337"}, "verdict": {"reachable": "no", "confidence": "high"}},
                      {"finding": {"id": "GHSA-x"}, "verdict": {"reachable": "yes", "confidence": "high"}},
                      {"finding": {"id": "CVE-3"}, "verdict": {"reachable": "no", "confidence": "low"}},
                      {"finding": {"id": "CVE-4"}, "raw_output": "unparsed"}])
    v = zerosec.parse_xpsd_verdicts(raw)
    assert v["CVE-2021-23337"]["reachable"] == "no" and v["CVE-4"]["reachable"] == "uncertain"
    adv = [{"purl": "p", "id": "GHSA-35jh", "aliases": ["CVE-2021-23337"], "severity": "high"},
           {"purl": "q", "id": "GHSA-x", "aliases": [], "severity": "high"},
           {"purl": "r", "id": "CVE-3", "aliases": [], "severity": "high"}]
    out = zerosec.apply_decisions(adv, v)
    assert [a["id"] for a in out["waivable"]] == ["GHSA-35jh"]          # reachable=no AND confidence high only
    assert {a["id"] for a in out["still_blocking"]} == {"GHSA-x", "CVE-3"}


def test_decide_cve_without_decider_is_undecided(tmp_path):
    r = zerosec.decide_cve([{"id": "CVE-1", "purl": "pkg:npm/a@1", "severity": "high", "aliases": []}], None, str(tmp_path))
    assert r["status"] == "undecided" and r["verdicts"] == {}


def test_decide_cve_runs_decider_and_reads_verdicts(tmp_path):
    fake = tmp_path / "fake-xpsd"
    fake.write_text('#!/bin/sh\nmkdir -p out/xpsd\necho \'[{"finding":{"id":"CVE-1"},"verdict":{"reachable":"no","confidence":"high"}}]\' > out/xpsd/verdicts.json\n')
    fake.chmod(0o755)
    r = zerosec.decide_cve([{"id": "CVE-1", "purl": "pkg:npm/a@1", "severity": "high", "aliases": []}], str(fake), str(tmp_path))
    assert r["status"] == "decided" and r["verdicts"]["CVE-1"]["reachable"] == "no"


def test_decide_cve_decider_failure_is_undecided_not_pass(tmp_path):
    bad = tmp_path / "bad"; bad.write_text("#!/bin/sh\nexit 3\n"); bad.chmod(0o755)
    r = zerosec.decide_cve([{"id": "CVE-1", "purl": "p", "severity": "high", "aliases": []}], str(bad), str(tmp_path))
    assert r["status"] == "undecided" and "exit 3" in r["error"]


def test_stage_plan():
    assert zerosec.stage_plan("pre_merge") == ["gitleaks", "trivy_new", "foxguard_diff", "sbom_check_new", "agent_config_new", "dependabot", "pqc"]
    assert "foxguard_full" in zerosec.stage_plan("red_team") and "planted_cve" in zerosec.stage_plan("red_team")
    assert zerosec.stage_plan("canary") == ["sbom_check_vs_stable", "agent_config_new"]
    with pytest.raises(KeyError):
        zerosec.stage_plan("nope")


def test_canary_security_regression_rolls_back():
    stats = {"by_build": {"v1": 10, "v2": 5}, "kpi_met": {"v1": 1.0, "v2": 1.0}}
    assert canary.evaluate(stats)["action"] == "promote"
    r = canary.evaluate(stats, security_blocked=True)
    assert r["action"] == "rollback" and "security" in r["why"]
    assert canary.evaluate({"by_build": {"v1": 3}, "kpi_met": {"v1": 1.0}}, security_blocked=True)["action"] == "hold"


def test_tool_path_falls_back_to_path_lookup(monkeypatch, tmp_path):
    monkeypatch.setattr(zerosec, "BIN_DIRS", [tmp_path])
    monkeypatch.setattr(zerosec.shutil, "which", lambda n: "/usr/local/bin/foxguard" if n == "foxguard" else None)
    assert zerosec.tool_path("foxguard") == "/usr/local/bin/foxguard"


def test_xpsd_verdicts_skip_items_without_finding_id_and_accept_dict_form():
    raw = json.dumps({"verdicts": [{"verdict": {"reachable": "no"}}, {"finding": {"id": "A"}, "verdict": {"reachable": "YES", "confidence": "High"}}]})
    assert zerosec.parse_xpsd_verdicts(raw) == {"A": {"reachable": "yes", "confidence": "high"}}


def test_decide_cve_without_verdicts_file_is_undecided(tmp_path):
    quiet = tmp_path / "quiet"; quiet.write_text("#!/bin/sh\nexit 0\n"); quiet.chmod(0o755)
    r = zerosec.decide_cve([{"id": "CVE-1", "purl": "p@1", "severity": "high", "aliases": []}], str(quiet), str(tmp_path))
    assert r["status"] == "undecided" and "no verdicts" in r["error"]


class _Stub:
    """Replace zerosec._run with a scripted tool-by-tool result so each failure path is exercised for real."""
    def __init__(self, fail_on):
        self.fail_on = fail_on

    def __call__(self, cmd, cwd=None, timeout=900):
        joined = " ".join(map(str, cmd))
        if "worktree add" in joined:
            if self.fail_on == "worktree":
                return 128, "", "bad ref"
            import tempfile
            pathlib.Path(cmd[-2]).mkdir(exist_ok=True)
            return 0, "", ""
        if "worktree remove" in joined:
            return 0, "", ""
        if cmd[1:2] == ["diff"]:
            return (3, "", "fox crash") if self.fail_on == "foxguard" else (0, '{"findings": []}', "")
        if "generate" in cmd:
            return (1, "", "gen crash") if self.fail_on == "generate" else (0, "", "")
        if "check" in cmd:
            if self.fail_on == "check":
                return 1, "", "check crash"
            pathlib.Path(cmd[cmd.index("-o") + 1]).write_text('{"advisories": []}'); return 0, "", ""
        if "agent-config" in cmd:
            if self.fail_on == "agent":
                return 5, "", "ac crash"
            pathlib.Path(cmd[cmd.index("-o") + 1]).write_text('{"findings": []}'); return 0, "", ""
        raise AssertionError(cmd)


@pytest.mark.parametrize("stage,needle", [("worktree", "bad ref"), ("foxguard", "foxguard failed"), ("generate", "sbom generate failed"),
                                          ("check", "sbom check failed"), ("agent", "agent-config failed")])
def test_scan_converts_every_tool_failure_into_a_blocking_scanner_error(monkeypatch, stage, needle):
    monkeypatch.setattr(zerosec, "tool_path", lambda n: "/bin/true")
    monkeypatch.setattr(zerosec, "_run", _Stub(stage))
    r = zerosec.scan("/repo", "b", "h", ZS)
    assert r["ok"] is False and r["violations"][0]["code"] == "scanner_error" and needle in r["violations"][0]["detail"]


def test_scan_all_clean_with_scripted_tools(monkeypatch):
    monkeypatch.setattr(zerosec, "tool_path", lambda n: "/bin/true")
    monkeypatch.setattr(zerosec, "_run", _Stub("none"))
    r = zerosec.scan("/repo", "b", "h", ZS)
    assert r["ok"] and r["metrics"]["sbom"]["new_total"] == 0 and r["new_advisories"] == []


# ---- 9 Dec 2026 (the owner's decision 5): only CRITICAL blocks; HIGH is recorded for the dashboard
ZS5 = {**ZS, "sbom": {"block_severities": ["critical"], "review_severities": ["high"], "block_malicious": True},
       "agent_config": {"block_severities": ["critical"], "review_severities": ["high"]}}


def test_high_advisory_and_high_agent_config_are_recorded_not_blocking():
    adv = zerosec.parse_sbom_check(SBOM); ac = zerosec.parse_agent_config(AC)
    r = zerosec.evaluate(ZS5, [], [a for a in adv if a["severity"] == "high" and not a["malicious"]], ac)
    assert r["ok"] is True and r["violations"] == []
    kinds = {(x["kind"], x.get("id") or x.get("rule")) for x in r["review"]}
    assert ("advisory", "GHSA-35jh-r3h4-6jhm") in kinds and ("agent_config", "agent-config/secret") in kinds


def test_critical_still_blocks_and_malicious_still_blocks():
    crit = [{"purl": "pkg:npm/x@1", "id": "GHSA-c", "severity": "critical", "malicious": False, "aliases": []}]
    assert zerosec.evaluate(ZS5, [], crit, [])["violations"][0]["code"] == "new_advisory"
    assert zerosec.evaluate(ZS5, [], [], [{"rule": "r", "severity": "critical", "file": "f", "line": 1}])["violations"][0]["code"] == "agent_config"
    assert zerosec.evaluate(ZS5, zerosec.parse_foxguard(FOX), [], [])["violations"][0]["code"] == "foxguard_critical"


def test_den_policy_blocks_only_critical_and_records_high():
    import yaml, pathlib
    p = yaml.safe_load((pathlib.Path(__file__).resolve().parents[2] / "policy/den.yaml").read_text())["security"]
    assert p["block_severities"] == ["CRITICAL"] and p["review_severities"] == ["HIGH"]
    zs = p["zerosec"]
    assert zs["foxguard"]["block_severities"] == ["critical"] and zs["sbom"]["block_severities"] == ["critical"]
    assert zs["agent_config"]["block_severities"] == ["critical"] and "high" in zs["sbom"]["review_severities"]
    assert zs["sbom"]["block_malicious"] is True
