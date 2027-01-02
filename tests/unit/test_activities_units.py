"""Unit tests for activities (ActivityEnvironment, no Temporal server). External commands are replaced at the
orchestrator._run/_gh seam; file writes go to tmp_path."""
import json, os, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from temporalio.testing import ActivityEnvironment
from orchestrator import activities as A


def run(fn, *args):
    return ActivityEnvironment().run(fn, *args)


@pytest.fixture()
def var(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "VAR", tmp_path / "var")
    monkeypatch.setattr(A, "GUI_LOCK", tmp_path / "locks" / "gui.lock")
    return tmp_path


def test_policy_and_intention_loaders():
    assert A.load_policy("DEN")["repo"] == "COPUR/daily-ev-news-agent"
    assert A.load_intention("den-mvp2")["mvp"] == "MVP-2"
    assert A.load_intention("does-not-exist") == {}
    assert A.now().endswith("+04:00") or "+" in A.now() or "-" in A.now()


def test_gh_env_prefers_keychain_token_else_login(monkeypatch, tmp_path):
    helper = tmp_path / "gh-app-token.sh"
    helper.write_text("#!/bin/sh\necho tok123\n")
    monkeypatch.setitem(A._C, "vm_github", {"token_helper": str(helper), "app_name": "linux-agent-host-pilot"})
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(A, "_run", lambda cmd, **k: (0, "tok123\n", ""))
    env, ident = A._gh_env("DEN")
    assert env["GH_TOKEN"] == "tok123" and ident == "gh-app:linux-agent-host-pilot"
    monkeypatch.setattr(A, "_run", lambda cmd, **k: (44, "", "not found"))
    env, ident = A._gh_env("DEN")
    assert ident == "gh-login(read-only)"


def test_gh_wrapper_success_and_failure(monkeypatch):
    monkeypatch.setattr(A, "_gh_env", lambda c: ({}, "id"))
    monkeypatch.setattr(A, "_run", lambda cmd, **k: (0, "out", ""))
    assert A._gh("DEN", ["pr", "list"]) == ("out", "id")
    monkeypatch.setattr(A, "_run", lambda cmd, **k: (1, "", "bad"))
    with pytest.raises(RuntimeError):
        A._gh("DEN", ["pr", "list"])


def test_mac_guard_parses_json_or_falls_back(monkeypatch, tmp_path):
    guard_script = tmp_path / "mac_guard.sh"
    guard_script.write_text("#!/bin/sh\n")
    monkeypatch.setattr(A, "GUARD", guard_script)
    monkeypatch.setattr(A, "_run", lambda cmd, **k: (0, 'noise\n{"ok":true,"reason":"safe"}\n', ""))
    assert run(A.mac_guard) == {"ok": True, "reason": "safe"}
    monkeypatch.setattr(A, "_run", lambda cmd, **k: (3, "garbage", ""))
    assert run(A.mac_guard) == {"ok": False, "reason": "unparsed"}
    # Linux VM native guard when script is absent (Gap 5)
    monkeypatch.setattr(A, "GUARD", tmp_path / "missing_guard.sh")
    linux_res = run(A.mac_guard)
    assert linux_res["platform"] == "linux-vm"
    assert isinstance(linux_res["ok"], bool)
    assert isinstance(linux_res["load_pct"], float)
    assert isinstance(linux_res["free_mem_pct"], float)


def test_kaneo_card_parses_row_and_sanitises_slug(monkeypatch):
    seen = {}

    def fake(cmd, **k):
        seen["sql"] = cmd[-1]
        return 0, "tid\x1f87\x1fTitle\x1fin-progress\x1fdesc\x1fDEN\n", ""
    monkeypatch.setattr(A, "_run", fake)
    c = run(A.kaneo_card, "DEN-87")
    assert c == {"id": "tid", "key": "DEN-87", "title": "Title", "status": "in-progress", "description": "desc"}
    run(A.kaneo_card, "D'EN-1")
    assert "D'EN" not in seen["sql"] and "slug='DEN'" in seen["sql"]
    monkeypatch.setattr(A, "_run", lambda cmd, **k: (1, "", "db down"))
    with pytest.raises(RuntimeError):
        run(A.kaneo_card, "DEN-87")


