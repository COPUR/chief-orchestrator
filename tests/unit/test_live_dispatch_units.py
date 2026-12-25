"""Live dispatch for DEN only (Ali, 9 Dec 2026 15:31 Dubai). Unit level:
- per-family live flag in the single config loader (repos[].live, only with enabled), chiefs section validated;
- the four merge gates (CI green, coverage > 85 with no exclusions, cumulative manifest passes with nothing deleted or
  skipped, architect approval on the current head) plus TDD / security / policy;
- the widened Kaneo client (list a project's cards, create a card, comment, move status) behind kaneo.writes_enabled,
  configured projects only, audited, dry run honoured;
- the live activities (chief_select, chief_health, dispatch_live, requeue, merge_execute, kaneo_done_live)."""
import json, pathlib, sys, types
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
import yaml
from orchestrator import config as C, mergegates as MG, kaneo_assign as KA, activities as A
from orchestrator.chiefs import registry as R

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEN_PID, DEN_USER = "rnfye6azt9632o7r1ehm8157", "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw"


def load_with(tmp_path, doc):
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(doc))
    return C.load(path=p, env={})


# ---------------------------------------------------------------- config
def test_defaults_keep_every_family_dry_and_kaneo_writes_off(tmp_path):
    c = load_with(tmp_path, {"repos": [{"slug": "den", "chief": "DEN", "repo": "COPUR/x", "enabled": True, "test_runner": "manifest"}]})
    assert c["repos"][0]["live"] is False and not C.is_live(c, "DEN")
    assert c["kaneo"]["writes_enabled"] is False
    ch = c["chiefs"]
    assert ch["heartbeat_ttl_s"] >= 30 and 1 <= ch["health_check_s"] < ch["heartbeat_ttl_s"] and ch["requeue_wait_s"] >= 1
    assert pathlib.Path(ch["store_dir"]).is_absolute()


def test_live_flag_is_per_family_and_requires_enabled(tmp_path):
    c = load_with(tmp_path, {"repos": [{"slug": "den", "chief": "DEN", "repo": "COPUR/x", "enabled": True, "live": True, "test_runner": "manifest"},
                                       {"slug": "con", "chief": "CON", "repo": "COPUR/y", "enabled": True, "test_runner": "manifest"}]})
    assert C.is_live(c, "DEN") and C.is_live(c, "den") and not C.is_live(c, "CON") and not C.is_live(c, "MSF")
    assert C.live_families(c) == {"DEN"}
    with pytest.raises(C.ConfigError):
        load_with(tmp_path, {"repos": [{"slug": "con", "chief": "CON", "repo": "COPUR/y", "enabled": False, "live": True}]})
    with pytest.raises(C.ConfigError):
        load_with(tmp_path, {"repos": [{"slug": "con", "chief": "CON", "repo": "COPUR/y", "enabled": True, "live": "yes", "test_runner": "manifest"}]})


@pytest.mark.parametrize("over", [{"heartbeat_ttl_s": 10}, {"health_check_s": 0}, {"health_check_s": 900, "heartbeat_ttl_s": 900},
                                  {"requeue_wait_s": 0}, {"token_registry_secret": "Bad Name"}])
def test_chiefs_section_is_validated(tmp_path, over):
    with pytest.raises(C.ConfigError):
        load_with(tmp_path, {"chiefs": over})


def test_handoff_mode_start_and_kaneo_source_via_are_validated(tmp_path):
    assert load_with(tmp_path, {"intake": {"handoff": {"mode": "start"}}})["intake"]["handoff"]["mode"] == "start"
    with pytest.raises(C.ConfigError):
        load_with(tmp_path, {"intake": {"sources": {"kaneo": {"enabled": True, "projects": ["DEN"], "via": "ftp"}}}})
    with pytest.raises(C.ConfigError):
        load_with(tmp_path, {"kaneo": {"writes_enabled": "true"}})


