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
              "pqc_probe": "~/grok-handover/security/pqc/pqc_probe.sh", "var_dir": "var",
              "lifecycle": "config/artifact-lifecycle.yaml"},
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
    # Artifact Steward (event-driven disk lifecycle service). Rules: config/artifact-lifecycle.yaml (paths.lifecycle).
    "steward": {"version": "0.1.0", "queue": "janitor", "host_in_chief_worker": False, "mode": "enforce", "audit_store": "pg", "schema": "artifact_steward",
                "var_dir": "var/steward", "watch_interval_s": 300, "watch_iterations": 48, "inventory_min_mib": 100,
                "nightly_schedule_id": "artifact-steward-nightly", "watch_workflow_id": "artifact-steward-watch",
                "github_poll_limit": 50, "metrics_token_env": "CHIEF_METRICS_TOKEN"},
    "canary": {"build_id": "unversioned", "fail": False},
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
LIVE_QUEUE_RE = re.compile(r"^(chief-.*|security-cve|release)$")   # queues of live workers: the steward never uses them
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
    st = c["steward"]
    st["mode"] = env.get("CHIEF_STEWARD_MODE", st["mode"]); st["audit_store"] = env.get("CHIEF_STEWARD_AUDIT", st["audit_store"])
    st["queue"] = env.get("CHIEF_STEWARD_QUEUE", st["queue"])
    if "CHIEF_STEWARD_HOST" in env:
        st["host_in_chief_worker"] = env["CHIEF_STEWARD_HOST"] == "1"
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
    st = c["steward"]
    if st["mode"] not in ("enforce", "dry_run"):
        raise ConfigError("steward.mode must be enforce or dry_run")
    if st["audit_store"] not in ("pg", "file"):
        raise ConfigError("steward.audit_store must be pg or file")
    if not SCHEMA_RE.match(st["schema"]):
        raise ConfigError("steward.schema is not a safe identifier")
    if st["watch_interval_s"] < 30:
        raise ConfigError("steward.watch_interval_s must be >= 30")
    if not st["queue"] or LIVE_QUEUE_RE.match(str(st["queue"])) or st["queue"] in {r.get("queue") for r in c["repos"]}:
        raise ConfigError(f"steward.queue {st['queue']!r} must be the steward's own queue (e.g. janitor), never a live chief-*, "
                          "security-cve or release queue")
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


# ---- artifact lifecycle (disk janitor): config/artifact-lifecycle.yaml, loaded and validated here and nowhere else.
# Platform independence (Ali, 9 Dec 10:23): the core and the modules see only logical ${vars}; the YAML's `platforms` table maps them
# per platform (darwin | linux | container) and THIS loader picks the table. No OS path lives in code.
LIFECYCLE_ACTIONS = ("auto", "approval", "report_only")
PLATFORMS = ("darwin", "linux", "container")
MANDATORY_DENY = ("${home}/kaneo-pm-work", "${home}/brain", "${keychain_dir}", "${home}/Documents", "${home}/Desktop", "${home}/Downloads")
# Agent tool homes (Ali, 9 Dec 11:25): history, credentials and live state are never deletable, whatever the YAML says.
MANDATORY_DENY += tuple("${home}/" + p for p in (
    ".gemini/oauth_creds.json", ".gemini/google_accounts.json", ".gemini/history", ".gemini/antigravity/conversations",
    ".gemini/antigravity-ide/conversations", ".gemini/antigravity-cli/conversations", ".gemini/antigravity-browser-profile/Default",
    ".hermes/.env", ".hermes/auth.json", ".hermes/state.db", ".hermes/sessions", ".hermes/memories", ".hermes/config.yaml",
    ".hermes/skills", ".vagrant.d/data", ".vagrant.d/insecure_private_key", ".vagrant.d/insecure_private_keys"))
MANDATORY_GLOBS = ("**/.git", "**/.system_generated", "**/.user_uploaded")   # conversation history inside Antigravity brain dirs
# Hard methodology protect-list (Ali, 9 Dec 12:08: "our working methodology and recipes stay; never delete them").
MANDATORY_PROTECT_NAMES = ("skills", "workflows", "rules", "knowledge", "evals", "briefs", "orders", "prompts",
                           "prompt-templates", "prompt_templates", "docs", "adr", "adrs", "journeys")
MANDATORY_PROTECT_FILES = ("GEMINI.md", "AGENTS.md", "taste.md", "voice.md", "me.md", "decisions.md", "handoff.md", "*.feature")
HEAVY_REFUSE_FLOOR_GIB = 20
_VAR_RE = re.compile(r"\$\{(\w+)\}")


def detect_platform(env=None, sys_platform=None, dockerenv="/.dockerenv") -> str:
    """CHIEF_PLATFORM wins; else container (CHIEF_IN_CONTAINER=1 or /.dockerenv), else darwin/linux from the OS."""
    import sys
    env = os.environ if env is None else env
    want = env.get("CHIEF_PLATFORM")
    if want:
        if want not in PLATFORMS:
            raise ConfigError(f"CHIEF_PLATFORM must be one of {PLATFORMS}")
        return want
    if env.get("CHIEF_IN_CONTAINER") == "1" or pathlib.Path(dockerenv).exists():
        return "container"
    return "darwin" if (sys_platform or sys.platform) == "darwin" else "linux"