def test_render_spec_writes_ears_kpis(var):
    out = run(A.render_spec, {"key": "DEN-9", "title": "T", "description": "D"}, "den-mvp2")
    d = pathlib.Path(out["dir"])
    assert (d / "requirements.md").read_text().count("THE SYSTEM SHALL") == 3 and (d / "tasks.md").exists()
    out2 = run(A.render_spec, {"key": "DEN-10", "title": "T", "description": ""}, "missing-intention")
    assert out2["kpis"] == []


def test_dispatch_dry_run_busy_and_disabled(var):
    card, spec = {"key": "DEN-9"}, {"dir": "/x"}
    assert run(A.dispatch, "DEN", card, spec, True)["action"] == "would_send"
    assert not A.GUI_LOCK.exists()                                 # released
    assert run(A.dispatch, "DEN", card, spec, False)["action"] == "send_disabled_phase0"
    A.GUI_LOCK.mkdir(parents=True)
    r = run(A.dispatch, "DEN", card, spec, True)
    assert r["action"] == "gui_busy" and r["gui_lock"] == "busy" and A.GUI_LOCK.exists()  # not stolen


def test_pr_snapshot_shapes_checks_reviews_events(monkeypatch):
    view = {"number": 7, "state": "OPEN", "headRefOid": "h", "baseRefOid": "b", "mergeStateStatus": "CLEAN", "mergedAt": None,
            "statusCheckRollup": [{"name": "Quality", "workflowName": "CI", "conclusion": "success"}, {"context": "ctx", "state": "pending"}],
            "reviews": [{"author": {"login": "COPUR"}, "state": "COMMENTED", "body": "x" * 900, "commit": {"oid": "h"}}, {"author": None, "state": "X", "body": None, "commit": None}]}

    def fake(chief, args):
        if args[0] == "pr":
            return json.dumps(view), "id"
        return '{"event":"head_ref_force_pushed","actor":"den"}\n\n', "id"
    monkeypatch.setattr(A, "_gh", fake)
    s = A.pr_snapshot.__wrapped__("DEN", "o/r", 7) if hasattr(A.pr_snapshot, "__wrapped__") else run(A.pr_snapshot, "DEN", "o/r", 7)
    assert s["head"] == "h" and s["checks"][0]["conclusion"] == "SUCCESS" and s["checks"][1]["name"] == "ctx"
    assert len(s["reviews"][0]["body"]) == 600 and s["reviews"][1]["author"] == "" and s["events"][0]["actor"] == "den"


def test_evaluate_ci_and_approvals():
    snap = {"head": "h", "checks": [{"conclusion": "SUCCESS"}, {"conclusion": "FAILURE", "name": "q"}], "reviews": []}
    r = run(A.evaluate_ci, snap, "DEN")
    assert r["ok"] is False and r["failing"][0]["name"] == "q"
    assert run(A.evaluate_ci, {"checks": []}, "DEN")["ok"] is False          # no checks at all is not green
    rv = lambda role, v, c="h": {"commit": c, "body": f"**[{role}-architect] VERDICT: {v}** x"}
    snap = {"head": "h", "reviews": [rv("technology", "APPROVED"), rv("application", "REQUEST_CHANGES"),
                                     {"commit": "h", "body": "[cicd-devsecops-agent] **VERDICT: APPROVE**"}, rv("business", "APPROVE", "old"),
                                     {"commit": "h", "body": "no verdict"}]}
    a = run(A.evaluate_approvals, snap, "DEN")
    assert a["approved_roles"] == ["cicd-devsecops", "technology"] and a["not_approving"] == ["application"]
    assert a["ok"] is False                                              # needs 2 BDAT, has 1
    snap["reviews"].append(rv("data", "APPROVE"))
    assert run(A.evaluate_approvals, snap, "DEN")["ok"] is True