def test_base_config_stays_phase0_and_only_the_den_worker_gets_the_live_profile():
    base = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    assert base["profile"] is None and base["intake"]["dry_run"] is True and base["kaneo"]["writes_enabled"] is False
    assert C.load(path=ROOT / "config/orchestrator.yaml", env={"CHIEF_QUEUE": "chief-measure-1"})["profile"] is None
    assert C.load(path=ROOT / "config/orchestrator.yaml", env={"CHIEF_QUEUE": "chief-den"})["profile"] == "live"
    assert C.load(path=ROOT / "config/orchestrator.yaml", env={"CHIEF_QUEUE": "chief-den", "CHIEF_PROFILE": "none"})["profile"] is None
    with pytest.raises(C.ConfigError):
        C.load(path=ROOT / "config/orchestrator.yaml", env={"CHIEF_PROFILE": "prod"})


def test_deployment_config_has_den_live_and_everything_else_dry():
    c = C.load(path=ROOT / "config/orchestrator.yaml", env={"CHIEF_PROFILE": "live"})
    assert C.live_families(c) == {"DEN"}
    assert c["kaneo"]["writes_enabled"] is True and c["intake"]["dry_run"] is False
    k = c["intake"]["sources"]["kaneo"]
    assert k["enabled"] is True and k["projects"] == ["DEN"] and k["via"] == "api"
    assert c["intake"]["handoff"]["mode"] == "start"
    for s in ("jira", "figma"):
        assert c["intake"]["sources"][s]["enabled"] is False
    owners = {v["project"]: v for v in c["kaneo"]["expected_owners"].values()}
    assert owners["DEN"]["user_id"] == DEN_USER


# ---------------------------------------------------------------- merge gates
def tdd(cov=90.0, violations=(), **m):
    return {"ok": not violations, "violations": [{"code": v, "detail": ""} for v in violations],
            "metrics": {"coverage_lines": cov, "ignore_pragmas_added": 0, "inherited_missing": 0, **m}}


GOOD_VERIF = {
    "ok": True,
    "status": "GREEN",
    "signature_valid": True,
    "ci_agreed": True,
    "bundle_coverage_pct": 92.0,
    "min_module_coverage_pct": 90.0,
    "blocker_findings": [],
    "failed_suites": [],
    "reasons": [],
    "head_sha": "a" * 40,
    "evidence": {
        "authority": "independent_container",
        "algorithm": "hmac-sha256",
        "signature": "0" * 64,
        "head_sha": "a" * 40,
    },
}
GOOD = dict(ci={"ok": True}, ap={"ok": True}, sec={"ok": True}, pol={"ok": True}, verification=GOOD_VERIF)


def test_all_gates_green_allows_merge():
    g = MG.merge_gates(tdd=tdd(), **GOOD)
    assert g == {"ci_green": True, "coverage_gt_85_no_exclusions": True, "cumulative_manifest_pass": True,
                 "architect_approval_on_head": True, "tdd": True, "security": True, "policy": True,
                 "independent_verification": True}
    assert MG.blocking(g) == []


@pytest.mark.parametrize("cov", [85.0, 84.9, None])
def test_coverage_must_be_strictly_above_85(cov):
    assert MG.merge_gates(tdd=tdd(cov=cov), **GOOD)["coverage_gt_85_no_exclusions"] is False


@pytest.mark.parametrize("t", [tdd(violations=["coverage_gaming"]), tdd(ignore_pragmas_added=2)])
def test_coverage_exclusions_block(t):
    assert MG.merge_gates(tdd=t, **GOOD)["coverage_gt_85_no_exclusions"] is False


@pytest.mark.parametrize("code", ["inherited_missing", "inherited_weakened", "manifest_removed", "test_removed", "new_skip",
                                  "suite_shrink", "count_drop", "suite_missing"])
def test_manifest_gate_blocks_deleted_skipped_or_missing_tests(code):
    g = MG.merge_gates(tdd=tdd(violations=[code]), **GOOD)
    assert g["cumulative_manifest_pass"] is False and "cumulative_manifest_pass" in MG.blocking(g)


def test_manifest_gate_blocks_on_metric_even_without_violation():
    assert MG.merge_gates(tdd=tdd(inherited_missing=3), **GOOD)["cumulative_manifest_pass"] is False