def _home_abs(p):
    return str(pathlib.Path(os.path.expanduser(str(p))))


def _subst(node, table):
    if isinstance(node, str):
        def one(m):
            if m.group(1) not in table:
                raise ConfigError(f"lifecycle: unknown path variable ${{{m.group(1)}}}")
            return table[m.group(1)]
        return _VAR_RE.sub(one, node)
    if isinstance(node, list):
        return [_subst(x, table) for x in node]
    if isinstance(node, dict):
        return {k: _subst(v, table) for k, v in node.items()}
    return node


def load_lifecycle(path=None, platform=None, env=None, extra_vars=None) -> dict:
    lc = yaml.safe_load(pathlib.Path(path or ROOT / "config/artifact-lifecycle.yaml").read_text()) or {}
    for k in ("platforms", "safety", "triggers", "events", "modules"):
        if not isinstance(lc.get(k), dict) or not lc[k]:
            raise ConfigError(f"lifecycle: section '{k}' missing")
    plat = platform or detect_platform(env)
    if plat not in lc["platforms"]:
        raise ConfigError(f"lifecycle: no path table for platform {plat}")
    table = {k: _home_abs(v) for k, v in lc["platforms"][plat].items()}
    table["platform"] = plat
    table.setdefault("orch_var", str(ROOT / "var"))
    table.update(extra_vars or {})
    sv = str(lc.get("schema_version", ""))
    if not re.match(r"^\d+\.\d+\.\d+$", sv):
        raise ConfigError("lifecycle: schema_version must be SemVer (major = breaking rule change, minor = new module)")
    lc = {k: (v if k == "platforms" else _subst(v, table)) for k, v in lc.items()}
    lc["platform"], lc["vars"] = plat, table
    sf = lc["safety"]
    if not sf.get("denylist_paths"):
        raise ConfigError("lifecycle: safety.denylist_paths must not be empty (denylist cannot be removed)")
    if not sf.get("denylist_docker_volumes"):
        raise ConfigError("lifecycle: safety.denylist_docker_volumes must not be empty (Docker volumes are never deleted)")
    if sf.get("protect", {}).get("rollback_pins") is not True:
        raise ConfigError("lifecycle: safety.protect.rollback_pins must stay true")
    if sf.get("require_clean_worktree") is not True:
        raise ConfigError("lifecycle: safety.require_clean_worktree must stay true (clean + pushed worktrees only)")
    sf["denylist_paths"] = sorted({_home_abs(p) for p in sf["denylist_paths"]} | {_subst(m, table) for m in MANDATORY_DENY})
    sf["denylist_path_globs"] = sorted(set(sf.get("denylist_path_globs") or []) | set(MANDATORY_GLOBS))
    sf["protect_methodology_names"] = sorted({n.lower() for n in (sf.get("protect_methodology_names") or [])} | set(MANDATORY_PROTECT_NAMES))
    sf["protect_methodology_files"] = sorted(set(sf.get("protect_methodology_files") or []) | set(MANDATORY_PROTECT_FILES))
    guard_floor = sf.get("mac_guard", {}).get("refuse_heavy_below_free_gib", HEAVY_REFUSE_FLOOR_GIB)
    sf.setdefault("mac_guard", {})["refuse_heavy_below_free_gib"] = guard_floor
    if lc["triggers"].get("threshold_free_gib", 0) <= guard_floor:
        raise ConfigError("lifecycle: triggers.threshold_free_gib must be above the heavy-job refusal level")
    for name, m in lc["modules"].items():
        if m.get("action") not in LIFECYCLE_ACTIONS:
            raise ConfigError(f"lifecycle module {name}: action must be one of {LIFECYCLE_ACTIONS}")
        ob = m.setdefault("obsolete_on", {})
        if m["action"] == "report_only" and ob:
            raise ConfigError(f"lifecycle module {name}: report_only modules cannot declare obsolete_on events")
        if m["action"] != "report_only" and not ob:
            raise ConfigError(f"lifecycle module {name}: needs at least one obsolete_on event")
        for ev in ob:
            if ev not in lc["events"]:
                raise ConfigError(f"lifecycle module {name}: unknown event {ev}")
        for k in ("roots", "paths", "protect_paths"):
            if k in m:
                m[k] = [_home_abs(p) for p in m[k]]
    return lc


def load(path=None, env=None) -> dict:
    env = dict(os.environ) if env is None else env
    path = path or env.get("CHIEF_CONFIG") or DEFAULT_FILE
    doc = yaml.safe_load(pathlib.Path(path).read_text()) or {}
    c = _merge(DEFAULTS, doc)
    _apply_env(c, env)
    c["repos"] = [_merge(REPO_DEFAULTS, r) for r in c["repos"]]
    _validate(c)
    for k in ("mac_guard", "gui_lock", "pqc_probe", "var_dir", "lifecycle"):
        c["paths"][k] = _abs(c["paths"][k])
    c["lifecycle"] = load_lifecycle(c["paths"]["lifecycle"], env=env, extra_vars={"orch_var": c["paths"]["var_dir"]})
    c["steward"]["var_dir"] = _abs(c["steward"]["var_dir"])
    c["limiter"]["refuse_heavy_below_free_gib"] = c["lifecycle"]["safety"]["mac_guard"]["refuse_heavy_below_free_gib"]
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
