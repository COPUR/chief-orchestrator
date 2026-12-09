"""Integration (real docker + real Temporal): the acceptance Temporal comes up in its own compose project on its own
port, serves namespace/search attributes, survives its own restart with the run intact, and the LIVE chief-orch-temporal
is provably untouched (same StartedAt, no restart) while all of that happens. Ali, 9 Dec 2026 11:16 Dubai."""
import asyncio, json, os, pathlib, subprocess, sys, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import acctemporal as A, config as C

CFG = C.load(env={})
T = C.acceptance_temporal(CFG)
LIVE = "chief-orch" + "-temporal"


def inspect(name, fmt):
    r = subprocess.run(["docker", "inspect", "-f", fmt, name], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


@pytest.fixture(scope="module")
def acc():
    with A.session_lock(CFG):
        started = A.ensure(CFG)
        yield started
        if started:
            A.down(CFG)                  # only the project this module itself started; the volume is kept


def test_compose_file_is_valid_for_the_configured_names(acc):
    r = subprocess.run(A.compose_cmd(CFG, "config", "-q"), capture_output=True, text=True, env={**os.environ, **A.compose_env(CFG)})
    assert r.returncode == 0, r.stderr[-400:]


def test_acceptance_server_is_separate_loopback_only_and_has_its_own_volume(acc):
    assert inspect(T["container"], "{{.State.Running}}") == "true"
    assert inspect(T["container"], '{{index .Config.Labels "com.docker.compose.project"}}') == T["project"]
    ports = json.loads(inspect(T["container"], "{{json .NetworkSettings.Ports}}"))["7233/tcp"]
    assert [(p["HostIp"], p["HostPort"]) for p in ports] == [(T["host"], str(T["port"]))]
    mounts = inspect(T["db_container"], "{{range .Mounts}}{{.Name}} {{end}}")
    assert T["project"] in mounts and T["project"] != "chief-orch"
    assert inspect(LIVE, '{{index .Config.Labels "com.docker.compose.project"}}') == "chief-orch"


def test_namespace_and_search_attributes_exist_on_the_acceptance_server(acc):
    assert A.is_ready(CFG)


def test_a_run_survives_an_acceptance_restart_and_the_live_temporal_is_untouched(acc):
    live_before = inspect(LIVE, "{{.State.StartedAt}} {{.RestartCount}} {{.State.Pid}}")
    acc_started_before = inspect(T["container"], "{{.State.StartedAt}}")

    async def start():
        c = await A.connect(CFG)
        h = await c.start_workflow("NoSuchWorkflow", id=f"acc-it-{uuid.uuid4().hex[:6]}", task_queue=f"acc-it-{uuid.uuid4().hex[:6]}")
        return h.id, h.result_run_id

    async def describe(wid):
        c = await A.connect(CFG)
        return (await c.get_workflow_handle(wid).describe()).run_id

    wid, run_id = asyncio.run(start())
    A.restart(CFG)
    assert inspect(T["container"], "{{.State.StartedAt}}") != acc_started_before          # the acceptance server really restarted
    assert asyncio.run(describe(wid)) == run_id                                           # same run, persisted in its own DB
    assert inspect(LIVE, "{{.State.StartedAt}} {{.RestartCount}} {{.State.Pid}}") == live_before   # live: untouched