def test_ci_and_architect_approval_gates():
    assert MG.blocking(MG.merge_gates(tdd=tdd(), **{**GOOD, "ci": {"ok": False}})) == ["ci_green", "independent_verification"]
    assert MG.blocking(MG.merge_gates(tdd=tdd(), **{**GOOD, "ap": {"ok": False}})) == ["architect_approval_on_head"]
    assert "security" in MG.blocking(MG.merge_gates(tdd=tdd(), **{**GOOD, "sec": {"ok": False}}))


# ---------------------------------------------------------------- Kaneo client (widened, Ali 15:31)
class FakeT:
    def __init__(self):
        self.calls = []
        self.tasks = {"t-den-5": {"id": "t-den-5", "projectId": DEN_PID, "number": 5, "assigneeId": None, "status": "to-do"},
                      "t-x": {"id": "t-x", "projectId": "unmapped", "number": 1}}

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET" and path.startswith("/api/task/tasks/"):
            return 200, {"data": {"id": DEN_PID, "slug": "DEN", "columns": [
                {"slug": "to-do", "tasks": [{"id": "t-den-5", "number": 5, "title": "Card five", "description": "d5", "assigneeId": None}]},
                {"slug": "in-progress", "tasks": [{"id": "t-den-6", "number": 6, "title": "Six", "description": None}]}]}}
        if method == "GET" and path.startswith("/api/task/"):
            t = self.tasks.get(path.rsplit("/", 1)[1])
            return (200, t) if t else (404, {"message": "nf"})
        if method == "POST" and path.startswith("/api/task/"):
            return 200, {"id": "t-new", "number": 77, **body}
        return 200, {"ok": True}


def kcfg(tmp_path, writes=True):
    c = C.load(env={"CHIEF_PROFILE": "live"}, path=ROOT / "config/orchestrator.yaml")
    c = json.loads(json.dumps(c))
    c["kaneo"]["writes_enabled"] = writes
    c["kaneo"]["audit_file"] = str(tmp_path / "kaneo-audit.jsonl")
    return c


def test_writes_are_refused_when_writes_disabled(tmp_path):
    t = FakeT()
    k = KA.KaneoClient(kcfg(tmp_path, writes=False), transport=t)
    for m, p in (("POST", "/api/comment/t-den-5"), ("POST", f"/api/task/{DEN_PID}"), ("PUT", "/api/task/status/t-den-5"),
                 ("GET", f"/api/task/tasks/{DEN_PID}")):
        with pytest.raises(KA.OperationRefused):
            k.request(m, p, {})
    assert t.calls == []


def test_list_tasks_reads_columns_of_a_configured_project_only(tmp_path):
    t = FakeT()
    k = KA.KaneoClient(kcfg(tmp_path), transport=t)
    rows = k.list_tasks("DEN", ["to-do"])
    assert rows == [{"id": "t-den-5", "number": 5, "title": "Card five", "description": "d5", "status": "to-do", "slug": "DEN", "assignee": None}]
    assert len(k.list_tasks("DEN", ["to-do", "in-progress"])) == 2
    with pytest.raises(KA.ProjectRefused):
        k.list_tasks("NOPE", ["to-do"])


def test_comment_create_and_status_are_audited_and_dry_run_never_writes(tmp_path):
    t = FakeT()
    k = KA.KaneoClient(kcfg(tmp_path), transport=t)
    assert k.comment("t-den-5", "orders", dry_run=True)["result"] == "planned"
    assert k.set_status("t-den-5", "done", dry_run=True)["result"] == "planned"
    assert k.create_task("DEN", "New", "body", dry_run=True)["result"] == "planned"
    assert [c[0] for c in t.calls] == ["GET", "GET"]                  # only the reads that check the card's project
    assert k.comment("t-den-5", "orders " + "x" * 20000)["result"] == "commented"
    assert t.calls[-1][0:2] == ("POST", "/api/comment/t-den-5") and len(t.calls[-1][2]["content"]) == 10000
    assert k.set_status("t-den-5", "done")["result"] == "moved"
    assert t.calls[-1] == ("PUT", "/api/task/status/t-den-5", {"status": "done"})
    r = k.create_task("DEN", "New card", "body", status="to-do")
    assert r == {"result": "created", "card": "DEN-77", "task_id": "t-new"}
    assert t.calls[-1][0:2] == ("POST", f"/api/task/{DEN_PID}")
    events = [json.loads(l)["result"] for l in pathlib.Path(tmp_path / "kaneo-audit.jsonl").read_text().splitlines()]
    assert events == ["planned", "planned", "planned", "commented", "moved", "created"]
    assert KA.verify_audit_chain(tmp_path / "kaneo-audit.jsonl")


