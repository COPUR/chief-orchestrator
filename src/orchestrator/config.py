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
    "worker": {"queue": None,
               # Temporal may start after the worker (Docker comes up late after a Mac restart): wait with capped backoff.
               "connect": {"initial_s": 2, "factor": 2.0, "max_s": 60, "max_wait_s": 0},   # max_wait_s 0 = wait forever
               # launchd owns the log file; the worker keeps it under the cap (copy-truncate, `keep` generations).
               "log": {"file": None, "max_bytes": 5 * 1024 * 1024, "keep": 3, "check_s": 60}},
    "launchd": {"label_prefix": "com.copur.chief-orch", "agents_dir": "~/Library/LaunchAgents",
                "runtime_root": "~/grok-handover/worktrees/chief-orch-runtime", "state_dir": "~/grok-handover/chief-orchestrator",
                "log_dir": "~/grok-handover/chief-orchestrator/var/log", "throttle_s": 30,
                "process_type": "Standard", "nice": 5,   # Background starved the worker for minutes at load ~55 (9 Dec 2026)
                "path": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "launchctl": "launchctl",
                "extra_workers": [{"slug": "security-cve", "module": "orchestrator.rescan_worker", "queue": "security-cve",
                                   "queue_env": "CVE_RESCAN_QUEUE"}]},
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
    # Platform adapter (src/orchestrator/platforms): auto|darwin|linux|container (env CHIEF_PLATFORM). `secrets` are the names
    # the services need; on the host they are read from the platform's secret source (keychain on darwin) and handed to the
    # container runtime, inside a container they are files under secrets_dir. Never values here.
    "platform": {"kind": "auto", "secrets_dir": "/run/secrets",
                 "limits": {"load_max": 80.0, "mem_free_min_pct": 25.0, "swap_free_min_mb": 256.0},
                 "secrets": ["chief.den.github-pat", "chief.orch.web-users@local", "chief.orch.temporal-db"]},
    # Services (Ali 9 Dec 2026 10:23: platform independent, services + choreography). Each runs as
    # `python -m orchestrator.service run <name>`; profile `essential` starts by default (restart-runbook rule).
    "services": {
        "den": {"kind": "worker", "module": "orchestrator.worker", "queue": "chief-den", "queue_env": "CHIEF_QUEUE",
                "profile": "essential", "enabled": True},
        "security-cve": {"kind": "worker", "module": "orchestrator.rescan_worker", "queue": "security-cve",
                         "queue_env": "CVE_RESCAN_QUEUE", "profile": "essential", "enabled": True},
        # Release lanes run today on each repo's chief-<slug> queue inside that repo's worker; this dedicated release
        # worker is enabled once release routing moves to its own queue (owned by the release-management branch).
        "release": {"kind": "worker", "module": "orchestrator.worker", "queue": "release", "queue_env": "CHIEF_QUEUE",
                    "profile": "release", "enabled": False},
        # Disk/artifact janitor: enabled when feature/disk-janitor lands orchestrator.janitor_worker.
        "janitor": {"kind": "worker", "module": "orchestrator.janitor_worker", "queue": "janitor", "queue_env": "CHIEF_QUEUE",
                    "profile": "janitor", "enabled": False},
        "web": {"kind": "web", "module": "orchestrator.web", "profile": "gui", "enabled": True},
    },
    # Host-side inputs for bin/services.sh (bind mounts and the image tag); exported as CHIEF_<KEY> unless already set.
    "deploy": {"state_dir": "~/grok-handover/chief-orchestrator", "locks_dir": "~/grok-handover/locks",
               "pqc_dir": "~/grok-handover/security/pqc", "image": "chief-orch:local", "project": "chief-orch-services"},
    "repos": [],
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
    if p is None:
        return None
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
    c["worker"]["log"]["file"] = env.get("CHIEF_LOG_FILE") or c["worker"]["log"]["file"]
    c["platform"]["kind"] = env.get("CHIEF_PLATFORM", c["platform"]["kind"])
    c["launchd"]["agents_dir"] = env.get("CHIEF_LAUNCHD_DIR", c["launchd"]["agents_dir"])
    c["launchd"]["launchctl"] = env.get("CHIEF_LAUNCHCTL", c["launchd"]["launchctl"])
    at = c["acceptance"]["temporal"]
    at["host"] = env.get("CHIEF_ACC_TEMPORAL_HOST", at["host"]); at["port"] = _int(env, "CHIEF_ACC_TEMPORAL_PORT", at["port"])
    at["container"] = env.get("CHIEF_ACC_TEMPORAL_CONTAINER", at["container"])
    at["project"] = env.get("CHIEF_ACC_TEMPORAL_PROJECT", at["project"])
    c["acceptance"]["worker_mode"] = env.get("CHIEF_ACCEPTANCE_WORKER") == "1"      # set by accworker for the worker it spawns
    c["canary"] = {"build_id": env.get("CHIEF_BUILD_ID", c["canary"]["build_id"]),
                   "fail": env.get("CHIEF_CANARY_FAIL", "1" if c["canary"]["fail"] else "0") == "1"}


SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]*$")
MODULE_RE = re.compile(r"^orchestrator(\.[a-z_][a-z0-9_]*)+$")
ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _validate_boot(c):
    cn, lg, ld = c["worker"]["connect"], c["worker"]["log"], c["launchd"]
    if not (cn["initial_s"] > 0 and cn["factor"] >= 1 and cn["max_s"] >= cn["initial_s"] and cn["max_wait_s"] >= 0):
        raise ConfigError("worker.connect: need initial_s > 0, factor >= 1, max_s >= initial_s, max_wait_s >= 0")
    if cn["max_s"] < 5:
        raise ConfigError("worker.connect.max_s must be >= 5 (no hot retry loop)")
    if lg["max_bytes"] < 1024 or lg["keep"] < 0 or lg["check_s"] <= 0:
        raise ConfigError("worker.log: need max_bytes >= 1024, keep >= 0, check_s > 0")
    if ld["throttle_s"] < 30:
        raise ConfigError("launchd.throttle_s must be >= 30 (no crash loop)")
    if ld["process_type"] not in ("Background", "Standard", "Adaptive", "Interactive"):
        raise ConfigError("launchd.process_type must be Background, Standard, Adaptive or Interactive")
    if not isinstance(ld["nice"], int) or not 0 <= ld["nice"] <= 20:
        raise ConfigError("launchd.nice must be 0..20")
    if not LABEL_RE.match(ld["label_prefix"]):
        raise ConfigError("launchd.label_prefix is not a safe label")
    for w in ld["extra_workers"]:
        w.setdefault("queue_env", "CHIEF_QUEUE")
        if not SLUG_RE.match(str(w.get("slug", ""))) or not MODULE_RE.match(str(w.get("module", ""))) \
                or not w.get("queue") or not ENV_RE.match(w["queue_env"]):
            raise ConfigError(f"launchd.extra_workers entry invalid: {w.get('slug')}")


PLATFORM_KINDS = ("auto", "darwin", "linux", "container")
SVC_KINDS = ("worker", "web")
PROFILE_RE = re.compile(r"^[a-z][a-z0-9-]*$")


def _resolved_platform(c):
    k = c["platform"]["kind"]
    if k != "auto":
        return k
    from .platforms import detect   # OS neutral
    try:
        return detect()
    except Exception:   # noqa: BLE001
        return "unknown"


def _validate_services(c):
    if c["platform"]["kind"] not in PLATFORM_KINDS:
        raise ConfigError(f"platform.kind must be one of {PLATFORM_KINDS}")
    for name, s in c["services"].items():
        s.setdefault("enabled", True); s.setdefault("profile", "essential"); s.setdefault("queue_env", "CHIEF_QUEUE")
        s["name"] = name
        if not SLUG_RE.match(name) or s.get("kind") not in SVC_KINDS or not MODULE_RE.match(str(s.get("module", ""))) \
                or not PROFILE_RE.match(str(s["profile"])) or not ENV_RE.match(s["queue_env"]):
            raise ConfigError(f"services.{name} is invalid")
        if s["kind"] == "worker" and not s.get("queue"):
            raise ConfigError(f"services.{name}: a worker needs a queue")


def _validate(c):
    _validate_services(c)
    w = c["web"]
    if w["host"] not in LOOPBACK and _resolved_platform(c) != "container":
        raise ConfigError("web.host must be a loopback address (only a container may bind wider; its port is published on loopback)")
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
    _validate_boot(c)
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
    if env.get("CHIEF_CONFIG_OVERLAY"):   # e.g. deploy/config/container.yaml mounted into the service containers
        doc = _merge(doc, yaml.safe_load(pathlib.Path(env["CHIEF_CONFIG_OVERLAY"]).read_text()) or {})
    c = _merge(DEFAULTS, doc)
    _apply_env(c, env)
    c["repos"] = [_merge(REPO_DEFAULTS, r) for r in c["repos"]]
    _validate(c)
    for k in ("mac_guard", "gui_lock", "pqc_probe", "var_dir"):
        c["paths"][k] = _abs(c["paths"][k])
    c["limiter"]["lock_dir"] = _abs(c["limiter"]["lock_dir"])
    for k in ("state_dir", "locks_dir", "pqc_dir"):
        if c["deploy"].get(k):
            c["deploy"][k] = os.path.expanduser(str(c["deploy"][k]))
    for k in ("agents_dir", "runtime_root", "state_dir", "log_dir"):
        c["launchd"][k] = str(pathlib.Path(os.path.expanduser(str(c["launchd"][k]))).absolute())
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
