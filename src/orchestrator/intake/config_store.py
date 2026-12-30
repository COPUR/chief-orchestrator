"""PLT-750 (UC-PLT-750): Runtime per-repo intake config store with hash-chained audit and RBAC/CSRF API.

Supports in-memory, append-only file, and Postgres schema definitions without Redis or new runtime
dependencies. Every configuration mutation writes an append-only SHA-256 hash-chained audit entry.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import pathlib
import re
from typing import Any, Mapping, Sequence

from ..mask import mask as _mask

SCHEMA_NAME = "intake_config"
VALID_SOURCES = frozenset({"github", "kaneo", "jira", "figma", "chat", "mcp"})
VALID_STATES = frozenset({"active", "paused", "disabled"})
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SECRET_RE = re.compile(r"(?:ghp_|gho_|ghs_|github_pat_|glpat-|sk-|AIza[0-9A-Za-z\-_]{12,}|-----BEGIN )")


class IntakeConfigStoreError(RuntimeError):
    """Base error for runtime intake config store operations."""


class ConfigValidationError(ValueError):
    """Raised when a repo intake config payload violates schema or security constraints."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class VersionConflictError(RuntimeError):
    """Raised on optimistic concurrency version mismatch."""

    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(f"version conflict: expected {expected}, actual {actual}")
        self.expected = expected
        self.actual = actual


def _now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def build_schema_sql(schema: str = SCHEMA_NAME) -> str:
    """Return DDL for Postgres repo_configs and append-only hash-chained repo_config_audit tables."""
    if not re.match(r"^[a-z_][a-z0-9_]*$", schema):
        raise ValueError(f"unsafe schema name: {schema!r}")
    return f"""
CREATE SCHEMA IF NOT EXISTS {schema};
CREATE TABLE IF NOT EXISTS {schema}.repo_configs (
  slug TEXT PRIMARY KEY,
  version INTEGER NOT NULL DEFAULT 1,
  state TEXT NOT NULL DEFAULT 'active',
  payload JSONB NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS {schema}.repo_config_audit (
  seq BIGSERIAL PRIMARY KEY,
  slug TEXT NOT NULL,
  action TEXT NOT NULL,
  actor TEXT NOT NULL,
  version INTEGER NOT NULL,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL,
  snapshot JSONB NOT NULL
);
CREATE OR REPLACE FUNCTION {schema}.no_audit_mutation() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'append-only: % is forbidden on repo_config_audit', TG_OP; END $$;
DROP TRIGGER IF EXISTS trg_no_audit_mutation ON {schema}.repo_config_audit;
CREATE TRIGGER trg_no_audit_mutation BEFORE UPDATE OR DELETE ON {schema}.repo_config_audit
  FOR EACH ROW EXECUTE FUNCTION {schema}.no_audit_mutation();
""".strip()