def test_records_are_dry_run_masked_and_append_only(var):
    snap = {"pr": 7, "head": "h" * 40}
    m = run(A.merge_decision, "DEN", "o/r", snap, {"ci": True, "tdd": False}, True)
    assert m["action"] == "blocked" and m["blocking"] == ["tdd"] and "--match-head-commit" in m["command"] and "--admin" not in m["command"]
    m2 = run(A.merge_decision, "DEN", "o/r", snap, {"ci": True}, True)
    assert m2["action"] == "would_merge"
    d = run(A.kaneo_done, {"key": "DEN-1", "id": "t", "status": "in-progress"}, True)
    assert d["action"] == "would_move" and d["dry_run"] is True
    run(A.nudge, "DEN", "DEN-1", 1)
    e = run(A.escalate, "DEN", "DEN-1", "token github_pat_" + "z" * 40 + " leaked")
    assert e["to"] == "Engineering Lead"
    log = (A.VAR / "escalations.jsonl").read_text()
    assert "zzzz" not in log and "MASKED" in log
    assert len((A.VAR / "merge-decisions.dryrun.jsonl").read_text().splitlines()) == 2


def test_mirror_local_and_fetch_failure(monkeypatch):
    assert A._mirror("COPUR/daily-ev-news-agent", {"local": True, "base": "b", "pr": 1}) == (str(A.MIRRORS["COPUR/daily-ev-news-agent"]), "b")
    monkeypatch.setattr(A, "_run", lambda cmd, **k: (1, "", "no network"))
    with pytest.raises(RuntimeError):
        A._mirror("COPUR/daily-ev-news-agent", {"pr": 1, "head": "h", "base": "b"})
    calls = []

    def ok(cmd, **k):
        calls.append(cmd); return 0, "mb\n", ""
    monkeypatch.setattr(A, "_run", ok)
    assert A._mirror("COPUR/daily-ev-news-agent", {"pr": 1, "head": "h", "base": "b"})[1] == "mb"


def test_gate_activities_delegate_to_gates(monkeypatch):
    monkeypatch.setattr(A, "_mirror", lambda repo, snap: ("/m", "base0"))
    monkeypatch.setattr(A.gates, "tdd_gate", lambda m, b, h, pol, kpis, ci_checks=None: {"ok": True, "violations": [], "metrics": {}, "seen": (m, b, h)})
    monkeypatch.setattr(A.gates, "policy_check", lambda m, b, h, pol, ev: {"ok": True, "violations": [], "metrics": {"ev": ev}})
    snap = {"head": "H", "checks": [], "events": [{"event": "x"}]}
    t = run(A.tdd_gate, "DEN", "o/r", snap, "den-mvp2")
    assert t["base"] == "base0" and t["seen"] == ("/m", "base0", "H")
    assert run(A.policy_gate, "DEN", "o/r", snap)["metrics"]["ev"] == [{"event": "x"}]


def test_zerosec_activity_runs_decide_cve_for_new_high_advisories(monkeypatch):
    monkeypatch.setattr(A, "_mirror", lambda repo, snap: ("/m", "b0"))
    adv = [{"purl": "pkg:npm/a@1", "id": "GHSA-1", "aliases": ["CVE-1"], "severity": "high", "malicious": False},
           {"purl": "pkg:npm/m@1", "id": "MAL-1", "aliases": [], "severity": "high", "malicious": True}]
    monkeypatch.setattr(A.zerosec, "scan", lambda m, b, h, zs: {"ok": False, "violations": [{"code": "new_advisory"}], "metrics": {"sbom": {}}, "new_advisories": adv})
    monkeypatch.setattr(A.zerosec, "decide_cve", lambda hc, dec, wd: {"status": "decided", "error": None, "verdicts": {"CVE-1": {"reachable": "no", "confidence": "high"}}})
    r = run(A.zerosec_scan, "DEN", "o/r", {"head": "H"})
    assert r["metrics"]["decide_cve"] == {"status": "decided", "error": None, "waivable": ["GHSA-1"]}
    assert r["ok"] is False                                             # a verdict never unblocks the gate
    monkeypatch.setattr(A.zerosec, "scan", lambda m, b, h, zs: {"ok": True, "violations": [], "metrics": {}, "new_advisories": []})
    assert "decide_cve" not in run(A.zerosec_scan, "DEN", "o/r", {"head": "H"})["metrics"]


