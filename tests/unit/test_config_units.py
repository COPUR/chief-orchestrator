"""Unit: the ONE config loader (the owner's standing rule): defaults, file, env overrides and validation in one place."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest, yaml
from orchestrator import config as C


def write(tmp_path, doc):
    p = tmp_path / "o.yaml"; p.write_text(yaml.safe_dump(doc)); return p


def test_repo_default_file_loads_and_den_is_the_only_enabled_repo():
    # Superseded by the owner's 17 Dec 2026 ORCH-50 approval: all 7 chiefs are enabled in config; only DEN is live.
    c = C.load()
    additional = {
        "loanpayment-poc": "chief-lend",
        "smartdock": "chief-plt",
        "redbank-agentive-enterprise-architecture": "chief-plt",
        "ev-pnc-infra-modules": "chief-plt",
            "agentive-architecture-fw-v3": "chief-plt",
        "ev-pnc-consent-registry": "chief-con",
        "ev-pnc-consent-contracts": "chief-con",
        "ev-pnc-consent-testkit": "chief-con",
        "ev-pnc-consent-infra": "chief-con",
        "ev-pnc-consent-docs": "chief-con",
        "ev-pnc-invoicing": "chief-con",
        "ev-pnc-planner": "chief-con",
        "ev-pnc-payments": "chief-con",
        "ev-pnc-ocpi-emsp": "chief-con",
        "ev-pnc-hub-gateway": "chief-con",
        "ev-pnc-hub-contracts": "chief-con",
        "ev-pnc-telemetry": "chief-con",
        "ev-pnc-pilot-analytics": "chief-con",
        "ev-pnc-docs": "chief-plt",
        "ev-pnc-infra": "chief-con",
        "ev-pnc-ocpi-model": "chief-con",
        "ev-pnc-simulator": "chief-con",
        "ev-pnc-loyalty": "chief-con",
        "ev-pnc-contracts": "chief-con",
    }
    assert [r["slug"] for r in c["repos"] if r["enabled"]] == ["den", *additional, "con", "opf", "msf", "lend", "cbdc", "plt"]
    assert C.live_families(c) == {"DEN"}
    assert len(c["repos"]) >= 3 and all(r["queue"] == additional.get(r["slug"], f"chief-{r['slug']}") for r in c["repos"])
    den = C.repo(c, "den")
    assert den["repo"] == "COPUR/daily-ev-news-agent" and den["mirror"].endswith("var/mirrors/den")
    assert "DEN-S2" in den["features"] and den["features"]["DEN-S2"]["probe"]["functions"]
    assert c["web"]["host"] == "127.0.0.1" and 1024 <= c["web"]["port"] <= 65535
    assert c["temporal"]["namespace"] == "agentops"


def test_env_overrides_are_applied_in_the_loader(tmp_path):
    env = {"CHIEF_ORCH_TARGET": "10.0.0.1:7233", "CHIEF_ORCH_NAMESPACE": "x", "CHIEF_WEB_PORT": "9001",
           "CHIEF_RELEASE_STORE": "file", "CHIEF_RELEASE_FILE_DIR": str(tmp_path), "CHIEF_QUEUE": "q1",
           "CHIEF_BUILD_ID": "v9", "CHIEF_CANARY_FAIL": "1", "CHIEF_RELEASE_SCHEMA": "chief_release_t1",
           "CHIEF_RELEASE_VAR_DIR": str(tmp_path / "rv")}
    c = C.load(env=env)
    assert c["temporal"] == {"target": "10.0.0.1:7233", "namespace": "x"}
    assert c["web"]["port"] == 9001 and c["release"]["store"] == "file" and c["release"]["file_dir"] == str(tmp_path)
    assert c["worker"]["queue"] == "q1" and c["canary"] == {"build_id": "v9", "fail": True}
    assert c["release"]["schema"] == "chief_release_t1"
    assert c["release"]["packages_dir"] == str(tmp_path / "rv" / "packages") and c["release"]["plans_dir"] == str(tmp_path / "rv" / "plans")


def test_worker_queue_defaults_to_first_enabled_repo():
    assert C.load(env={})["worker"]["queue"] == "chief-den"


@pytest.mark.parametrize("patch,msg", [
    ({"web": {"host": "0.0.0.0"}}, "loopback"),
    ({"web": {"port": 80}}, "port"),
    ({"auth": {"mode": "basic"}}, "auth.mode"),
    ({"limiter": {"slots_max": 1, "slots_under_pressure": 2}}, "slots"),
    ({"release": {"store": "s3"}}, "release.store"),
    ({"release": {"schema": "bad-name;drop"}}, "schema"),
    ({"repos": [{"slug": "a", "repo": "o/a"}, {"slug": "a", "repo": "o/b"}]}, "duplicate"),
    ({"repos": [{"slug": "", "repo": "o/a"}]}, "slug"),
])
def test_validation_rejects_bad_config(tmp_path, patch, msg):
    with pytest.raises(C.ConfigError, match=msg):
        C.load(path=write(tmp_path, patch), env={})


def test_bad_env_port_is_rejected():
    with pytest.raises(C.ConfigError, match="CHIEF_WEB_PORT"):
        C.load(env={"CHIEF_WEB_PORT": "abc"})


def test_cached_cfg_and_reload(monkeypatch):
    a = C.cfg(); assert C.cfg() is a
    b = C.cfg(reload=True); assert b is not a and b["repos"] == a["repos"]


def test_minimal_file_gets_defaults(tmp_path):
    c = C.load(path=write(tmp_path, {"repos": [{"slug": "zz", "repo": "o/zz", "enabled": True, "test_runner": "manifest"}]}), env={})
    r = C.repo(c, "zz")
    assert r["queue"] == "chief-zz" and r["features"] == {} and r["test_runner"] == "manifest"
    assert c["limiter"]["slots_max"] == 2 and c["auth"]["mode"] == "local"
    with pytest.raises(C.ConfigError, match="unknown repo"):
        C.repo(c, "nope")


# ---- 9 Dec 2026: export, command runner and limiter-wait settings live in the one loader
def test_new_settings_have_defaults_and_resolve(tmp_path):
    c = C.load(env={})
    assert c["release"]["export_file"] == ".release/events.jsonl" and c["release"]["export_dir"].endswith("var/export")
    assert c["limiter"]["wait_s"] >= 60 and c["limiter"]["poll_s"] >= 1
    den = C.repo(c, "den")
    assert den["test_runner"] == "command" and den["test_command"][0] == "npm" and den["results_format"] == "cucumber-json"
    assert den["test_cwd"] == "nodejs" and den["test_timeout_s"] >= 600


def test_runner_validation(tmp_path):
    base = {"repos": [{"slug": "a", "repo": "o/a", "enabled": True}]}
    with pytest.raises(C.ConfigError, match="test_command"):
        C.load(path=write(tmp_path, base), env={})                              # default runner is command, needs a command
    ok = {"repos": [{"slug": "a", "repo": "o/a", "enabled": True, "test_runner": "manifest"}]}
    assert C.load(path=write(tmp_path, ok), env={})["repos"][0]["test_runner"] == "manifest"
    with pytest.raises(C.ConfigError, match="test_runner"):
        C.load(path=write(tmp_path, {"repos": [{"slug": "a", "repo": "o/a", "test_runner": "magic"}]}), env={})
    with pytest.raises(C.ConfigError, match="results_format"):
        C.load(path=write(tmp_path, {"repos": [{"slug": "a", "repo": "o/a", "test_command": ["x"], "results_format": "xml2"}]}), env={})
    disabled = {"repos": [{"slug": "a", "repo": "o/a"}]}                         # disabled repos need no command yet
    assert C.load(path=write(tmp_path, disabled), env={})["repos"][0]["enabled"] is False


@pytest.mark.parametrize("f", ["../x.jsonl", "/abs/x.jsonl"])
def test_export_file_must_be_relative(tmp_path, f):
    with pytest.raises(C.ConfigError, match="export_file"):
        C.load(path=write(tmp_path, {"release": {"export_file": f}}), env={})


def test_acceptance_queue_defaults_to_dedicated_queue_per_process(tmp_path):
    c = C.load(env={})
    assert C.acceptance_queue(c, pid=4242) == "chief-acceptance-4242"
    assert C.acceptance_queue(c, pid=4242) not in C.live_queues(c)


def test_acceptance_queue_env_override_and_refusal_of_live_queues():
    c = C.load(env={"CHIEF_ACCEPTANCE_QUEUE": "chief-acceptance-custom"})
    assert C.acceptance_queue(c) == "chief-acceptance-custom"
    for live in ("chief-den", "security-cve", "release", "chief-den-canary"):
        c = C.load(env={"CHIEF_ACCEPTANCE_QUEUE": live})
        with pytest.raises(C.ConfigError, match="live queue"):
            C.acceptance_queue(c)


def test_live_queues_cover_repo_queues_and_known_launchd_queues():
    c = C.load(env={})
    live = C.live_queues(c)
    assert {"chief-den", "security-cve", "release"} <= live and {r["queue"] for r in c["repos"]} <= live


# ---- acceptance Temporal: its own container on its own port; never the live endpoint (the owner, 9 Dec 2026 11:16) ----
def _live_port(c):
    return int(c["temporal"]["target"].rsplit(":", 1)[1])


def test_acceptance_temporal_defaults_resolve_to_a_target_that_is_not_the_live_endpoint():
    c = C.load(env={})
    t = C.acceptance_temporal(c)
    assert t["host"] == "127.0.0.1" and t["target"] == f"127.0.0.1:{t['port']}"
    assert t["port"] != _live_port(c) and t["target"] != c["temporal"]["target"]
    assert t["container"] != "chief-orch-temporal" and t["project"] != "chief-orch"
    assert t["namespace"] == c["temporal"]["namespace"]
    assert t["compose_file"].endswith("compose.acceptance.yml") and t["lock_file"].startswith("/")


@pytest.mark.parametrize("env", [
    {"CHIEF_ACC_TEMPORAL_PORT": "7233"},                                     # the live port
    {"CHIEF_ACC_TEMPORAL_CONTAINER": "chief-orch-temporal"},                 # the live container
    {"CHIEF_ACC_TEMPORAL_CONTAINER": "chief-orch-temporal-ui"},              # a live sibling
    {"CHIEF_ACC_TEMPORAL_PROJECT": "chief-orch"},                            # the live compose project
    {"CHIEF_ACC_TEMPORAL_HOST": "0.0.0.0"},                                  # not loopback
    {"CHIEF_ACC_TEMPORAL_PORT": "80"},                                       # privileged
    {"CHIEF_ACC_TEMPORAL_PORT": "abc"},                                      # not a number
    {"CHIEF_ORCH_TARGET": "127.0.0.1:7243"},                                 # live target moved onto the acceptance port
    {"CHIEF_ACC_TEMPORAL_PROJECT": "Bad Name!"},
], ids=["live-port", "live-container", "live-ui-container", "live-project", "non-loopback", "privileged-port", "not-a-number",
        "live-target-on-acc-port", "unsafe-project-name"])
def test_loader_rejects_live_or_unsafe_acceptance_temporal_settings(env):
    with pytest.raises(C.ConfigError):
        C.load(env=env)


def test_acceptance_temporal_env_overrides_and_yaml_are_honoured(tmp_path):
    env = {"CHIEF_ACC_TEMPORAL_PORT": "7300", "CHIEF_ACC_TEMPORAL_CONTAINER": "x-acc", "CHIEF_ACC_TEMPORAL_PROJECT": "x-proj"}
    t = C.acceptance_temporal(C.load(env=env))
    assert (t["port"], t["container"], t["project"], t["target"]) == (7300, "x-acc", "x-proj", "127.0.0.1:7300")
    p = write(tmp_path, {"acceptance": {"temporal": {"port": 7301}}})
    assert C.acceptance_temporal(C.load(path=p, env={}))["port"] == 7301


def test_acceptance_temporal_db_container_is_derived_and_never_a_live_container():
    t = C.acceptance_temporal(C.load(env={"CHIEF_ACC_TEMPORAL_CONTAINER": "abc"}))
    assert t["db_container"] == "abc-db"
    with pytest.raises(C.ConfigError):
        C.load(env={"CHIEF_ACC_TEMPORAL_CONTAINER": "chief-orch-temporal-ui"})


def test_acceptance_worker_mode_accepts_only_the_acceptance_target_as_its_temporal_target():
    t = C.acceptance_temporal(C.load(env={}))
    ok = C.load(env={"CHIEF_ACCEPTANCE_WORKER": "1", "CHIEF_ORCH_TARGET": t["target"]})
    assert ok["temporal"]["target"] == t["target"]
    for bad in ("127.0.0.1:" + str(_live_port(C.load(env={}))), "10.0.0.5:7243", "localhost:7243"):
        with pytest.raises(C.ConfigError, match="acceptance worker"):
            C.load(env={"CHIEF_ACCEPTANCE_WORKER": "1", "CHIEF_ORCH_TARGET": bad})
    with pytest.raises(C.ConfigError, match="acceptance worker"):
        C.load(env={"CHIEF_ACCEPTANCE_WORKER": "1"})                    # default (live) target in worker mode: refused
