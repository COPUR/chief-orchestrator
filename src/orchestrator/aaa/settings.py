"""The ONE loader for AAA settings: DEFAULTS -> config/aaa.yaml -> AAA_* env -> _validate. Nothing else reads them."""
import copy, os, pathlib, re
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[3]
DEFAULT_PATH = ROOT / "config" / "aaa.yaml"


class AaaConfigError(ValueError):
    pass


DEFAULTS = {
    "identity": {"realm": "agents", "issuer": "http://127.0.0.1:8080/realms/agents", "access_token_lifespan_seconds": 300,
                 "refresh_tokens": False, "token_endpoint_auth": "private_key_jwt", "signing_alg": "PS256",
                 "jwks_base_url_placeholder": "${CBDC_AGENTS_JWKS_BASE_URL}", "keychain_key_prefix": "agent.",
                 "delegating_human": "ali", "chief_subagents": ["dev", "reviewer"],
                 "bdat_architects": ["business", "data", "application", "technology"]},
    "audit": {"store": "pg", "container": "agent-squads-postgres-1", "database": "iam_audit", "schema": "iam_audit",
              "owner_role": "iam_audit_owner", "writer_role": "iam_audit_writer", "reader_role": "iam_audit_reader",
              "admin_user": "kaneo", "file_path": "var/aaa/audit.jsonl", "retention_days": 400,
              "metadata_max_bytes": 2048, "fail_closed": True},
    "security_bin": "/usr/bin/security",
    "activity_policy": {},
    "enforce": True,
    "temporal_enforce": False,
    "private_repos": [],
}

_B = lambda v: str(v).strip().lower() in ("1", "true", "yes", "on")
ENV = {
    "AAA_AUDIT_STORE": (("audit", "store"), str), "AAA_AUDIT_FILE": (("audit", "file_path"), str),
    "AAA_AUDIT_SCHEMA": (("audit", "schema"), str), "AAA_AUDIT_DATABASE": (("audit", "database"), str),
    "AAA_AUDIT_WRITER_ROLE": (("audit", "writer_role"), str), "AAA_AUDIT_CONTAINER": (("audit", "container"), str),
    "AAA_RETENTION_DAYS": (("audit", "retention_days"), int), "AAA_FAIL_CLOSED": (("audit", "fail_closed"), _B),
    "AAA_ENFORCE": (("enforce",), _B), "AAA_TEMPORAL_ENFORCE": (("temporal_enforce",), _B), "AAA_ISSUER": (("identity", "issuer"), str),
    "AAA_TOKEN_LIFESPAN_SECONDS": (("identity", "access_token_lifespan_seconds"), int),
    "AAA_SECURITY_BIN": (("security_bin",), str),
}
_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
SUPERUSERS = {"postgres", "kaneo", "temporal", "root"}


def _merge(base, over, path=""):
    for k, v in (over or {}).items():
        if k not in base:
            raise AaaConfigError(f"unknown AAA setting: {path}{k}")
        if isinstance(base[k], dict) and k != "activity_policy":
            if not isinstance(v, dict):
                raise AaaConfigError(f"{path}{k} must be a mapping")
            _merge(base[k], v, f"{path}{k}.")
        else:
            base[k] = v


def _validate(c):
    i, a = c["identity"], c["audit"]
    if not isinstance(i["access_token_lifespan_seconds"], int) or not 1 <= i["access_token_lifespan_seconds"] <= 300:
        raise AaaConfigError("identity.access_token_lifespan_seconds must be 1..300")
    if i["refresh_tokens"] is not False:
        raise AaaConfigError("identity.refresh_tokens must be false for service accounts")
    if i["token_endpoint_auth"] != "private_key_jwt":
        raise AaaConfigError("identity.token_endpoint_auth must be private_key_jwt")
    if not re.match(r"^https?://[^\s*]+/realms/[a-z0-9-]+$", i["issuer"]):
        raise AaaConfigError("identity.issuer must be an http(s) Keycloak realm URL")
    if a["store"] not in ("pg", "file"):
        raise AaaConfigError("audit.store must be pg or file")
    for k in ("database", "schema", "owner_role", "writer_role", "reader_role", "admin_user"):
        if not _IDENT.match(str(a[k])):
            raise AaaConfigError(f"audit.{k} must be a plain lower-case SQL identifier")
    for k in ("owner_role", "writer_role", "reader_role"):
        if a[k] in SUPERUSERS:
            raise AaaConfigError(f"audit.{k} must not be a superuser/shared role ({a[k]})")
    if not isinstance(a["retention_days"], int) or not 1 <= a["retention_days"] <= 3650:
        raise AaaConfigError("audit.retention_days must be 1..3650")
    if not isinstance(a["metadata_max_bytes"], int) or not 64 <= a["metadata_max_bytes"] <= 65536:
        raise AaaConfigError("audit.metadata_max_bytes must be 64..65536")
    if not all(isinstance(r, str) and "/" in r for r in c["private_repos"]):
        raise AaaConfigError("private_repos must list owner/name entries")
    for name, v in c["activity_policy"].items():
        if not (isinstance(v, (list, tuple)) and len(v) == 2):
            raise AaaConfigError(f"activity_policy.{name} must be [action, kind]")


def load(path=None, env=None):
    env = os.environ if env is None else env
    c = copy.deepcopy(DEFAULTS)
    p = pathlib.Path(env.get("AAA_CONFIG") or path or DEFAULT_PATH)
    if p.exists():
        _merge(c, yaml.safe_load(p.read_text()) or {})
    for var, (keys, conv) in ENV.items():
        if var in env and env[var] != "":
            try:
                val = conv(env[var])
            except ValueError:
                raise AaaConfigError(f"{var} has an invalid value")
            d = c
            for k in keys[:-1]:
                d = d[k]
            d[keys[-1]] = val
    if not pathlib.Path(c["audit"]["file_path"]).is_absolute():
        c["audit"]["file_path"] = str(ROOT / c["audit"]["file_path"])
    c["activity_policy"] = {k: tuple(v) for k, v in c["activity_policy"].items()}
    _validate(c)
    return c


_cache = None


def cfg(reload=False):
    global _cache
    if _cache is None or reload:
        _cache = load()
    return _cache
