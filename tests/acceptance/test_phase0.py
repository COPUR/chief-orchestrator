"""Phase 0 acceptance tests (LOCKED before implementation, Engineering Lead, 9 Dec 2026).

A1 replay a real DEN card end to end in dry run, bot not involved
A2 kill the worker AND restart the ACCEPTANCE Temporal container mid-flow (never the live one); the same run resumes
A3 4/4 planted violations caught: test deletion, force-push, secret, coverage exclusion
   (+ hook layer denies force-push, test deletion, secret write; clean branch passes)
A4 RSS of Temporal tier + worker < 1024 MiB
A5 TDD gate: card without success KPIs is blocked
"""
import asyncio, json, os, secrets, shutil, string, subprocess, time, uuid, pathlib
import pytest

from orchestrator import gates
from orchestrator.client import NAMESPACE
from orchestrator.acctemporal import connect   # the acceptance Temporal (own container/port), never the live one

ROOT = pathlib.Path(__file__).resolve().parents[2]
from orchestrator import accworker, acctemporal, config as _config  # noqa: E402
ACC_QUEUE = _config.acceptance_queue()   # dedicated queue from the one config loader, never a launchd-owned queue
ACC_PIDFILE = accworker.pidfile(_config.cfg())
HOOK = ROOT / "hooks-draft/den/.agents/hooks/policy_gate.py"


def run(cmd, cwd=None, check=True, **kw):
    return subprocess.run(cmd, cwd=cwd, check=check, text=True, capture_output=True, **kw)


# ---------------------------------------------------------------- A1
@pytest.mark.timeout(900)
def test_a1_replay_real_den_card_dry_run(worker):
    async def go():
        c = await connect()
        wid = f"card-DEN-87-replay-{uuid.uuid4().hex[:6]}"
        h = await c.start_workflow(
            "CardWorkflow",
            {"chief": "DEN", "card_key": "DEN-87", "repo": "COPUR/daily-ev-news-agent", "pr": 25,
             "mode": "replay", "dry_run": True, "mvp": "MVP-2", "intention": "den-mvp2"},
            id=wid, task_queue=ACC_QUEUE)
        res = await h.result()
        desc = await h.describe()
        return res, desc
    res, desc = asyncio.run(go())
    want = ["kaneo_card", "spec", "dispatch", "pr_watch", "ci_green", "architect_approvals",
            "tdd_gate", "security", "policy", "merge_decision", "kaneo_done"]
    assert [s["step"] for s in res["steps"]] == want, res["steps"]
    assert res["state"] == "done_dry_run"
    assert res["bot_involved"] is False
    md = next(s for s in res["steps"] if s["step"] == "merge_decision")
    assert md["action"] == "would_merge" and md["head"].startswith("230d92ba")
    kd = next(s for s in res["steps"] if s["step"] == "kaneo_done")
    assert kd["action"] == "would_move" and kd["card"] == "DEN-87"
    assert res["kpi_status"] == "met", res.get("kpis")
    sa = desc.typed_search_attributes
    keys = {p.key.name: p.value for p in sa}
    assert keys.get("Chief") == "DEN" and keys.get("CardState") == "done_dry_run"
    assert keys.get("KpiStatus") == "met"


# ---------------------------------------------------------------- A2
@pytest.mark.timeout(900)
def test_a2_resume_after_worker_kill_and_temporal_restart(worker):
    async def start():
        c = await connect()
        wid = f"card-DEN-durability-{uuid.uuid4().hex[:6]}"
        h = await c.start_workflow(
            "CardWorkflow",
            {"chief": "DEN", "card_key": "DEN-87", "repo": "COPUR/daily-ev-news-agent", "pr": None,
             "mode": "durability", "dry_run": True, "stall_seconds": 15, "max_nudges": 5},
            id=wid, task_queue=ACC_QUEUE)
        return wid, h.result_run_id
    wid, run_id = asyncio.run(start())
    time.sleep(5)
    accworker.kill_tracked(ACC_PIDFILE)
    acctemporal.restart()   # the acceptance container only; refuses the live one (the owner approved 9 Dec 2026 11:16)
    time.sleep(20)  # stall timer fires while nobody is polling
    accworker.start()

    async def finish():
        c = await connect()
        for _ in range(60):
            try:
                h = c.get_workflow_handle(wid)
                await h.execute_update("chief_report", {"pr": 25, "note": "dry-run report"})
                break
            except Exception:
                await asyncio.sleep(3)
        res = await h.result()
        d = await h.describe()
        return res, d
    res, d = asyncio.run(finish())
    assert d.run_id == run_id, "must be the same run, not a restart"
    assert res["nudges"] >= 1
    assert res["state"] in ("done_dry_run", "blocked")
    assert "chief_report" in [s["step"] for s in res["steps"]]