def test_writes_to_a_card_outside_configured_projects_are_refused(tmp_path):
    t = FakeT()
    k = KA.KaneoClient(kcfg(tmp_path), transport=t)
    with pytest.raises(KA.ProjectRefused):
        k.comment("t-x", "hello")
    with pytest.raises(KA.ProjectRefused):
        k.set_status("t-x", "done")
    with pytest.raises(KA.ProjectRefused):
        k.create_task("NOPE", "t", "b")
    assert not any(c[0] in ("POST", "PUT") for c in t.calls)


def test_failed_write_is_reported_and_audited(tmp_path):
    t = FakeT()
    k = KA.KaneoClient(kcfg(tmp_path), transport=lambda m, p, b=None: (500, {"message": "boom"}) if m != "GET" else t(m, p, b))
    assert k.comment("t-den-5", "x")["result"] == "failed"
    assert k.set_status("t-den-5", "done")["result"] == "failed"
    assert k.create_task("DEN", "t", "b")["result"] == "failed"
    assert k.list_tasks.__name__                                       # list failure path below
    k2 = KA.KaneoClient(kcfg(tmp_path), transport=lambda m, p, b=None: (503, {}))
    with pytest.raises(RuntimeError):
        k2.list_tasks("DEN", ["to-do"])
    with pytest.raises(KA.ProjectRefused):
        k2.comment("t-den-5", "x")                                     # card project unknown when GET fails: refused


# ---------------------------------------------------------------- live activities
class Clock:
    t = 5000.0

    def __call__(self):
        return self.t


@pytest.fixture()
def live(tmp_path, monkeypatch):
    clk = Clock()
    reg = R.ChiefRegistry(tmp_path / "chiefs", ttl_s=60, clock=clk)
    t = FakeT()
    c = kcfg(tmp_path)
    kc = KA.KaneoClient(c, transport=t)
    ran = []

    def run(cmd, env=None, cwd=None, timeout=600):
        ran.append(cmd)
        return 0, "merged", ""
    monkeypatch.setattr(A, "VAR", tmp_path / "var")
    A.configure_live(registry=reg, kaneo=kc, cfg=c, run=run)
    yield types.SimpleNamespace(reg=reg, clk=clk, t=t, ran=ran, c=c)
    A.configure_live()


def reg_den(reg):
    reg.register("den-chief", family="DEN", task_queue="chief-den", capabilities=["tdd"], kaneo_user=DEN_USER,
                 identity_ref="keychain:chief.den.orch-token", by="chief:den-chief")


CARD = {"id": "t-den-5", "key": "DEN-5", "title": "Card five", "status": "to-do", "description": "d"}
SPEC = {"dir": "/tmp/spec", "kpis": []}


def test_chief_select_and_health(live):
    assert A.chief_select("DEN") == {"chief_id": None}
    reg_den(live.reg)
    assert A.chief_select("DEN") == {"chief_id": "den-chief", "kaneo_user": DEN_USER, "task_queue": "chief-den"}
    assert A.chief_health("den-chief")["healthy"] is True
    live.clk.t += 61
    assert A.chief_health("den-chief")["healthy"] is False
    assert A.chief_health("ghost")["healthy"] is False


