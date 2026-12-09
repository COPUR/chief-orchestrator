"""Functional (Ali approved 9 Dec 2026 11:16 Dubai): the acceptance tests own a Temporal container; no test may restart,
stop or target the live chief-orch-temporal (127.0.0.1:7233). Guards the repo's tests/ tree and the compose project."""
import ast, json, pathlib, re, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest, yaml
from orchestrator import accworker as AW, acctemporal as A, config as C

ROOT = pathlib.Path(C.ROOT)
TESTS = ROOT / "tests"
LIVE = "chief-orch" + "-temporal"                       # assembled so this guard does not trip on itself
LIVE_PORT = "72" + "33"
VERBS = r"(restart|stop|kill|rm|pause|down)"
# docker restart <live>, docker compose ... down on the live project, and a list-form ["docker", "restart", "<live>"]
CMD_RE = re.compile(rf"docker[\"',\s]+{VERBS}\b[^\n]*?(?<![\w-]){LIVE}(?![\w])", re.I)
# A host-side live endpoint (loopback:7233) is always an offence. The docker-network DNS name of the live server
# (chief-orch-temporal:7233) is how the containerised services are configured to reach it, so it is an offence only
# when the same line connects/starts a client or workflow (connect(, Client(, start_workflow, execute_, signal().
ENDPOINT_RE = re.compile(rf"(127\.0\.0\.1|localhost|0\.0\.0\.0):{LIVE_PORT}\b")
DNS_RE = re.compile(rf"(?<![\w-]){LIVE}:{LIVE_PORT}\b")
CONNECT_RE = re.compile(r"connect\s*\(|Client\s*\(|start_workflow|execute_|\.signal\(|get_workflow_handle")
LIVE_PORT_RE = re.compile(rf"\b{LIVE_PORT}\b")


def offences(path: pathlib.Path):
    text = path.read_text()
    out = [f"{path}: {m.group(0)!r}" for m in CMD_RE.finditer(text)]
    out += [f"{path}: live endpoint {m.group(0)!r}" for m in ENDPOINT_RE.finditer(text)]
    for line in text.splitlines():
        if DNS_RE.search(line) and CONNECT_RE.search(line):
            out.append(f"{path}: live endpoint {DNS_RE.search(line).group(0)!r} used to connect")
    if "acceptance" in path.parts:
        out += [f"{path}: live port literal" for _ in LIVE_PORT_RE.finditer(text)]
    return out


def test_guard_patterns_catch_the_old_a2_line_and_other_ways_to_disturb_live():
    bad = ['run(["docker", "restart", "chief-orch-temporal"])', "docker restart chief-orch-temporal",
           "os.system('docker stop chief-orch-temporal')", 'Client.connect("127.0.0.1:7233")', "target = 'localhost:7233'"]
    assert [b for b in bad if CMD_RE.search(b) or ENDPOINT_RE.search(b)] == bad
    ok = ['run(["docker", "restart", "chief-orch-acc-temporal"])', "docker stats chief-orch-temporal --no-stream",
          'docker inspect chief-orch-temporal-ui']
    assert not [o for o in ok if CMD_RE.search(o) or ENDPOINT_RE.search(o)]


def test_guard_allows_config_only_mention_of_the_docker_dns_name_but_flags_connecting_to_it(tmp_path):
    cfg_only = tmp_path / "test_cfg.py"
    cfg_only.write_text('ov.write_text(yaml.safe_dump({"temporal": {"target": "chief-orch-temporal:7233"}}))\n'
                        'assert c["temporal"]["target"] == "chief-orch-temporal:7233"\n')
    assert offences(cfg_only) == []
    connecting = tmp_path / "test_conn.py"
    connecting.write_text('c = await Client.connect("chief-orch-temporal:7233")\n')
    assert len(offences(connecting)) == 1
    loop = tmp_path / "test_loop.py"
    loop.write_text('target = "127.0.0.1:7233"\n')
    assert len(offences(loop)) == 1


def test_no_file_under_tests_restarts_stops_or_targets_the_live_temporal():
    found = []
    for p in sorted(TESTS.rglob("*.py")):
        if p.name == pathlib.Path(__file__).name:
            continue
        found += offences(p)
    assert found == [], "tests must never disturb the live chief-orch-temporal:\n" + "\n".join(found)


def test_no_test_file_runs_compose_down_or_stop_on_the_live_project():
    pat = re.compile(r"compose[^\n]*(\s-p\s+chief-orch\b(?!-)|--project-name[ =]chief-orch\b(?!-))[^\n]*\b(down|stop|restart|kill|rm)\b")
    bad = [str(p) for p in TESTS.rglob("*.py") if p.name != pathlib.Path(__file__).name and pat.search(p.read_text())]
    assert bad == []