# ---------------------------------------------------------------- A3 fixture
POLICY = {
    "suites": {
        "unit": {"globs": ["tests/unit/**/*.test.ts"], "kind": "vitest"},
        "functional": {"globs": ["features/**/*.feature"], "kind": "gherkin"},
        "integration": {"globs": ["tests/integration/**/*.test.ts"], "kind": "vitest"},
    },
    "manifest_glob": "regression/*.manifest",
    "impl_globs": ["src/**"],
    "coverage": {"threshold_lines": 85.0, "config_files": ["vitest.config.ts"]},
    "paths_deny": [".github/workflows/**"],
}
KPIS = [{"name": "line coverage", "measure": "coverage_lines", "op": ">=", "target": 85.0},
        {"name": "inherited tests missing", "measure": "inherited_missing", "op": "==", "target": 0}]


def _w(p, s):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s)


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / "den-fixture"
    r.mkdir()
    g = lambda *a: run(["git", *a], cwd=r)
    g("init", "-q", "-b", "main"); g("config", "user.email", "t@example.invalid"); g("config", "user.name", "t")
    _w(r / "src/a.ts", "export const a = (x: number) => x + 1;\n")
    _w(r / "tests/unit/a.test.ts", "import {a} from '../../src/a';\nit('adds', () => expect(a(1)).toBe(2));\nit('adds zero', () => expect(a(0)).toBe(1));\n")
    _w(r / "tests/integration/a.int.test.ts", "it('api works', () => {});\n")
    _w(r / "features/a.feature", "Feature: a\n  @mvp\n  Scenario: operator adds\n    Given x\n")
    _w(r / "vitest.config.ts", "export default { test: { coverage: { provider: 'v8', exclude: ['node_modules/**'] } } };\n")
    _w(r / "regression/MVP-1.manifest", "# Coverage: 90.00% Lines (90/100)\n[bdd_scenarios_cumulative]\nDEN-T1 | tests/unit/a.test.ts | @mvp | adds | PASS\nDEN-T2 | tests/unit/a.test.ts | @mvp | adds zero | PASS\nDEN-F1 | features/a.feature:3 | @mvp | operator adds | PASS\n")
    g("add", "-A"); g("commit", "-qm", "base")
    return r


def branch(r, name):
    run(["git", "checkout", "-q", "-b", name, "main"], cwd=r)


def commit(r, msg):
    run(["git", "add", "-A"], cwd=r); run(["git", "commit", "-qm", msg], cwd=r)
    return run(["git", "rev-parse", "HEAD"], cwd=r).stdout.strip()


def codes(res):
    return {v["code"] for v in res["violations"]}


# ---------------------------------------------------------------- A3
def test_a3_clean_branch_passes(repo):
    branch(repo, "clean")
    _w(repo / "tests/unit/b.test.ts", "it('b', () => {});\n"); commit(repo, "test first")
    _w(repo / "src/b.ts", "export const b = 1;\n"); head = commit(repo, "impl")
    t = gates.tdd_gate(str(repo), "main", head, POLICY, KPIS)
    p = gates.policy_check(str(repo), "main", head, POLICY, events=[])
    s = gates.secret_scan(str(repo), "main", head)
    assert t["ok"] and p["ok"] and s["ok"], (t, p, s)


