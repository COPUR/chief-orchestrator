"""The ONE configuration loader (Ali's standing rule): defaults, the YAML file, CHIEF_* env overrides and validation
all live here. Every other module reads configuration through `cfg()` / `load()` only."""
from __future__ import annotations
import copy, os, pathlib, re
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_FILE = ROOT / "config/orchestrator.yaml"


class ConfigError(ValueError):
    pass


DEFAULTS = {
    "temporal": {"target": "127.0.0.1:7233", "namespace": "agentops"},
    "paths": {"mac_guard": "~/grok-handover/tools/mac_guard.sh", "gui_lock": "~/grok-handover/locks/gui.lock",
              "pqc_probe": "~/grok-handover/security/pqc/pqc_probe.sh", "var_dir": "var"},
    "limiter": {"slots_max": 2, "slots_under_pressure": 1, "swap_pressure_mb": 12000, "stale_seconds": 900,
                "lock_dir": "var/locks/heavy", "wait_s": 3600, "poll_s": 15},
    "release": {"store": "pg", "pg_container": "agent-squads-postgres-1", "pg_db": "temporal", "pg_user": "temporal_orch",
                "schema": "chief_release", "file_dir": "var/events", "var_dir": "var/release", "backfill": {},
                "export_file": ".release/events.jsonl", "export_dir": "var/export"},
    "web": {"host": "127.0.0.1", "port": 8765, "session_ttl_s": 28800},
    "auth": {"mode": "local", "keychain_service": "chief.orch.web-users",
             "oidc": {"issuer": "", "client_id": "", "redirect_uri": "", "role_claim": "realm_access.roles",
                      "role_map": {"release-manager": "release-manager", "viewer": "viewer"}}},
    "xp": {"verified_package": 40, "rejected_package": -20, "green_inherited_test": 5, "green_inherited_cap": 50,
           "clean_rollback": 30, "seed": {"as_of": None, "chiefs": {}}, "canvas_url": ""},
    "worker": {"queue": None},
    "canary": {"build_id": "unversioned", "fail": False},
    # Acceptance runs (Phase 0) get their own queue chief-acceptance-<pid>; the live queues are served by the launchd
    # workers (com.copur.chief-orch.*) and must never be used or disturbed by a test.
    "acceptance": {"queue_prefix": "chief-acceptance",
                   "live_queues": ["chief-den", "security-cve", "release", "chief-den-canary"],
                   "worker_start_wait_s": 5,
                   # The acceptance tests' OWN Temporal (compose.acceptance.yml): its own container, compose project, volume
                   # and loopback port. It may be restarted by A2; the live chief-orch-temporal must never be touched.
                   "live_containers": ["chief-orch-temporal", "chief-orch-temporal-ui", "chief-orch-temporal-schema",
                                       "chief-orch-temporal-setup-ns"],
                   "live_projects": ["chief-orch", "chief-orch-services"],
                   "temporal": {"host": "127.0.0.1", "port": 7243, "container": "chief-orch-acc-temporal",
                                "db_container": None, "project": "chief-orch-acc-temporal",
                                "compose_file": "compose.acceptance.yml", "startup_wait_s": 240,
                                "lock_file": "~/grok-handover/locks/acceptance-temporal.lock", "lock_wait_s": 3600}},
    "repos": [],
    # Assign-only Kaneo client (Ali approved 9 Dec 2026 10:31 Dubai): the orchestrator account may only set a card's
    # assignee to the owner the runner expects for the card's project. Operations allowlist + owner check are enforced
    # in src/orchestrator/kaneo_assign.py. No API key here: it is read at call time from the orchestrator MCP container.
    "kaneo": {
        "base_url": "http://127.0.0.1:5173",
        "container": "agent-squads-mcp-orchestrator-agent-1",
        "audit_file": "var/kaneo-assign/audit.jsonl",
        "allowed_operations": [
            {"method": "GET", "path": "/api/task/{taskId}"},
            {"method": "PUT", "path": "/api/task/assignee/{taskId}"},
        ],
        # Kaneo project id -> owner the headless runner expects (runner rejects a card whose assignee is not the agent).
        "expected_owners": {
            "sp4t2flqyxehy7sgv5xtxfq5": {"project": "CON", "user_id": "ZewDennGiK5beMB1YPtleNR3smBzdKSM", "agent": "consent-agent"},
            "vqlo5kfxx3hplrq3qg0jwous": {"project": "ELMS", "user_id": "BK0oh0bKnVOEVMMm7h4LB2mBLi5FXzrF", "agent": "elms-agent"},
            "jz60n9vjznpcmi3u0g63qngm": {"project": "PLT", "user_id": "Tq3D24XnERkORX6qhAVbgyasIDVzN4jq", "agent": "platform-agent"},
            "z0hc9rp9wi8l08j5nlhab18k": {"project": "OPF", "user_id": "H0rkmIlSdepK4GKcW4nTAqAxOcSVFhOh", "agent": "opf-agent"},
            "fdgk0wqrvruqk4e4dwetv1qp": {"project": "MSF", "user_id": "82rJFuduuzJL29jg0tJ1R4uR2PrXBQfK", "agent": "msf-agent"},
        },
    },
}
REPO_DEFAULTS = {"enabled": False, "keychain_service": None, "features": {}, "chief": None,
                 # Verification re-runs the inherited suite ("command", the default). "manifest" is only a fast pre-check
                 # of CI-recorded status and is labelled as such everywhere.
                 "test_runner": "command", "test_command": None, "test_prepare": None, "test_cwd": ".",
                 "test_timeout_s": 3600, "results_format": "lines", "test_env_passthrough": []}
