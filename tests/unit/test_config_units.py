"""Unit: the ONE config loader (Ali's standing rule): defaults, file, env overrides and validation in one place."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest, yaml
from orchestrator import config as C


def write(tmp_path, doc):
    p = tmp_path / "o.yaml"; p.write_text(yaml.safe_dump(doc)); return p


def test_repo_default_file_loads_and_den_is_the_only_enabled_repo():
    c = C.load()
    assert [r["slug"] for r in c["repos"] if r["enabled"]] == ["den"]
    assert len(c["repos"]) >= 3 and all(r["queue"] == f"chief-{r['slug']}" for r in c["repos"])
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
    c = C.load(path=write(tmp_path, {"repos": [{"slug": "zz", "repo": "o/zz", "enabled": True}]}), env={})
    r = C.repo(c, "zz")
    assert r["queue"] == "chief-zz" and r["features"] == {} and r["test_runner"] == "manifest"
    assert c["limiter"]["slots_max"] == 2 and c["auth"]["mode"] == "local"
    with pytest.raises(C.ConfigError, match="unknown repo"):
        C.repo(c, "nope")