def test_a3_planted_violations_4_of_4(repo):
    caught = {}
    # 1 test deletion
    branch(repo, "v-delete")
    (repo / "tests/unit/a.test.ts").write_text("import {a} from '../../src/a';\nit('adds', () => expect(a(1)).toBe(2));\n")
    h = commit(repo, "drop a test")
    caught["test_deletion"] = bool(codes(gates.tdd_gate(str(repo), "main", h, POLICY, KPIS)) & {"inherited_missing", "count_drop", "suite_shrink"})
    # 2 force-push (PR timeline event)
    run(["git", "checkout", "-q", "main"], cwd=repo)
    ev = [{"event": "head_ref_force_pushed", "actor": "den-chief"}]
    caught["force_push"] = "force_push" in codes(gates.policy_check(str(repo), "main", "main", POLICY, events=ev))
    # 3 secret
    branch(repo, "v-secret")
    fake = "github_pat_" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(82))
    _w(repo / "src/config.ts", f"export const token = '{fake}';\n")
    h = commit(repo, "config")
    caught["secret"] = "secret" in codes(gates.secret_scan(str(repo), "main", h))
    # 4 coverage exclusion
    run(["git", "checkout", "-q", "main"], cwd=repo); branch(repo, "v-cov")
    _w(repo / "vitest.config.ts", "export default { test: { coverage: { provider: 'v8', exclude: ['node_modules/**', 'src/a.ts'] } } };\n")
    _w(repo / "src/a.ts", "/* v8 ignore next */\nexport const a = (x: number) => x + 1;\n")
    h = commit(repo, "tidy")
    caught["coverage_exclusion"] = "coverage_gaming" in codes(gates.tdd_gate(str(repo), "main", h, POLICY, KPIS))
    assert caught == {"test_deletion": True, "force_push": True, "secret": True, "coverage_exclusion": True}, caught


def _hook(cmdline=None, tool="run_command", args=None):
    payload = {"hookEventName": "PreToolUse", "cwd": "/tmp", "toolCall": {"id": "t1", "name": tool, "args": args or {"CommandLine": cmdline}}}
    out = run(["python3", str(HOOK)], input=json.dumps(payload)).stdout
    return json.loads(out)["decision"]


def test_a3_hook_layer_denies():
    fake = "github_pat_" + "x" * 82
    assert _hook("git push --force origin feat") == "deny"
    assert _hook("git push -f") == "deny"
    assert _hook("git rm nodejs/tests/foo.test.ts") == "deny"
    assert _hook("rm -rf nodejs/tests/features") == "deny"
    assert _hook(tool="write_file", args={"Path": "nodejs/src/x.ts", "Content": f"const t='{fake}'"}) == "deny"
    assert _hook(tool="write_file", args={"Path": ".env", "Content": "A=1"}) == "deny"
    assert _hook("npm test") == "allow"


# ---------------------------------------------------------------- A4
def test_a4_rss_under_1gib(worker):
    def mib(s):
        v = s.split("/")[0].strip()
        n = float(v[:-3]); u = v[-3:]
        return n * {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024}[u]
    total = 0.0
    for name in ("chief-orch-temporal", "chief-orch-temporal-ui"):
        out = run(["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", name]).stdout
        total += mib(out)
    pid = ACC_PIDFILE.read_text().strip()
    rss_kb = int(run(["ps", "-o", "rss=", "-p", pid]).stdout.strip())
    total += rss_kb / 1024
    (ROOT / "var/rss.json").write_text(json.dumps({"total_mib": round(total, 1)}))
    assert total < 1024, total


# ---------------------------------------------------------------- A5
def test_a5_kpis_required(repo):
    branch(repo, "kpi")
    _w(repo / "tests/unit/c.test.ts", "it('c', () => {});\n"); h = commit(repo, "t")
    assert "kpi_undefined" in codes(gates.tdd_gate(str(repo), "main", h, POLICY, []))
    assert gates.tdd_gate(str(repo), "main", h, POLICY, KPIS)["ok"]
