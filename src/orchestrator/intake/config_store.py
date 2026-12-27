"""Runtime per-repository intake configuration store, append-only hash-chained audit trail, and RBAC/CSRF API.

Trace: UC-PLT-132 / PLT-FS-83 / PLT-F182 (PLT-249, Issues-only v2).
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re
import subprocess
from typing import Any, Callable, Mapping, Sequence

from orchestrator.mask import mask

SCHEMA_NAME = "chief_intake_cfg"
VALID_SOURCES = frozenset({"kaneo", "github"})
FORBIDDEN_BOARD_FIELDS = frozenset({"board_number", "issues_enabled", "project_credential_ref", "ready_status"})
_CRED_REF_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{1,63}$")
_RAW_SECRET_RE = re.compile(r"(ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|sk-|AIza|AKIA|xox[baprs]-)")
_LITERAL_MODEL_RE = re.compile(r"(?i)(gemini-|gpt-|claude-|llama-|o1-|o3-|deepseek-)")
_ROLE_PROFILE_RE = re.compile(r"^role:[a-z0-9][a-z0-9._-]{1,63}$")
_SAFE_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{1,62}$")
_TEST_SCHEMA_RE = re.compile(r"^chief_intake_cfg_t[a-z0-9]+$")


def build_schema_sql(schema: str = SCHEMA_NAME) -> str:
    if not _SAFE_SCHEMA_RE.match(schema):
        raise ValueError(f"unsafe schema name: {schema}")
    return f"""
CREATE SCHEMA IF NOT EXISTS {schema};