def test_security_scan_flags_new_cve_and_dependabot_failure(monkeypatch):
    monkeypatch.setattr(A, "_mirror", lambda repo, snap: ("/m", "b0"))
    monkeypatch.setattr(A.gates, "secret_scan", lambda m, b, h: {"ok": True, "violations": [], "metrics": {}})
    trivy = {"b0": {"Results": []},
             "H": {"Results": [{"Vulnerabilities": [{"VulnerabilityID": "CVE-9", "PkgName": "p", "Severity": "CRITICAL"}]}]}}
    state = {}

    def fake(cmd, **k):
        if cmd[:3] == ["git", "-C", "/m"] and cmd[3] == "worktree" and cmd[4] == "add":
            state["ref"] = cmd[-1]; return 0, "", ""
        if cmd[0] == "trivy":
            return 0, json.dumps(trivy[state["ref"]]), ""
        return 1, "", "x"                                               # worktree remove, cat-file
    monkeypatch.setattr(A, "_run", fake)
    monkeypatch.setattr(A, "_gh", lambda c, a: (_ for _ in ()).throw(RuntimeError("no dependabot")))
    r = run(A.security_scan, "DEN", "o/r", {"head": "H"})
    assert r["ok"] is False and r["violations"][0]["code"] == "new_cve" and r["metrics"]["cve"]["new_count"] == 1
    assert r["metrics"]["dependabot_open_high_critical"].startswith("veri yok")
    assert r["metrics"]["pqc"].startswith("no inventory")
    monkeypatch.setattr(A, "_gh", lambda c, a: ("3\n", "id"))
    assert run(A.security_scan, "DEN", "o/r", {"head": "H"})["metrics"]["dependabot_open_high_critical"] == 3


def test_security_scan_trivy_failure_raises(monkeypatch):
    monkeypatch.setattr(A, "_mirror", lambda repo, snap: ("/m", "b0"))
    monkeypatch.setattr(A.gates, "secret_scan", lambda m, b, h: {"ok": True, "violations": [], "metrics": {}})
    monkeypatch.setattr(A, "_run", lambda cmd, **k: (2, "", "db missing") if cmd[0] == "trivy" else (0, "", ""))
    with pytest.raises(RuntimeError):
        run(A.security_scan, "DEN", "o/r", {"head": "H"})


@pytest.mark.parametrize("retry_rc", [0, 2])
def test_security_scan_downloads_missing_trivy_db_once(monkeypatch, retry_rc):
    monkeypatch.setattr(A, "_mirror", lambda repo, snap: ("/m", "b0"))
    monkeypatch.setattr(A.gates, "secret_scan", lambda m, b, h: {"ok": True, "violations": [], "metrics": {}})
    calls = []
    missing = {"value": True}

    def fake(cmd, **k):
        if cmd[0] == "trivy":
            calls.append(cmd)
            if "--skip-db-update" not in cmd:
                if retry_rc == 0:
                    missing["value"] = False
                return retry_rc, json.dumps({"Results": []}), "" if retry_rc == 0 else "download failed"
            if missing["value"]:
                return 1, "", "FATAL: DB error: --skip-db-update cannot be specified on the first run"
            return 0, json.dumps({"Results": []}), ""
        return 0, "", ""

    monkeypatch.setattr(A, "_run", fake)
    monkeypatch.setattr(A, "_gh", lambda c, a: ("0\n", "id"))
    if retry_rc:
        with pytest.raises(RuntimeError, match="download failed"):
            run(A.security_scan, "DEN", "o/r", {"head": "H"})
        assert len(calls) == 2
    else:
        r = run(A.security_scan, "DEN", "o/r", {"head": "H"})
        assert r["ok"] is True
        assert len(calls) == 3
        assert "--skip-db-update" in calls[2]