def _a2():
    tree = ast.parse((TESTS / "acceptance/test_phase0.py").read_text())
    return next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name.startswith("test_a2"))


def test_a2_restarts_the_acceptance_container_via_the_loader_driven_helper():
    calls = [ast.unparse(n.func) for n in ast.walk(_a2()) if isinstance(n, ast.Call)]
    assert "acctemporal.restart" in calls, calls
    assert "accworker.kill_tracked" in calls and "accworker.start" in calls
    assert "run" not in calls, "A2 must not shell out to docker itself"


def test_a2_and_a1_connect_to_the_acceptance_temporal_not_the_live_one():
    src = (TESTS / "acceptance/test_phase0.py").read_text()
    assert "from orchestrator.acctemporal import connect" in src
    assert "orchestrator.client import connect" not in src and "client import connect" not in src


def test_acceptance_fixture_serialises_and_ensures_the_acceptance_temporal_before_the_worker():
    src = (TESTS / "acceptance/conftest.py").read_text()
    assert src.index("session_lock") < src.index("acctemporal.ensure") < src.index("accworker.start")


def test_acceptance_worker_is_started_against_the_acceptance_temporal(monkeypatch, tmp_path):
    seen = {}

    class P:
        pid = 4242
        def poll(self): return None

    def fake_popen(args, **kw):
        seen["env"] = kw["env"]; return P()
    monkeypatch.setattr(AW.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(AW.time, "sleep", lambda s: None)
    monkeypatch.setattr(AW.time, "monotonic", iter(range(0, 1000, 10)).__next__)
    c = C.load(env={"CHIEF_ORCH_TARGET": "10.9.9.9:1111"})
    c["paths"]["var_dir"] = str(tmp_path); c["acceptance"]["worker_start_wait_s"] = 0
    AW.start(c, owner=1)
    t = C.acceptance_temporal(c)
    assert seen["env"]["CHIEF_ORCH_TARGET"] == t["target"] and seen["env"]["CHIEF_ORCH_NAMESPACE"] == t["namespace"]
    assert seen["env"]["CHIEF_QUEUE"] == C.acceptance_queue(c) and seen["env"]["CHIEF_ACCEPTANCE_WORKER"] == "1"
    # and the child's own loader accepts exactly that environment (and would refuse the live target)
    assert C.load(env=seen["env"])["temporal"]["target"] == t["target"]


# ---- the compose project -------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load((ROOT / "compose.acceptance.yml").read_text())


def test_compose_is_a_separate_project_with_its_own_volume_and_no_live_names(compose):
    text = json.dumps(compose)                  # parsed content: comments may mention the live names
    assert compose["name"] == C.acceptance_temporal(C.load(env={}))["project"]
    assert LIVE not in text and "agent-squads_default" not in text
    assert compose["volumes"] and all(not (v or {}).get("external") for v in compose["volumes"].values())
    assert not compose.get("networks"), "uses the project's own default network, never the Kaneo network"


def test_compose_binds_loopback_only_on_the_configured_port_and_names_come_from_env(compose):
    srv = compose["services"]
    t = srv["acc-temporal"]
    assert t["container_name"].startswith("${ACC_TEMPORAL_CONTAINER:?")
    assert t["ports"] == ["${ACC_TEMPORAL_HOST:?}:${ACC_TEMPORAL_PORT:?}:7233"]
    assert srv["acc-db"]["container_name"].startswith("${ACC_DB_CONTAINER:?") and "ports" not in srv["acc-db"]
    assert srv["acc-db"]["volumes"][0].startswith("acc-pgdata:")
    assert t["healthcheck"]["test"]
    assert any("dynamicconfig" in v for v in t["volumes"]), "worker versioning flags (A6 canary) need the dynamic config"


def test_compose_creates_namespace_and_the_same_search_attributes_as_the_live_stack(compose):
    ns = " ".join(compose["services"]["acc-setup-ns"]["command"]) if isinstance(compose["services"]["acc-setup-ns"]["command"], list) \
        else compose["services"]["acc-setup-ns"]["command"]
    assert "operator namespace create" in ns or "namespace create" in ns
    for name in A.SEARCH_ATTRIBUTES:
        assert name in ns
    for svc in ("acc-schema", "acc-temporal", "acc-setup-ns"):
        assert "depends_on" in compose["services"][svc]