def test_dispatch_live_enqueues_assigns_and_comments(live):
    reg_den(live.reg)
    sel = A.chief_select("DEN")
    d = A.dispatch_live("DEN", CARD, SPEC, sel, "card-DEN-5")
    assert d["action"] == "dispatched" and d["chief_id"] == "den-chief"
    assert d["kaneo"]["assign"]["result"] == "assigned" and d["kaneo"]["comment"]["result"] == "commented"
    w = live.reg.next_work("den-chief")
    assert w["card_key"] == "DEN-5" and w["workflow_id"] == "card-DEN-5" and pathlib.Path(w["orders"]).exists()
    assert "next_work" in pathlib.Path(w["orders"]).read_text() and "complete_work" in pathlib.Path(w["orders"]).read_text()
    puts = [c for c in live.t.calls if c[0] in ("PUT", "POST")]
    assert puts[0] == ("PUT", "/api/task/assignee/t-den-5", {"userId": DEN_USER}) and puts[1][1] == "/api/comment/t-den-5"


def test_dispatch_live_refuses_a_dry_family_and_an_unhealthy_chief(live):
    from temporalio.exceptions import ApplicationError
    with pytest.raises(ApplicationError):
        A.dispatch_live("CON", {**CARD, "key": "CON-1"}, SPEC, {"chief_id": "x", "kaneo_user": "u"}, "w")
    reg_den(live.reg)
    sel = A.chief_select("DEN")
    live.clk.t += 61
    assert A.dispatch_live("DEN", CARD, SPEC, sel, "card-DEN-5")["action"] == "chief_unhealthy"
    assert live.reg.next_work("den-chief") is None


def test_dispatch_live_with_kaneo_writes_dry_records_plans_only(live):
    live.c["intake"]["dry_run"] = True
    reg_den(live.reg)
    d = A.dispatch_live("DEN", CARD, SPEC, A.chief_select("DEN"), "card-DEN-5")
    assert d["kaneo"]["assign"]["result"] == "planned" and d["kaneo"]["comment"]["result"] == "planned"
    assert not any(c[0] in ("PUT", "POST") for c in live.t.calls)


def test_dispatch_live_records_a_refused_assignment_but_still_queues_for_pull(live):
    live.reg.register("den-chief", family="DEN", task_queue="chief-den", capabilities=[], kaneo_user="someoneElse01",
                      identity_ref="keychain:chief.den.orch-token", by="x")
    d = A.dispatch_live("DEN", CARD, SPEC, A.chief_select("DEN"), "card-DEN-5")
    assert d["kaneo"]["assign"]["result"].startswith("refused")
    assert live.reg.work_for("den-chief", "DEN-5") is not None


def test_requeue_returns_card_and_records_escalation(live):
    reg_den(live.reg)
    A.dispatch_live("DEN", CARD, SPEC, A.chief_select("DEN"), "card-DEN-5")
    r = A.requeue("DEN", "DEN-5", "den-chief", "heartbeat lapsed")
    assert r["action"] == "requeued" and live.reg.work_for("den-chief", "DEN-5") is None
    esc = [json.loads(l) for l in (live.c and (A.VAR / "escalations.jsonl")).read_text().splitlines()]
    assert esc[-1]["card"] == "DEN-5" and "heartbeat lapsed" in esc[-1]["reason"]
    assert A.requeue("DEN", "DEN-5", "den-chief", "again")["action"] == "already_requeued"


SNAP = {"pr": 31, "head": "a" * 40, "base": "b" * 40}


def test_merge_execute_merges_only_when_every_gate_is_green(live, monkeypatch):
    monkeypatch.setattr(A, "_gh_env", lambda chief: ({}, "keychain:chief.den.github-pat"))
    gates = MG.merge_gates(tdd=tdd(), **GOOD)
    r = A.merge_execute("DEN", "COPUR/daily-ev-news-agent", SNAP, gates)
    assert r["action"] == "merged"
    assert live.ran[-1] == ["gh", "pr", "merge", "31", "-R", "COPUR/daily-ev-news-agent", "--merge", "--match-head-commit", "a" * 40]
    n = len(live.ran)
    r = A.merge_execute("DEN", "COPUR/daily-ev-news-agent", SNAP, {**gates, "cumulative_manifest_pass": False})
    assert r["action"] == "blocked" and r["blocking"] == ["cumulative_manifest_pass"] and len(live.ran) == n
    rows = (A.VAR / "merge-decisions.live.jsonl").read_text().splitlines()
    assert [json.loads(x)["action"] for x in rows] == ["merged", "blocked"]