def _compute_chain_hash(prev_hash: str, entry_core: Mapping[str, Any]) -> str:
    canon = json.dumps(dict(entry_core), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256((prev_hash + canon).encode("utf-8")).hexdigest()


def _check_no_inline_secret(val: Any, field: str) -> None:
    if isinstance(val, str) and _SECRET_RE.search(val):
        raise ConfigValidationError("inline_secret_forbidden", f"{field} must reference a credential name, not a secret")


def validate_repo_config_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize a per-repo runtime intake configuration payload."""
    if not isinstance(payload, Mapping):
        raise ConfigValidationError("invalid_payload", "payload must be a JSON object")

    slug = str(payload.get("slug") or "").strip().lower()
    if not _SLUG_RE.match(slug):
        raise ConfigValidationError("invalid_slug", f"invalid slug {slug!r}")

    repo = str(payload.get("repo") or "").strip()
    if not _REPO_RE.match(repo):
        raise ConfigValidationError("invalid_repo", f"repo must be owner/name, got {repo!r}")

    source = str(payload.get("source") or "kaneo").strip().lower()
    if source not in VALID_SOURCES:
        raise ConfigValidationError("invalid_source", f"unsupported source {source!r}")

    state = str(payload.get("state") or "active").strip().lower()
    if state not in VALID_STATES:
        raise ConfigValidationError("invalid_state", f"unsupported state {state!r}")

    chief = str(payload.get("chief") or "PLT").strip().upper()
    ready_label = str(payload.get("ready_label") or "ready-for-agent").strip()
    cred_ref = str(payload.get("app_credential_ref") or "").strip()
    _check_no_inline_secret(cred_ref, "app_credential_ref")
    _check_no_inline_secret(ready_label, "ready_label")

    raw_trusted = payload.get("trusted_actors") or []
    if not isinstance(raw_trusted, (list, tuple)):
        raise ConfigValidationError("invalid_trusted_actors", "trusted_actors must be a list")
    trusted_actors = sorted({str(a).strip().lower() for a in raw_trusted if str(a).strip()})

    out: dict[str, Any] = {
        "slug": slug,
        "repo": repo,
        "chief": chief,
        "source": source,
        "state": state,
        "ready_label": ready_label,
        "public_repo": bool(payload.get("public_repo", False)),
        "trusted_actors": trusted_actors,
        "app_credential_ref": cred_ref,
    }
    if isinstance(payload.get("status_labels"), Mapping):
        out["status_labels"] = {str(k): str(v) for k, v in payload["status_labels"].items()}
    if isinstance(payload.get("coverage_ratchet"), Mapping):
        out["coverage_ratchet"] = dict(payload["coverage_ratchet"])
    return out


class InMemoryIntakeConfigStore:
    """In-memory per-repo intake config store with optimistic locking and SHA-256 hash-chained audit."""

    def __init__(self) -> None:
        self._repos: dict[str, dict[str, Any]] = {}
        self._audit: list[dict[str, Any]] = []

    def list_all(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(self._repos[k]) for k in sorted(self._repos)]

    def get(self, slug: str) -> dict[str, Any] | None:
        rec = self._repos.get(str(slug).strip().lower())
        return copy.deepcopy(rec) if rec is not None else None

    def audit_for(self, slug: str) -> list[dict[str, Any]]:
        norm = str(slug).strip().lower()
        return [copy.deepcopy(e) for e in self._audit if e["slug"] == norm]

    def credential_refs(self) -> list[str]:
        return sorted({r["app_credential_ref"] for r in self._repos.values() if r.get("app_credential_ref")})

    def _append_audit(self, *, slug: str, action: str, actor: str, version: int, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        prev_hash = self._audit[-1]["hash"] if self._audit else ("0" * 64)
        core = {
            "seq": len(self._audit) + 1,
            "slug": slug,
            "action": action,
            "actor": _mask(str(actor or "system")),
            "version": int(version),
            "ts": _now_utc(),
            "prev_hash": prev_hash,
            "snapshot": copy.deepcopy(dict(snapshot)),
        }
        entry = {**core, "hash": _compute_chain_hash(prev_hash, core)}
        self._audit.append(entry)
        return copy.deepcopy(entry)

    def verify_audit_chain(self) -> bool:
        prev = "0" * 64
        for entry in self._audit:
            if entry.get("prev_hash") != prev:
                return False
            core = {k: v for k, v in entry.items() if k != "hash"}
            if _compute_chain_hash(prev, core) != entry.get("hash"):
                return False
            prev = str(entry["hash"])
        return True

    def upsert(
        self,
        slug: str,
        payload: Mapping[str, Any],
        *,
        actor: str,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        norm_slug = str(slug).strip().lower()
        merged = {**dict(payload), "slug": norm_slug}
        validated = validate_repo_config_payload(merged)
        cur = self._repos.get(norm_slug)
        cur_ver = int(cur["version"]) if cur is not None else 0
        if expected_version is not None and int(expected_version) != cur_ver:
            raise VersionConflictError(int(expected_version), cur_ver)
        new_ver = cur_ver + 1
        rec = {**validated, "version": new_ver, "updated_at": _now_utc(), "updated_by": _mask(str(actor or "system"))}
        self._repos[norm_slug] = rec
        self._append_audit(slug=norm_slug, action="upsert", actor=actor, version=new_ver, snapshot=rec)
        return copy.deepcopy(rec)

    def set_state(
        self,
        slug: str,
        state: str,
        *,
        actor: str,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        norm_slug = str(slug).strip().lower()
        norm_state = str(state or "").strip().lower()
        if norm_state not in VALID_STATES:
            raise ConfigValidationError("invalid_state", f"unsupported state {state!r}")
        cur = self._repos.get(norm_slug)
        if cur is None:
            raise IntakeConfigStoreError(f"unknown repo slug {norm_slug!r}")
        cur_ver = int(cur["version"])
        if expected_version is not None and int(expected_version) != cur_ver:
            raise VersionConflictError(int(expected_version), cur_ver)
        new_ver = cur_ver + 1
        rec = {**cur, "state": norm_state, "version": new_ver, "updated_at": _now_utc(), "updated_by": _mask(str(actor or "system"))}
        self._repos[norm_slug] = rec
        self._append_audit(slug=norm_slug, action=f"state:{norm_state}", actor=actor, version=new_ver, snapshot=rec)
        return copy.deepcopy(rec)


def seed_from_yaml_once(
    store: Any,
    yaml_repos: Sequence[Mapping[str, Any]],
    *,
    actor: str = "bootstrap",
) -> list[str]:
    """Idempotently seed missing repositories from YAML into the runtime config store."""
    seeded: list[str] = []
    for entry in yaml_repos:
        if not isinstance(entry, Mapping):
            continue
        slug = str(entry.get("slug") or "").strip().lower()
        if not slug or store.get(slug) is not None:
            continue
        store.upsert(slug, entry, actor=actor, expected_version=0)
        seeded.append(slug)
    return seeded


def load_runtime_intake_configs(store: Any) -> list[dict[str, Any]]:
    """Return all configured runtime repo records sorted by slug."""
    return list(store.list_all())


class IntakeConfigAPI:
    """RBAC + CSRF HTTP route handler for /api/intake/config/* and /api/intake/credentials."""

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
        m = str(method).upper()
        p = str(path).rstrip("/")
        norm_role = str(role or "").strip().lower()

        if m == "GET":
            if norm_role not in ("viewer", "release-manager", "owner", "orchestrator"):
                return 403, {"code": "forbidden", "error": "intake.config.read role required"}
            if p == "/api/intake/credentials":
                return 200, {"credentials": self._store.credential_refs()}
            if p == "/api/intake/config/repos":
                return 200, {"repos": self._store.list_all()}
            if p.startswith("/api/intake/config/repos/") and p.endswith("/audit"):
                slug = p[len("/api/intake/config/repos/") : -len("/audit")].strip("/")
                return 200, {"slug": slug, "audit": self._store.audit_for(slug)}
            if p.startswith("/api/intake/config/repos/"):
                slug = p[len("/api/intake/config/repos/") :].strip("/")
                rec = self._store.get(slug)
                return (200, rec) if rec is not None else (404, {"code": "not_found"})
            return 404, {"code": "not_found"}

        if not csrf_valid:
            return 403, {"code": "csrf_required", "error": "valid CSRF token required"}
        if norm_role != "owner":
            return 403, {"code": "forbidden", "error": "owner role required"}

        body = dict(payload or {})
        try:
            if m == "PUT" and p.startswith("/api/intake/config/repos/"):
                slug = p[len("/api/intake/config/repos/") :].strip("/")
                exp = body.get("expected_version")
                rec = self._store.upsert(slug, body, actor=actor, expected_version=exp)
                return 200, rec
            if m == "POST" and p.startswith("/api/intake/config/repos/") and p.endswith("/state"):
                slug = p[len("/api/intake/config/repos/") : -len("/state")].strip("/")
                rec = self._store.set_state(
                    slug,
                    str(body.get("state") or ""),
                    actor=actor,
                    expected_version=body.get("expected_version"),
                )
                return 200, rec
        except ConfigValidationError as exc:
            return 422, {"code": exc.code, "error": str(exc)}
        except VersionConflictError as exc:
            return 409, {"code": "version_conflict", "error": str(exc)}
        except IntakeConfigStoreError as exc:
            return 404, {"code": "not_found", "error": str(exc)}

        return 404, {"code": "not_found"}
