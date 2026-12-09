"""Intake config in the single loader: safe defaults (every external adapter off, dry run on), strict validation and the
intake queue guard (never chief-*, security-cve, release, janitor or a live queue)."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator import config as C


def test_defaults_are_safe():
    c = C.load(env={})
    i = c["intake"]
    assert i["queue"] == "intake" and i["dry_run"] is True and i["handoff"]["mode"] == "record"
    assert not any(i["sources"][s]["enabled"] for s in ("kaneo", "jira", "figma"))
    assert i["sources"]["chat"]["enabled"] and i["sources"]["mcp"]["enabled"]
    assert not any(i["sinks"][s]["enabled"] for s in ("jira-status", "figma-status", "report-kaneo", "report-jira", "report-figma", "report-email-draft"))
    assert i["chat"]["refiner"] == "template" and i["chat"]["ollama"]["enabled"] is False
    assert i["http"]["host"] == "127.0.0.1"
    r = C.reports(c)
    assert r["dir"].endswith("var/reports") and set(r["audience_roles"]) == set(C.AUDIENCES)


def test_env_overrides():
    c = C.load(env={"CHIEF_INTAKE_QUEUE": "intake-x", "CHIEF_INTAKE_HTTP_PORT": "9001", "CHIEF_INTAKE_STORE_DIR": "/tmp/i", "CHIEF_REPORTS_DIR": "/tmp/r"})
    assert (c["intake"]["queue"], c["intake"]["http"]["port"], C.intake(c)["store_dir"], C.reports(c)["dir"]) == ("intake-x", 9001, "/tmp/i", "/tmp/r")


@pytest.mark.parametrize("q", ["chief-den", "chief-intake", "security-cve", "release", "janitor", "Bad Queue", ""])
def test_intake_queue_guard_refuses_forbidden_queues(q):
    with pytest.raises(C.ConfigError):
        C.check_intake_queue(q)


def test_queue_guard_refuses_live_queues_and_env(tmp_path):
    c = F.make_cfg(tmp_path, {"acceptance": {"live_queues": ["chief-den", "security-cve", "release", "chief-den-canary", "intake-live"]}})
    with pytest.raises(C.ConfigError, match="live"):
        C.check_intake_queue("intake-live", c)
    with pytest.raises(C.ConfigError):
        C.load(env={"CHIEF_INTAKE_QUEUE": "janitor"})
    assert C.check_intake_queue("intake-it-1234", c) == "intake-it-1234"


@pytest.mark.parametrize("over,msg", [
    ({"intake": {"dry_run": "no"}}, "dry_run"), ({"intake": {"handoff": {"mode": "send"}}}, "handoff"),
    ({"intake": {"http": {"host": "0.0.0.0"}}}, "loopback"), ({"intake": {"http": {"port": 80}}}, "port"),
    ({"intake": {"http": {"port": 8765}}}, "differ"), ({"intake": {"http": {"max_body": 10}}}, "max_body"),
    ({"intake": {"http_client": {"max_retries": 99}}}, "max_retries"), ({"intake": {"http_client": {"backoff_base_s": 0}}}, "backoff"),
    ({"intake": {"plugins": {"modules": "x"}}}, "modules"), ({"intake": {"families": {"bad": {}}}}, "families"),
    ({"intake": {"sources": {"x y": {"enabled": True, "adapter": "x"}}}}, "bad name"),
    ({"intake": {"sources": {"jira": {"enabled": "yes"}}}}, "enabled"), ({"intake": {"sinks": {"s": {"enabled": True, "adapter": "Bad!", "kind": "status"}}}}, "adapter"),
    ({"intake": {"sinks": {"s": {"enabled": True, "adapter": "file", "kind": "log"}}}}, "kind"),
    ({"intake": {"sinks": {"s": {"enabled": True, "adapter": "file", "kind": "report", "audiences": ["ceo"]}}}}, "audience"),
    ({"intake": {"sinks": {"s": {"enabled": True, "adapter": "file", "kind": "report", "audiences": []}}}}, "at least one"),
    ({"intake": {"sources": {"jira": {"enabled": True, "auth": "password"}}}}, "auth"),
    ({"intake": {"sources": {"jira": {"enabled": True, "site": "https://evil.example.com"}}}}, "site"),
    ({"intake": {"sources": {"jira": {"enabled": True, "site": "https://a.atlassian.net", "auth": "oauth"}}}}, "cloud_id"),
    ({"intake": {"sources": {"jira": {"enabled": True, "site": "https://a.atlassian.net"}}}}, "jql or project_keys"),
    ({"intake": {"sources": {"jira": {"enabled": True, "site": "https://a.atlassian.net", "project_keys": ["bad-key"]}}}}, "project_keys"),
    ({"intake": {"sources": {"jira": {"enabled": True, "site": "https://a.atlassian.net", "project_keys": ["PAY"], "poll_interval_s": 5}}}}, "poll_interval"),
    ({"intake": {"sources": {"jira": {"enabled": True, "site": "https://a.atlassian.net", "project_keys": ["PAY"], "max_results": 1000}}}}, "max_results"),
    ({"intake": {"sources": {"figma": {"enabled": True, "auth": "cookie"}}}}, "auth"),
    ({"intake": {"sources": {"figma": {"enabled": True}}}}, "file_keys or team_id"),
    ({"intake": {"sources": {"figma": {"enabled": True, "file_keys": ["../x"]}}}}, "file_keys"),
    ({"intake": {"sources": {"figma": {"enabled": True, "file_keys": ["AbCdEfGhIj0123"], "command_tag": "chief"}}}}, "command_tag"),
    ({"intake": {"sources": {"figma": {"enabled": True, "file_keys": ["AbCdEfGhIj0123"], "poll_interval_s": 1}}}}, "poll_interval"),
    ({"intake": {"sources": {"figma": {"enabled": True, "file_keys": ["AbCdEfGhIj0123"], "file_depth": 9}}}}, "file_depth"),
    ({"intake": {"sources": {"kaneo": {"enabled": True, "projects": []}}}}, "projects"),
    ({"intake": {"sources": {"kaneo": {"enabled": True, "projects": ["DEN"], "pg_container": "Bad Name"}}}}, "pg_container"),
    ({"intake": {"chat": {"refiner": "gpt"}}}, "refiner"), ({"intake": {"chat": {"refiner": "ollama"}}}, "ollama.enabled"),
    ({"intake": {"chat": {"ollama": {"url": "https://api.example.com"}}}}, "loopback"),
    ({"intake": {"mcp": {"http_path": "mcp"}}}, "http_path"), ({"intake": {"mcp": {"stdio_token_env": "lower"}}}, "stdio_token_env"),
    ({"reports": {"audience_roles": {"ceo_weekly": "x"}}}, "audience_roles"), ({"reports": {"windows_days": {"engineering_daily": 0}}}, "windows_days"),
])
def test_validation_rejects_bad_intake_config(tmp_path, over, msg):
    with pytest.raises(C.ConfigError, match=msg):
        F.make_cfg(tmp_path, over)


def test_intake_resolves_families_from_repos_and_overrides(tmp_path):
    c = F.make_cfg(tmp_path, {"intake": {"families": {"DEN": {"kaneo_project": "den-board"}, "NEW": {"chief": "NEW"}}}})
    f = C.intake(c)["families"]
    assert f["DEN"]["kaneo_project"] == "den-board" and f["DEN"]["repo"] == "COPUR/daily-ev-news-agent"
    assert f["NEW"] == {"chief": "NEW", "kaneo_project": "NEW", "repo": None, "slug": "new"}


def test_env_secret_is_the_only_env_reader():
    assert C.env_secret("X_A", {"X_A": "v"}) == "v" and C.env_secret("X_B", {}) is None


def test_container_bind_only_when_in_container(tmp_path):
    """0.0.0.0 is accepted only inside the intake container (its own netns; compose publishes on host 127.0.0.1)."""
    c = F.make_cfg(tmp_path, env={"CHIEF_INTAKE_IN_CONTAINER": "1"})
    assert c["intake"]["http"]["host"] == "0.0.0.0" and c["intake"]["http"]["in_container"] is True
    assert F.make_cfg(tmp_path, env={"CHIEF_INTAKE_IN_CONTAINER": "0"})["intake"]["http"]["host"] == "127.0.0.1"
    with pytest.raises(C.ConfigError, match="loopback"):
        F.make_cfg(tmp_path, {"intake": {"http": {"host": "10.0.0.5", "in_container": True}}})
