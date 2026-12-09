"""Secret lookup for adapters (never config, never git, never logs). Order: a mounted secret file (<secrets.dir>/<name>,
e.g. /run/secrets in containers), then an environment variable <env_prefix><NAME> (read through the config loader), then
the macOS keychain (darwin only, optional). Values are returned to the caller only and never cached on disk."""
from __future__ import annotations
import pathlib, re, shutil, subprocess
from .. import config as C

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")


class SecretMissing(LookupError):
    pass


def env_name(prefix: str, name: str) -> str:
    return prefix + re.sub(r"[^A-Z0-9]", "_", name.upper())


class SecretReader:
    def __init__(self, intake_cfg: dict, env=None, run=subprocess.run, which=shutil.which):
        self.s, self.env, self.run, self.which = intake_cfg["secrets"], env, run, which

    def get(self, name: str):
        if not name:
            return None
        if not NAME_RE.match(name):
            raise SecretMissing(f"secret name {name!r} is not a safe name")
        f = pathlib.Path(self.s["dir"]) / name
        try:
            if f.is_file():
                return f.read_text().strip() or None
        except OSError:
            pass
        v = C.env_secret(env_name(self.s["env_prefix"], name), self.env)
        if v:
            return v.strip()
        if self.s.get("keychain") and self.which("security"):
            r = self.run(["security", "find-generic-password", "-s", name, "-w"], capture_output=True, text=True, timeout=20)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        return None

    def require(self, name: str) -> str:
        v = self.get(name)
        if not v:
            raise SecretMissing(f"secret {name!r} is not available (mounted file, env or keychain); the adapter stays off")
        return v