def test_merge_execute_refuses_dry_family_and_reports_gh_failure(live, monkeypatch):
    from temporalio.exceptions import ApplicationError
    monkeypatch.setattr(A, "_gh_env", lambda chief: ({}, "x"))
    with pytest.raises(ApplicationError):
        A.merge_execute("CON", "COPUR/y", SNAP, MG.merge_gates(tdd=tdd(), **GOOD))
    A.configure_live(registry=live.reg, kaneo=None, cfg=live.c, run=lambda *a, **k: (1, "", "GH_TOKEN=ghp_secretsecretsecret not mergeable"))
    r = A.merge_execute("DEN", "COPUR/daily-ev-news-agent", SNAP, MG.merge_gates(tdd=tdd(), **GOOD))
    assert r["action"] == "merge_failed" and "ghp_secretsecretsecret" not in json.dumps(r)


def test_merge_execute_refuses_empty_gate_set(live):
    from temporalio.exceptions import ApplicationError
    with pytest.raises(ApplicationError):
        A.merge_execute("DEN", "COPUR/daily-ev-news-agent", SNAP, {})


def test_kaneo_done_live_moves_card_to_done(live):
    r = A.kaneo_done_live(CARD, "DEN")
    assert r["action"] == "moved" and live.t.calls[-1] == ("PUT", "/api/task/status/t-den-5", {"status": "done"})
    live.c["intake"]["dry_run"] = True
    assert A.kaneo_done_live(CARD, "DEN")["action"] == "planned"


class PagedT(FakeT):
    """Kaneo pages /api/task/tasks/{projectId}: default limit 50 across columns, ?status=&limit=&page= filter and page."""
    def __init__(self, n=130):
        super().__init__()
        self.todo = [{"id": f"t-{i}", "number": i, "title": f"C{i}", "description": "", "assigneeId": None} for i in range(1, n + 1)]

    def __call__(self, method, path, body=None):
        if method == "GET" and path.startswith("/api/task/tasks/"):
            self.calls.append((method, path, body))
            from urllib.parse import urlsplit, parse_qs
            q = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
            limit, page = int(q.get("limit", 50)), int(q.get("page", 1))
            todo = self.todo if q.get("status", "to-do") == "to-do" else []
            chunk = todo[(page - 1) * limit: page * limit]
            return 200, {"data": {"id": DEN_PID, "columns": [{"slug": "to-do", "tasks": chunk}, {"slug": "done", "tasks": []}]}}
        return super().__call__(method, path, body)


def test_list_tasks_pages_through_every_card_of_a_status(tmp_path):
    """Live bug 9 Dec 2026: Kaneo returns 50 cards by default, so a 64-card Backlog hid new cards (DEN-107) from intake."""
    t = PagedT(130)
    k = KA.KaneoClient(kcfg(tmp_path), transport=t)
    rows = k.list_tasks("DEN", ["to-do"])
    assert [r["number"] for r in rows] == list(range(1, 131))
    lists = [p for m, p, _ in t.calls if p.startswith("/api/task/tasks/")]
    assert all("status=to-do" in p and "limit=100" in p for p in lists)
    assert [p.rsplit("page=", 1)[1] for p in lists] == ["1", "2"]


def test_list_tasks_stops_at_the_configured_page_cap(tmp_path):
    c = kcfg(tmp_path)
    c["kaneo"]["list_max_pages"] = 1
    k = KA.KaneoClient(c, transport=PagedT(130))
    assert len(k.list_tasks("DEN", ["to-do"])) == 100


def test_list_paging_settings_come_from_the_loader_and_are_validated():
    d = C.load(env={})
    assert d["kaneo"]["list_page_limit"] == 100 and d["kaneo"]["list_max_pages"] >= 1
    for bad in ({"list_page_limit": 0}, {"list_page_limit": 101}, {"list_max_pages": 0}):
        with pytest.raises(C.ConfigError):
            C._validate_live({**d, "kaneo": {**d["kaneo"], **bad}})
