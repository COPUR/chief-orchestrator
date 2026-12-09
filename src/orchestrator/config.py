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
                "lock_dir": "var/locks/heavy"},
    "release": {"store": "pg", "pg_container": "agent-squads-postgres-1", "pg_db": "temporal", "pg_user": "temporal_orch",
                "schema": "chief_release", "file_dir": "var/events", "var_dir": "var/release", "backfill": {}},
    "web": {"host": "127.0.0.1", "port": 8765, "session_ttl_s": 28800},
    "auth": {"mode": "local", "keychain_service": "chief.orch.web-users",
             "oidc": {"issuer": "", "client_id": "", "redirect_uri": "", "role_claim": "realm_access.roles",
                      "role_map": {"release-manager": "release-manager", "viewer": "viewer"}}},
    "xp": {"verified_package": 40, "rejected_package": -20, "green_inherited_test": 5, "green_inherited_cap": 50,
           "clean_rollback": 30, "seed": {"as_of": None, "chiefs": {}}, "canvas_url": ""},
    "worker": {"queue": None},
    "canary": {"build_id": "unversioned", "fail": False},
    "repos": [],
}
REPO_DEFAULTS = {"enabled": False, "keychain_service": None, "test_runner": "manifest", "features": {}, "chief": None}
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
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
    seen = set()
    for r in c["repos"]:
        if not r.get("slug") or not re.match(r"^[a-z0-9-]+$", r["slug"]):
            raise ConfigError("repo slug missing or invalid")
        if r["slug"] in seen:
            raise ConfigError(f"duplicate repo slug {r['slug']}")
        seen.add(r["slug"])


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
    r["file_dir"], r["var_dir"] = _abs(r["file_dir"]), _abs(r["var_dir"])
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