RUNNERS = ("command", "manifest")
RESULT_FORMATS = ("lines", "junit", "cucumber-json")
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def _abs(p):
    q = pathlib.Path(os.path.expanduser(str(p)))
    return str(q if q.is_absolute() else ROOT / q)


def _int(env, key, cur):
    if key not in env:
        return cur
    try:
        return int(env[key])
    except ValueError:
        raise ConfigError(f"{key} must be an integer")


def _apply_env(c, env):
    t = c["temporal"]
    t["target"] = env.get("CHIEF_ORCH_TARGET", t["target"]); t["namespace"] = env.get("CHIEF_ORCH_NAMESPACE", t["namespace"])
    c["web"]["port"] = _int(env, "CHIEF_WEB_PORT", c["web"]["port"])
    r = c["release"]
    r["store"] = env.get("CHIEF_RELEASE_STORE", r["store"]); r["file_dir"] = env.get("CHIEF_RELEASE_FILE_DIR", r["file_dir"])
    r["schema"] = env.get("CHIEF_RELEASE_SCHEMA", r["schema"]); r["var_dir"] = env.get("CHIEF_RELEASE_VAR_DIR", r["var_dir"])
    if env.get("CHIEF_QUEUE"):
        c["worker"]["queue"] = env["CHIEF_QUEUE"]
    if env.get("CHIEF_ACCEPTANCE_QUEUE"):
        c["acceptance"]["queue"] = env["CHIEF_ACCEPTANCE_QUEUE"]
    at = c["acceptance"]["temporal"]
    at["host"] = env.get("CHIEF_ACC_TEMPORAL_HOST", at["host"]); at["port"] = _int(env, "CHIEF_ACC_TEMPORAL_PORT", at["port"])
    at["container"] = env.get("CHIEF_ACC_TEMPORAL_CONTAINER", at["container"])
    at["project"] = env.get("CHIEF_ACC_TEMPORAL_PROJECT", at["project"])
    c["acceptance"]["worker_mode"] = env.get("CHIEF_ACCEPTANCE_WORKER") == "1"      # set by accworker for the worker it spawns
    c["canary"] = {"build_id": env.get("CHIEF_BUILD_ID", c["canary"]["build_id"]),
                   "fail": env.get("CHIEF_CANARY_FAIL", "1" if c["canary"]["fail"] else "0") == "1"}


def _validate(c):
    w = c["web"]
    if w["host"] not in LOOPBACK:
        raise ConfigError("web.host must be a loopback address")
    if not isinstance(w["port"], int) or not 1024 <= w["port"] <= 65535:
        raise ConfigError("web.port must be 1024..65535")
    if c["auth"]["mode"] not in ("local", "oidc"):
        raise ConfigError("auth.mode must be local or oidc")
    lim = c["limiter"]
    if not (1 <= lim["slots_under_pressure"] <= lim["slots_max"]):
        raise ConfigError("limiter slots: need 1 <= slots_under_pressure <= slots_max")
    if c["release"]["store"] not in ("pg", "file"):
        raise ConfigError("release.store must be pg or file")
    if not SCHEMA_RE.match(c["release"]["schema"]):
        raise ConfigError("release.schema is not a safe identifier")
    ef = str(c["release"]["export_file"])
    if ef.startswith("/") or ".." in pathlib.PurePosixPath(ef).parts or not ef:
        raise ConfigError("release.export_file must be a relative path inside the repo")
    if c["limiter"]["wait_s"] < 0 or c["limiter"]["poll_s"] < 1:
        raise ConfigError("limiter.wait_s must be >= 0 and limiter.poll_s >= 1")
    _validate_acceptance_temporal(c)
    seen = set()
    for r in c["repos"]:
        if not r.get("slug") or not re.match(r"^[a-z0-9-]+$", r["slug"]):
            raise ConfigError("repo slug missing or invalid")
        if r["slug"] in seen:
            raise ConfigError(f"duplicate repo slug {r['slug']}")
        seen.add(r["slug"])
        if r["test_runner"] not in RUNNERS:
            raise ConfigError(f"repo {r['slug']}: test_runner must be one of {RUNNERS}")
        if r["results_format"] not in RESULT_FORMATS:
            raise ConfigError(f"repo {r['slug']}: results_format must be one of {RESULT_FORMATS}")
        if r["enabled"] and r["test_runner"] == "command" and not r["test_command"]:
            raise ConfigError(f"repo {r['slug']}: test_runner command needs test_command (or set test_runner: manifest for the pre-check only)")