def test_security_scan_records_high_cves_without_blocking(monkeypatch):
    monkeypatch.setattr(A, "_mirror", lambda repo, snap: ("/m", "b0"))
    monkeypatch.setattr(A.gates, "secret_scan", lambda m, b, h: {"ok": True, "violations": [], "metrics": {}})
    seen = {}
    trivy = {"b0": {"Results": []},
             "H": {"Results": [{"Vulnerabilities": [{"VulnerabilityID": "CVE-8", "PkgName": "p", "Severity": "HIGH"}]}]}}
    state = {}

    def fake(cmd, **k):
        if cmd[:4] == ["git", "-C", "/m", "worktree"] and cmd[4] == "add":
            state["ref"] = cmd[-1]; return 0, "", ""
        if cmd[0] == "trivy":
            seen["sev"] = cmd[cmd.index("--severity") + 1]; return 0, json.dumps(trivy[state["ref"]]), ""
        return 1, "", "x"
    monkeypatch.setattr(A, "_run", fake)
    monkeypatch.setattr(A, "_gh", lambda c, a: ("0\n", "id"))
    r = run(A.security_scan, "DEN", "o/r", {"head": "H"})
    assert r["ok"] is True and r["violations"] == []
    assert seen["sev"] == "CRITICAL,HIGH"
    assert r["metrics"]["cve"]["new_count"] == 0 and r["metrics"]["cve"]["new_review_count"] == 1
    assert r["metrics"]["cve"]["new_review"] == ["CVE-8|p|HIGH"]


def test_pr_snapshot_carries_labels_and_policy_gate_runs_the_release_gate(monkeypatch):
    monkeypatch.setattr(A, "_mirror", lambda repo, snap: ("/m", "base0"))
    monkeypatch.setattr(A.gates, "policy_check", lambda m, b, h, pol, ev: {"ok": True, "violations": [], "metrics": {}})
    seen = {}
    monkeypatch.setattr(A.releasegate, "check", lambda m, b, h, pol, labels: seen.update(labels=labels) or
                        {"ok": False, "violations": [{"code": "feature_declaration_missing", "detail": "d"}], "metrics": {"applies": True}})
    r = run(A.policy_gate, "DEN", "o/r", {"head": "H", "events": [], "labels": ["feature:F1:added"]})
    assert r["ok"] is False and r["violations"][0]["code"] == "feature_declaration_missing"
    assert seen["labels"] == ["feature:F1:added"] and r["metrics"]["release"]["applies"] is True
    assert "labels" in A.CORE_FIELDS


def test_pr_snapshot_labels(monkeypatch):
    view = {"number": 7, "state": "OPEN", "headRefOid": "h", "baseRefOid": "b", "mergeStateStatus": "CLEAN", "mergedAt": None,
            "statusCheckRollup": [], "reviews": [], "labels": [{"name": "feature:F1:added"}, {"name": "bug"}]}
    monkeypatch.setattr(A, "_gh", lambda chief, args: (json.dumps(view), "id") if args[0] == "pr" else ("", "id"))
    assert run(A.pr_snapshot, "DEN", "o/r", 7)["labels"] == ["feature:F1:added", "bug"]


def test_policy_gate_records_but_does_not_enforce_release_rules_for_replayed_historical_prs(monkeypatch):
    monkeypatch.setattr(A, "_mirror", lambda repo, snap: ("/m", "base0"))
    monkeypatch.setattr(A.gates, "policy_check", lambda m, b, h, pol, ev: {"ok": True, "violations": [], "metrics": {}})
    monkeypatch.setattr(A.releasegate, "check", lambda *a: (_ for _ in ()).throw(AssertionError("must not run for a replay")))
    r = run(A.policy_gate, "DEN", "o/r", {"head": "H", "events": [], "replay": True})
    assert r["ok"] is True and r["metrics"]["release"]["applies"] is False and "predates" in r["metrics"]["release"]["skipped"]