CREATE TABLE IF NOT EXISTS {schema}.repo_intake_configs (
    slug TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('kaneo', 'github')),
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    version INTEGER NOT NULL DEFAULT 1,
    config_json JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS {schema}.repo_intake_audit (
    seq BIGSERIAL PRIMARY KEY,
    slug TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    before_state JSONB,
    after_state JSONB NOT NULL,
    prev_hash TEXT NOT NULL,
    chain_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE OR REPLACE FUNCTION {schema}.block_audit_mutation()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'append-only: % is not allowed on repo_intake_audit', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS trg_repo_intake_audit_immutable ON {schema}.repo_intake_audit;
CREATE TRIGGER trg_repo_intake_audit_immutable
BEFORE UPDATE OR DELETE ON {schema}.repo_intake_audit
FOR EACH ROW EXECUTE FUNCTION {schema}.block_audit_mutation();
"""


SCHEMA_SQL = build_schema_sql(SCHEMA_NAME)


class IntakeConfigStoreError(RuntimeError):
    """Raised when the PostgreSQL intake config store fails or rejects an immutable mutation."""


class ConfigValidationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class VersionConflictError(RuntimeError):
    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(f"expected version {expected}, current version is {actual}")
        self.expected = expected
        self.actual = actual


def _compute_chain_hash(prev_hash: str, entry_core: Mapping[str, Any]) -> str:
    canonical = json.dumps(entry_core, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{prev_hash}|{canonical}".encode("utf-8")).hexdigest()


def validate_repo_config_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize an Issues-only per-repository intake configuration payload."""
    for bad_key in FORBIDDEN_BOARD_FIELDS:
        if bad_key in payload and payload[bad_key] is not None:
            raise ConfigValidationError("forbidden_board_field", f"board field '{bad_key}' is not allowed in Issues-only intake")

    repo = str(payload.get("repo") or "").strip()
    if not repo or "/" not in repo:
        raise ConfigValidationError("invalid_repo", "repo must be in owner/name format")

    source = str(payload.get("source") or "").strip().lower()
    if source not in VALID_SOURCES:
        raise ConfigValidationError("invalid_source", "source must be 'kaneo' or 'github'")

    chief = str(payload.get("chief") or "PLT").strip()
    queue = str(payload.get("queue") or f"chief-{chief.lower()}").strip()

    raw_gates = payload.get("gates") if isinstance(payload.get("gates"), Mapping) else {}
    coverage_floor = float(
        payload["coverage_floor"] if "coverage_floor" in payload else raw_gates.get("coverage_floor", 85.0)
    )
    if coverage_floor < 85.0:
        raise ConfigValidationError("immutable_gate_violation", "coverage_floor cannot be below 85.0")

    for gate_key in ("golden_principles_required", "tests_required", "review_gate_required"):
        val = payload[gate_key] if gate_key in payload else raw_gates.get(gate_key, True)
        if val is False:
            raise ConfigValidationError("immutable_gate_violation", f"{gate_key} cannot be disabled")

    cred_ref = payload.get("app_credential_ref")
    clean_cred_ref: str | None = None
    if cred_ref is not None and str(cred_ref).strip():
        cred_str = str(cred_ref).strip()
        if _RAW_SECRET_RE.search(cred_str) or not _CRED_REF_RE.match(cred_str):
            raise ConfigValidationError("invalid_credential_ref", "app_credential_ref must be a named credential reference, never a secret")
        clean_cred_ref = cred_str

    drafter_profile = str(payload.get("drafter_role_profile") or "role:drafter-standard").strip()
    reviewer_profile = str(payload.get("reviewer_role_profile") or "role:reviewer-standard").strip()
    for p_key, p_val in (("drafter_role_profile", drafter_profile), ("reviewer_role_profile", reviewer_profile)):
        if _LITERAL_MODEL_RE.search(p_val) or not _ROLE_PROFILE_RE.match(p_val):
            raise ConfigValidationError("invalid_role_profile", f"{p_key} must use a provider-agnostic role:* profile")

    ready_label = str(payload.get("ready_label") or "ready-for-agent").strip()
    raw_status_labels = payload.get("status_labels") if isinstance(payload.get("status_labels"), Mapping) else {}
    status_labels = {
        "claimed": str(raw_status_labels.get("claimed") or "agent:claimed"),
        "in_progress": str(raw_status_labels.get("in_progress") or "agent:in-progress"),
        "blocked": str(raw_status_labels.get("blocked") or "agent:blocked"),
    }
    raw_allowlist = payload.get("allowlist")
    allowlist = [str(a).strip() for a in (raw_allowlist if isinstance(raw_allowlist, Sequence) and not isinstance(raw_allowlist, str) else ["owner"]) if str(a).strip()]
    if not allowlist:
        allowlist = ["owner"]

    gates = {
        "coverage_floor": coverage_floor,
        "golden_principles_required": True,
        "tests_required": True,
        "review_gate_required": True,
    }
    return {
        "repo": repo,
        "source": source,
        "chief": chief,
        "queue": queue,
        "app_credential_ref": clean_cred_ref,
        "ready_label": ready_label,
        "status_labels": status_labels,
        "allowlist": allowlist,
        "drafter_role_profile": drafter_profile,
        "reviewer_role_profile": reviewer_profile,
        "gates": gates,
        "coverage_floor": coverage_floor,
        "golden_principles_required": True,
        "tests_required": True,
        "review_gate_required": True,
    }


class InMemoryIntakeConfigStore:
    """In-memory reference store with the same versioned + hash-chained contract as PgIntakeConfigStore."""

    def __init__(self) -> None:
        self._configs: dict[str, dict[str, Any]] = {}
        self._audit: list[dict[str, Any]] = []

    def list_all(self) -> list[dict[str, Any]]:
        return [deepcopy(self._configs[k]) for k in sorted(self._configs)]

    def get(self, slug: str) -> dict[str, Any] | None:
        item = self._configs.get(slug)
        return deepcopy(item) if item is not None else None

    def audit_for(self, slug: str) -> list[dict[str, Any]]:
        return [deepcopy(a) for a in self._audit if a["slug"] == slug]

    def credential_refs(self) -> list[str]:
        refs = {str(cfg["app_credential_ref"]) for cfg in self._configs.values() if cfg.get("app_credential_ref")}
        return sorted(refs)

    def _append_audit(
        self,
        *,
        slug: str,
        actor: str,
        action: str,
        reason: str,
        before_state: dict[str, Any] | None,
        after_state: dict[str, Any],
    ) -> dict[str, Any]:
        prev_hash = self._audit[-1]["chain_hash"] if self._audit else "0" * 64
        core = {
            "seq": len(self._audit) + 1,
            "slug": slug,
            "actor": actor,
            "action": action,
            "reason": reason,
            "before_state": before_state,
            "after_state": after_state,
        }
        entry = {
            **core,
            "prev_hash": prev_hash,
            "chain_hash": _compute_chain_hash(prev_hash, core),
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self._audit.append(entry)
        return deepcopy(entry)

    def verify_audit_chain(self) -> bool:
        prev = "0" * 64
        for entry in self._audit:
            if entry.get("prev_hash") != prev:
                return False
            core = {k: entry[k] for k in ("seq", "slug", "actor", "action", "reason", "before_state", "after_state")}
            if entry.get("chain_hash") != _compute_chain_hash(prev, core):
                return False
            prev = entry["chain_hash"]
        return True

    def upsert(
        self,
        slug: str,
        payload: Mapping[str, Any],
        *,
        actor: str,
        expected_version: int | None = None,
        reason: str = "config_upsert",
    ) -> dict[str, Any]:
        clean = validate_repo_config_payload(payload)
        existing = self._configs.get(slug)
        if existing is not None:
            cur_ver = int(existing["version"])
            if expected_version is not None and int(expected_version) != cur_ver:
                raise VersionConflictError(int(expected_version), cur_ver)
            new_ver = cur_ver + 1
            enabled = bool(existing["enabled"])
        else:
            new_ver = 1
            enabled = False

        after = {**clean, "slug": slug, "enabled": enabled, "version": new_ver}
        before = deepcopy(existing) if existing is not None else None
        self._configs[slug] = deepcopy(after)
        self._append_audit(
            slug=slug,
            actor=actor,
            action="update" if existing is not None else "create",
            reason=reason,
            before_state=before,
            after_state=after,
        )
        return deepcopy(after)

    def set_state(
        self,
        slug: str,
        *,
        enabled: bool,
        reason: str,
        actor: str,
        expected_version: int,
    ) -> dict[str, Any]:
        existing = self._configs.get(slug)
        if existing is None:
            raise KeyError(slug)
        if not str(reason or "").strip():
            raise ConfigValidationError("reason_required", "state transition requires a non-empty reason")
        cur_ver = int(existing["version"])
        if int(expected_version) != cur_ver:
            raise VersionConflictError(int(expected_version), cur_ver)
        after = {**deepcopy(existing), "enabled": bool(enabled), "version": cur_ver + 1}
        self._configs[slug] = deepcopy(after)
        self._append_audit(
            slug=slug,
            actor=actor,
            action="enable" if enabled else "pause",
            reason=str(reason).strip(),
            before_state=deepcopy(existing),
            after_state=after,
        )
        return deepcopy(after)


class PgIntakeConfigStore:
    """Real PostgreSQL intake config store in schema chief_intake_cfg via parameterized psql variables."""

    def __init__(
        self,
        *,
        container: str = "ah-acc-db",
        db: str = "temporal",
        user: str = "temporal",
        schema: str = SCHEMA_NAME,
    ) -> None:
        if not _SAFE_SCHEMA_RE.match(schema):
            raise ValueError(f"unsafe schema name: {schema}")
        self.container = container
        self.db = db
        self.user = user
        self.schema = schema

    def _psql(self, args: Sequence[str], sql: str, timeout: int = 60) -> str:
        cmd = [
            "docker", "exec", "-i", self.container, "psql",
            "-X", "-q", "-v", "ON_ERROR_STOP=1",
            "-U", self.user, "-d", self.db, "-At", "-F", "\x1f",
            *args,
        ]
        p = subprocess.run(cmd, input=sql, text=True, capture_output=True, timeout=timeout)
        if p.returncode != 0:
            msg = mask(p.stderr.strip()[-300:])
            raise IntakeConfigStoreError(("append-only: " if "append-only" in msg else "psql failed: ") + msg)
        return p.stdout

    def ensure_schema(self) -> None:
        self._psql([], build_schema_sql(self.schema))

    def drop_test_schema(self) -> None:
        if not _TEST_SCHEMA_RE.match(self.schema):
            raise IntakeConfigStoreError(f"refuse to drop non-test schema {self.schema}")
        self._psql([], f"DROP SCHEMA IF EXISTS {self.schema} CASCADE;")

    def list_all(self) -> list[dict[str, Any]]:
        out = self._psql([], f"SELECT config_json::text FROM {self.schema}.repo_intake_configs ORDER BY slug;")
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    def get(self, slug: str) -> dict[str, Any] | None:
        out = self._psql(
            ["-v", f"slug={slug}"],
            f"SELECT config_json::text FROM {self.schema}.repo_intake_configs WHERE slug = :'slug';",
        )
        lines = [l for l in out.splitlines() if l.strip()]
        return json.loads(lines[0]) if lines else None

    def _all_audit(self) -> list[dict[str, Any]]:
        out = self._psql(
            [],
            f"SELECT seq, slug, actor, action, reason, coalesce(before_state::text, ''), after_state::text, prev_hash, chain_hash, created_at::text "
            f"FROM {self.schema}.repo_intake_audit ORDER BY seq;",
        )
        rows: list[dict[str, Any]] = []
        for line in out.splitlines():
            if not line.strip():
                continue
            seq_s, slug, actor, action, reason, before_s, after_s, prev_h, chain_h, created_at = line.split("\x1f", 9)
            rows.append({
                "seq": int(seq_s),
                "slug": slug,
                "actor": actor,
                "action": action,
                "reason": reason,
                "before_state": json.loads(before_s) if before_s else None,
                "after_state": json.loads(after_s),
                "prev_hash": prev_h,
                "chain_hash": chain_h,
                "created_at": created_at,
            })
        return rows

    def audit_for(self, slug: str) -> list[dict[str, Any]]:
        return [a for a in self._all_audit() if a["slug"] == slug]

    def credential_refs(self) -> list[str]:
        return sorted({str(c["app_credential_ref"]) for c in self.list_all() if c.get("app_credential_ref")})

    def verify_audit_chain(self) -> bool:
        prev = "0" * 64
        for entry in self._all_audit():
            if entry.get("prev_hash") != prev:
                return False
            core = {k: entry[k] for k in ("seq", "slug", "actor", "action", "reason", "before_state", "after_state")}
            if entry.get("chain_hash") != _compute_chain_hash(prev, core):
                return False
            prev = entry["chain_hash"]
        return True

    def _insert_audit_row(
        self,
        *,
        slug: str,
        actor: str,
        action: str,
        reason: str,
        before_state: dict[str, Any] | None,
        after_state: dict[str, Any],
    ) -> None:
        all_rows = self._all_audit()
        prev_hash = all_rows[-1]["chain_hash"] if all_rows else "0" * 64
        next_seq = (all_rows[-1]["seq"] + 1) if all_rows else 1
        core = {
            "seq": next_seq,
            "slug": slug,
            "actor": actor,
            "action": action,
            "reason": reason,
            "before_state": before_state,
            "after_state": after_state,
        }
        chain_hash = _compute_chain_hash(prev_hash, core)
        before_json = json.dumps(before_state, sort_keys=True, separators=(",", ":")) if before_state is not None else ""
        after_json = json.dumps(after_state, sort_keys=True, separators=(",", ":"))
        sql = (
            f"INSERT INTO {self.schema}.repo_intake_audit"
            "(seq, slug, actor, action, reason, before_state, after_state, prev_hash, chain_hash) "
            "VALUES ((:'seq')::bigint, :'slug', :'actor', :'action', :'reason', "
            "NULLIF(:'before_json', '')::jsonb, (:'after_json')::jsonb, :'prev_hash', :'chain_hash');"
        )
        self._psql(
            [
                "-v", f"seq={next_seq}",
                "-v", f"slug={slug}",
                "-v", f"actor={actor}",
                "-v", f"action={action}",
                "-v", f"reason={reason}",
                "-v", f"before_json={before_json}",
                "-v", f"after_json={after_json}",
                "-v", f"prev_hash={prev_hash}",
                "-v", f"chain_hash={chain_hash}",
            ],
            sql,
        )

    def upsert(
        self,
        slug: str,
        payload: Mapping[str, Any],
        *,
        actor: str,
        expected_version: int | None = None,
        reason: str = "config_upsert",
    ) -> dict[str, Any]:
        clean = validate_repo_config_payload(payload)
        existing = self.get(slug)
        if existing is not None:
            cur_ver = int(existing["version"])
            if expected_version is not None and int(expected_version) != cur_ver:
                raise VersionConflictError(int(expected_version), cur_ver)
            new_ver = cur_ver + 1
            enabled = bool(existing["enabled"])
            action = "update"
        else:
            new_ver = 1
            enabled = False
            action = "create"

        after = {**clean, "slug": slug, "enabled": enabled, "version": new_ver}
        after_json = json.dumps(after, sort_keys=True, separators=(",", ":"))
        sql = (
            f"INSERT INTO {self.schema}.repo_intake_configs(slug, repo, source, enabled, version, config_json, updated_at) "
            "VALUES (:'slug', :'repo', :'source', (:'enabled')::boolean, (:'version')::integer, (:'cfg')::jsonb, NOW()) "
            "ON CONFLICT (slug) DO UPDATE SET repo = EXCLUDED.repo, source = EXCLUDED.source, "
            "enabled = EXCLUDED.enabled, version = EXCLUDED.version, config_json = EXCLUDED.config_json, updated_at = NOW();"
        )
        self._psql(
            [
                "-v", f"slug={slug}",
                "-v", f"repo={after['repo']}",
                "-v", f"source={after['source']}",
                "-v", f"enabled={'true' if enabled else 'false'}",
                "-v", f"version={new_ver}",
                "-v", f"cfg={after_json}",
            ],
            sql,
        )
        self._insert_audit_row(
            slug=slug, actor=actor, action=action, reason=reason, before_state=existing, after_state=after
        )
        return deepcopy(after)

    def set_state(
        self,
        slug: str,
        *,
        enabled: bool,
        reason: str,
        actor: str,
        expected_version: int,
    ) -> dict[str, Any]:
        existing = self.get(slug)
        if existing is None:
            raise KeyError(slug)
        if not str(reason or "").strip():
            raise ConfigValidationError("reason_required", "state transition requires a non-empty reason")
        cur_ver = int(existing["version"])
        if int(expected_version) != cur_ver:
            raise VersionConflictError(int(expected_version), cur_ver)

        new_ver = cur_ver + 1
        after = {**deepcopy(existing), "enabled": bool(enabled), "version": new_ver}
        after_json = json.dumps(after, sort_keys=True, separators=(",", ":"))
        self._psql(
            [
                "-v", f"slug={slug}",
                "-v", f"enabled={'true' if enabled else 'false'}",
                "-v", f"version={new_ver}",
                "-v", f"cfg={after_json}",
            ],
            f"UPDATE {self.schema}.repo_intake_configs SET enabled = (:'enabled')::boolean, "
            "version = (:'version')::integer, config_json = (:'cfg')::jsonb, updated_at = NOW() WHERE slug = :'slug';",
        )
        self._insert_audit_row(
            slug=slug,
            actor=actor,
            action="enable" if enabled else "pause",
            reason=str(reason).strip(),
            before_state=existing,
            after_state=after,
        )
        return deepcopy(after)


def seed_from_yaml_once(
    store: Any,
    yaml_repos: Sequence[Mapping[str, Any]],
    *,
    actor: str = "system-yaml-seed",
) -> dict[str, Any]:
    """Seed legacy kaneo repositories at most once when the store is empty."""
    if store.list_all():
        return {"seeded": 0, "skipped_non_empty": True}
    count = 0
    for item in yaml_repos:
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue
        store.upsert(slug, item, actor=actor, reason="yaml_bootstrap_seed")
        count += 1
    return {"seeded": count, "skipped_non_empty": False}


def load_runtime_intake_configs(
    store: Any,
    *,
    diagnostic_sink: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Read live intake configs per pass; fail closed (return []) on any store or chain error."""
    try:
        if not store.verify_audit_chain():
            if diagnostic_sink is not None:
                diagnostic_sink(mask("intake_config_store: audit hash chain verification failed; failing closed"))
            return []
        return list(store.list_all())
    except Exception as exc:
        if diagnostic_sink is not None:
            diagnostic_sink(mask(f"intake_config_store: unreachable ({type(exc).__name__}); failing closed"))
        return []


class IntakeConfigAPI:
    """RBAC + CSRF HTTP handler for /api/intake/config/* and /api/intake/credentials."""

    def __init__(self, store: Any) -> None:
        self._store = store

    def handle(
        self,
        method: str,
        path: str,
        *,
        actor: str,
        role: str,
        csrf_valid: bool = True,
        payload: Mapping[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        m = method.upper()
        if m == "GET":
            if role not in ("owner", "viewer"):
                return 403, {"code": "forbidden"}
            if path == "/api/intake/credentials":
                return 200, {"credentials": self._store.credential_refs()}
            if path == "/api/intake/config/repos":
                return 200, {"repos": self._store.list_all()}
            if path.startswith("/api/intake/config/repos/") and path.endswith("/audit"):
                slug = path[len("/api/intake/config/repos/") : -len("/audit")].strip("/")
                return 200, {"slug": slug, "items": self._store.audit_for(slug)}
            if path.startswith("/api/intake/config/repos/"):
                slug = path[len("/api/intake/config/repos/") :].strip("/")
                rec = self._store.get(slug)
                if rec is None:
                    return 404, {"code": "not_found"}
                return 200, rec
            return 404, {"code": "not_found"}

        if role != "owner":
            return 403, {"code": "forbidden"}
        if not csrf_valid:
            return 403, {"code": "csrf_invalid"}

        body = dict(payload or {})
        try:
            if m == "PUT" and path.startswith("/api/intake/config/repos/"):
                slug = path[len("/api/intake/config/repos/") :].strip("/")
                exp = body.get("expected_version")
                rec = self._store.upsert(
                    slug,
                    body,
                    actor=actor,
                    expected_version=int(exp) if exp is not None else None,
                    reason=str(body.get("reason") or "config_upsert"),
                )
                return 200, rec
            if m == "POST" and path.startswith("/api/intake/config/repos/") and path.endswith("/state"):
                slug = path[len("/api/intake/config/repos/") : -len("/state")].strip("/")
                rec = self._store.set_state(
                    slug,
                    enabled=bool(body.get("enabled")),
                    reason=str(body.get("reason") or ""),
                    actor=actor,
                    expected_version=int(body.get("expected_version", 0)),
                )
                return 200, rec
            return 404, {"code": "not_found"}
        except VersionConflictError as exc:
            return 409, {"code": "version_conflict", "expected": exc.expected, "actual": exc.actual}
        except ConfigValidationError as exc:
            return 422, {"code": exc.code, "message": mask(exc.message)}
        except KeyError:
            return 404, {"code": "not_found"}