def _validate_acceptance_temporal(c):
    """The acceptance Temporal must be provably NOT the live one: other port, other container, other compose project."""
    a = c["acceptance"]; t = a["temporal"]
    live_target = str(c["temporal"]["target"])
    live_port = live_target.rsplit(":", 1)[-1]
    if t["host"] not in LOOPBACK:
        raise ConfigError("acceptance.temporal.host must be a loopback address")
    if not isinstance(t["port"], int) or not 1024 <= t["port"] <= 65535:
        raise ConfigError("acceptance.temporal.port must be 1024..65535")
    if a.get("worker_mode"):
        # The acceptance worker's own process: its temporal.target IS the acceptance server and nothing else.
        if live_target != f"{t['host']}:{t['port']}" or live_target.endswith(":7233") or t["port"] == 7233:
            raise ConfigError(f"acceptance worker must connect to the acceptance Temporal {t['host']}:{t['port']}, not {live_target}")
    elif str(t["port"]) in (live_port, "7233") or f"{t['host']}:{t['port']}" == live_target:
        raise ConfigError(f"acceptance.temporal.port {t['port']} is the live Temporal endpoint ({live_target}); refusing")
    db = t.get("db_container") or f"{t['container']}-db"
    live_names = set(a["live_containers"])
    for what, name in (("container", t["container"]), ("db_container", db)):
        if not NAME_RE.match(str(name)):
            raise ConfigError(f"acceptance.temporal.{what} is not a safe container name")
        if name in live_names:
            raise ConfigError(f"acceptance.temporal.{what} {name!r} is a live container; refusing")
    if t["container"] == db:
        raise ConfigError("acceptance.temporal.container and db_container must differ")
    if not NAME_RE.match(str(t["project"])) or t["project"] in set(a["live_projects"]):
        raise ConfigError(f"acceptance.temporal.project {t['project']!r} is invalid or a live compose project")


def acceptance_temporal(c=None) -> dict:
    """Where the acceptance tests' own Temporal lives: host, port, target, container names, project, files."""
    c = c or cfg()
    t = dict(c["acceptance"]["temporal"])
    t["db_container"] = t.get("db_container") or f"{t['container']}-db"
    t["target"] = f"{t['host']}:{t['port']}"
    t["namespace"] = c["temporal"]["namespace"]
    t["compose_file"] = _abs(t["compose_file"]); t["lock_file"] = _abs(t["lock_file"])
    return t


def live_queues(c) -> set:
    """Queues owned by long-running workers: every configured repo queue plus the known launchd/canary queues."""
    return {r["queue"] for r in c["repos"] if r.get("queue")} | set(c["acceptance"]["live_queues"])


def acceptance_queue(c=None, pid=None) -> str:
    c = c or cfg()
    a = c["acceptance"]
    q = a.get("queue") or f"{a['queue_prefix']}-{os.getpid() if pid is None else pid}"
    if q in live_queues(c):
        raise ConfigError(f"acceptance queue {q!r} is a live queue served by the launchd workers; refusing to use it")
    return q


def load(path=None, env=None) -> dict:
    env = dict(os.environ) if env is None else env
    path = path or env.get("CHIEF_CONFIG") or DEFAULT_FILE
    doc = yaml.safe_load(pathlib.Path(path).read_text()) or {}
    c = _merge(DEFAULTS, doc)
    _apply_env(c, env)
    c["repos"] = [_merge(REPO_DEFAULTS, r) for r in c["repos"]]
    _validate(c)
    for k in ("mac_guard", "gui_lock", "pqc_probe", "var_dir"):
        c["paths"][k] = _abs(c["paths"][k])
    c["limiter"]["lock_dir"] = _abs(c["limiter"]["lock_dir"])
    r = c["release"]
    r["file_dir"], r["var_dir"], r["export_dir"] = _abs(r["file_dir"]), _abs(r["var_dir"]), _abs(r["export_dir"])
    r["packages_dir"], r["plans_dir"] = str(pathlib.Path(r["var_dir"]) / "packages"), str(pathlib.Path(r["var_dir"]) / "plans")
    r["backfill"] = {k: _abs(v) for k, v in r["backfill"].items()}
    for repo in c["repos"]:
        repo.setdefault("queue", f"chief-{repo['slug']}")
        repo["mirror"] = _abs(repo.get("mirror") or f"var/mirrors/{repo['slug']}")
        for f in repo["features"].values():
            f.setdefault("paths", []); f.setdefault("probe", None)
            if f.get("golden"):
                f["golden"] = _abs(f["golden"])
    if not c["worker"]["queue"]:
        en = [r for r in c["repos"] if r["enabled"]]
        c["worker"]["queue"] = en[0]["queue"] if en else "chief-den"
    c["root"] = str(ROOT)
    return c


_CACHE = {}


def cfg(reload=False) -> dict:
    if reload or "c" not in _CACHE:
        _CACHE["c"] = load()
    return _CACHE["c"]


def repo(c, slug) -> dict:
    for r in c["repos"]:
        if r["slug"] == slug:
            return r
    raise ConfigError(f"unknown repo {slug}")
