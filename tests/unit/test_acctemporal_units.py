"""Unit: the acceptance Temporal (own container, own compose project, own port). Everything docker is faked: a unit
test must never start or restart a real container, least of all the live chief-orch-temporal."""
import pathlib, subprocess, sys, threading
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import acctemporal as A, config as C

CFG = C.load(env={})
T = C.acceptance_temporal(CFG)
LIVE = "chief-orch-temporal"


class Docker:
    """Records every command; answers `docker inspect` with the compose-project label it was told the container has."""
    def __init__(self, labels=None, rc=0):
        self.calls, self.labels, self.rc = [], labels or {}, rc

    def __call__(self, args, **kw):
        self.calls.append(list(args))
        if args[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(args, 0 if args[-1] in self.labels else 1, self.labels.get(args[-1], "") + "\n", "")
        return subprocess.CompletedProcess(args, self.rc, "", "boom" if self.rc else "")

    def mutating(self):
        return [c for c in self.calls if c[:2] != ["docker", "inspect"]]


def test_compose_env_comes_from_the_loader_only():
    e = A.compose_env(CFG)
    assert e["ACC_TEMPORAL_PORT"] == str(T["port"]) and e["ACC_TEMPORAL_HOST"] == T["host"]
    assert e["ACC_TEMPORAL_CONTAINER"] == T["container"] and e["ACC_DB_CONTAINER"] == T["db_container"]
    assert e["ACC_NAMESPACE"] == T["namespace"] and e["ACC_DYNAMICCONFIG_DIR"].endswith("config/dynamicconfig")


def test_compose_command_names_the_acceptance_project_and_file_never_the_live_one():
    cmd = A.compose_cmd(CFG, "up", "-d")
    assert cmd[:2] == ["docker", "compose"] and cmd[cmd.index("-p") + 1] == T["project"] != "chief-orch"
    assert cmd[cmd.index("-f") + 1] == T["compose_file"] and cmd[-2:] == ["up", "-d"]


def test_restart_targets_only_the_acceptance_container():
    d = Docker(labels={T["container"]: T["project"]})
    A.restart(CFG, run=d, ready=lambda c: True, sleep=lambda s: None)
    assert d.mutating() == [["docker", "restart", T["container"]]]


@pytest.mark.parametrize("name,label", [(LIVE, "chief-orch"), (T["container"], "chief-orch"), (T["container"], ""), (LIVE, T["project"])],
                         ids=["live-container", "acceptance-name-but-live-project", "acceptance-name-unlabelled", "live-container-with-forged-label"])
def test_restart_refuses_the_live_container_or_anything_not_labelled_acceptance(name, label):
    cfg = {**CFG, "acceptance": {**CFG["acceptance"], "temporal": {**CFG["acceptance"]["temporal"]}}}
    cfg["acceptance"]["temporal"]["container"] = name              # bypass the loader on purpose: defence in depth
    d = Docker(labels={name: label})
    with pytest.raises(A.RefusedToTouch):
        A.restart(cfg, run=d, ready=lambda c: True, sleep=lambda s: None)
    assert d.mutating() == []


def test_restart_fails_loudly_when_docker_fails_and_waits_for_readiness():
    d = Docker(labels={T["container"]: T["project"]}, rc=1)
    with pytest.raises(A.AcceptanceTemporalError, match="docker restart"):
        A.restart(CFG, run=d, ready=lambda c: True, sleep=lambda s: None)
    d = Docker(labels={T["container"]: T["project"]})
    seen = iter([False, False, True])
    A.restart(CFG, run=d, ready=lambda c: next(seen), sleep=lambda s: None)       # polled until ready


def test_restart_times_out_if_the_server_never_comes_back():
    d = Docker(labels={T["container"]: T["project"]})
    t = iter(range(0, 10000, 50))
    with pytest.raises(A.AcceptanceTemporalError, match="not ready"):
        A.restart(CFG, run=d, ready=lambda c: False, sleep=lambda s: None, clock=lambda: next(t))


def test_ensure_does_nothing_when_already_ready():
    d = Docker()
    assert A.ensure(CFG, run=d, ready=lambda c: True, guard=lambda: {"ok": True}, sleep=lambda s: None) is False
    assert d.calls == []


def test_ensure_starts_the_acceptance_project_waits_for_the_guard_and_for_readiness():
    d = Docker()
    guards = iter([{"ok": False}, {"ok": True}])
    ready = iter([False, False, True])
    assert A.ensure(CFG, run=d, ready=lambda c: next(ready), guard=lambda: next(guards), sleep=lambda s: None) is True
    assert d.calls == [A.compose_cmd(CFG, "up", "-d")]


def test_ensure_gives_up_when_the_guard_never_allows_and_never_runs_docker():
    d = Docker()
    t = iter(range(0, 100000, 100))
    with pytest.raises(A.AcceptanceTemporalError, match="mac_guard"):
        A.ensure(CFG, run=d, ready=lambda c: False, guard=lambda: {"ok": False}, sleep=lambda s: None, clock=lambda: next(t))
    assert d.calls == []


def test_ensure_reports_compose_failure_and_readiness_timeout():
    with pytest.raises(A.AcceptanceTemporalError, match="compose up"):
        A.ensure(CFG, run=Docker(rc=1), ready=lambda c: False, guard=lambda: {"ok": True}, sleep=lambda s: None)
    t = iter(range(0, 100000, 100))
    with pytest.raises(A.AcceptanceTemporalError, match="not ready"):
        A.ensure(CFG, run=Docker(), ready=lambda c: False, guard=lambda: {"ok": True}, sleep=lambda s: None, clock=lambda: next(t))


def test_down_only_touches_the_acceptance_project():
    d = Docker()
    A.down(CFG, run=d)
    assert d.calls == [A.compose_cmd(CFG, "down")] and "-v" not in d.calls[0]       # the volume is kept


def test_session_lock_serialises_two_holders(tmp_path):
    cfg = {**CFG, "acceptance": {**CFG["acceptance"], "temporal": {**CFG["acceptance"]["temporal"], "lock_file": str(tmp_path / "l.lock")}}}
    order = []
    with A.session_lock(cfg, wait_s=5, poll_s=0.01):
        def other():
            with A.session_lock(cfg, wait_s=5, poll_s=0.01):
                order.append("other")
        th = threading.Thread(target=other); th.start()
        order.append("first"); th.join(0.1)
        assert order == ["first"]                                                      # second is still waiting
    th.join(5)
    assert order == ["first", "other"]


def test_session_lock_times_out_loudly(tmp_path):
    cfg = {**CFG, "acceptance": {**CFG["acceptance"], "temporal": {**CFG["acceptance"]["temporal"], "lock_file": str(tmp_path / "l.lock")}}}
    errs = []

    def other():
        try:
            with A.session_lock(cfg, wait_s=0.05, poll_s=0.01):
                pass
        except A.AcceptanceTemporalError as e:
            errs.append(str(e))
    with A.session_lock(cfg, wait_s=5, poll_s=0.01):
        th = threading.Thread(target=other); th.start(); th.join(5)
    assert len(errs) == 1 and "lock" in errs[0]


def test_search_attributes_match_the_live_compose_file():
    live = (pathlib.Path(C.ROOT) / "compose.yml").read_text()
    for name in A.SEARCH_ATTRIBUTES:
        assert name in live, f"{name} registered by the acceptance server but not by the live one"
    assert set(A.SEARCH_ATTRIBUTES) == {"Chief", "CardKey", "Mvp", "CardState", "KpiStatus", "SecurityStatus", "Program",
                                        "Coverage", "Violations", "CveHighCritical", "StallNudges"}


def test_cli_prints_env_and_status_and_dispatches(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(A, "ensure", lambda c=None, **k: called.append("ensure") or True)
    monkeypatch.setattr(A, "down", lambda c=None, **k: called.append("down"))
    monkeypatch.setattr(A, "restart", lambda c=None, **k: called.append("restart"))
    assert A.main(["env"]) == 0 and f"ACC_TEMPORAL_PORT={T['port']}" in capsys.readouterr().out
    assert A.main(["target"]) == 0 and T["target"] in capsys.readouterr().out
    for cmd in ("up", "down", "restart"):
        assert A.main([cmd]) == 0
    assert called == ["ensure", "down", "restart"]
    assert A.main(["bogus"]) == 2


def test_session_lock_is_reentrant_inside_one_process(tmp_path):
    cfg = {**CFG, "acceptance": {**CFG["acceptance"], "temporal": {**CFG["acceptance"]["temporal"], "lock_file": str(tmp_path / "l.lock")}}}
    with A.session_lock(cfg, wait_s=1, poll_s=0.01):
        with A.session_lock(cfg, wait_s=0.05, poll_s=0.01):                              # same process: must not deadlock
            pass
    with A.session_lock(cfg, wait_s=0.05, poll_s=0.01):                                  # and it was released at the end
        pass


def test_guard_ok_parses_mac_guard_json_and_falls_back_to_exit_status(tmp_path):
    g = tmp_path / "g.sh"
    g.write_text('#!/bin/sh\necho "noise"\necho \'{"ok":false,"reason":"busy"}\'\n'); g.chmod(0o755)
    cfg = {**CFG, "paths": {**CFG["paths"], "mac_guard": str(g)}}
    assert A._guard_ok(cfg) == {"ok": False, "reason": "busy"}
    g.write_text("#!/bin/sh\necho not-json\n"); assert A._guard_ok(cfg) == {"ok": True}
    g.write_text("#!/bin/sh\nexit 75\n"); assert A._guard_ok(cfg) == {"ok": False}


def test_is_ready_is_false_when_nothing_listens():
    cfg = C.load(env={"CHIEF_ACC_TEMPORAL_PORT": "59999"})            # no server there
    assert A.is_ready(cfg) is False
