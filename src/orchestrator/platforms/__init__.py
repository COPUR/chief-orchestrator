"""Platform adapters: everything host specific (resource probes for the heavy-work guard, disk usage, the secret source, process
supervision) lives behind this interface. Implementations: darwin (macOS: sysctl/memory_pressure, keychain, launchd), linux
(/proc, env or mounted secret files, systemd or external supervision) and container (cgroup v2 limits, /run/secrets, the
container runtime restarts). The kind comes from config (`platform.kind`: auto|darwin|linux|container, env CHIEF_PLATFORM).
The core never imports an OS-specific module: adapters are imported lazily, only by `select()`.

    python -m orchestrator.platforms guard|describe|export-env
"""
from __future__ import annotations
import importlib, json, os, pathlib, re, shlex, sys
from .base import Platform, PlatformError, evaluate   # noqa: F401  (OS neutral)

KINDS = ("darwin", "linux", "container")
_MOD = {"darwin": ("darwin", "Darwin"), "linux": ("linux", "Linux"), "container": ("container", "Container")}
_CACHE = {}


def __getattr__(name):            # lazy submodules: P.darwin / P.linux / P.container
    if name in KINDS:
        return importlib.import_module(f"{__name__}.{name}")
    raise AttributeError(name)


def detect(sys_platform: str | None = None, root="/") -> str:
    sp = sys_platform or sys.platform
    if sp == "darwin":
        return "darwin"
    if sp.startswith("linux"):
        r = pathlib.Path(root)
        return "container" if ((r / ".dockerenv").exists() or (r / "run/.containerenv").exists()) else "linux"
    raise PlatformError(f"unsupported platform {sp}")


def select(c: dict) -> Platform:
    p = c.get("platform") or {}
    kind = p.get("kind", "auto")
    kind = detect() if kind == "auto" else kind
    if kind not in _MOD:
        raise PlatformError(f"unknown platform kind {kind}")
    mod, cls = _MOD[kind]
    Cls = getattr(importlib.import_module(f"{__name__}.{mod}"), cls)
    return Cls.from_config(c)


def current() -> Platform:
    if "p" not in _CACHE:
        from .. import config
        _CACHE["p"] = select(config.load())
    return _CACHE["p"]


def reset():
    _CACHE.clear()


def env_name(secret: str) -> str:
    return "CHIEF_SECRET_" + re.sub(r"[^A-Za-z0-9]", "_", secret.split("@", 1)[0]).upper()


def export_env(c: dict, plat: Platform) -> list:
    """Shell `export` lines for `eval` in bin/services.sh: host paths for the mounts (from config) and the secrets the services
    need, read from the HOST secret source. Values only ever reach the calling shell's environment, never argv or a file."""
    lines = []
    for k, v in (c.get("deploy") or {}).items():
        var = "CHIEF_" + k.upper()
        if var not in os.environ:
            lines.append(f"export {var}={shlex.quote(str(v))}")
    for s in (c.get("platform") or {}).get("secrets", []):
        name, _, account = s.partition("@")
        val = plat.secret(name, account=account or None)
        if val:
            lines.append(f"export {env_name(s)}={shlex.quote(val)}")
    return lines


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "describe"
    if cmd == "guard":
        g = current().guard()
        print(json.dumps(g)); return 0 if g.get("ok") else 3
    if cmd == "describe":
        print(json.dumps(current().describe())); return 0
    if cmd == "export-env":
        from .. import config
        print("\n".join(export_env(config.load(), current()))); return 0
    print("usage: python -m orchestrator.platforms guard|describe|export-env", file=sys.stderr)
    return 2
