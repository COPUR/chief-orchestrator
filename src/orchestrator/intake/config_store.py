"""Runtime per-repository intake configuration store, append-only hash-chained audit, and RBAC/CSRF API.

Trace: UC-PLT-132 / PLT-FS-83 / PLT-F182 (PLT-249).
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any, Callable, Iterable, Mapping

VALID_SOURCES = frozenset({"kaneo", "github"})
MIN_COVERAGE_FLOOR = 85.0
_SAFE_CRED_REF_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,63}$")
_RAW_SECRET_RE = re.compile(r"(?:gh[pousr]_|github_pat_|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{12,})", re.I)
_LITERAL_MODEL_RE = re.compile(r"\b(?:gemini-[0-9a-z.\-]+|gpt-[0-9]|claude-[0-9]|o[13]-)\b", re.I)

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS chief_intake_cfg;

CREATE TABLE IF NOT EXISTS chief_intake_cfg.repo_intake_configs (
    slug TEXT PRIMARY KEY,
    repo TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL CHECK (source IN ('kaneo', 'github')),
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    coverage_floor DOUBLE PRECISION NOT NULL DEFAULT 85.0 CHECK (coverage_floor >= 85.0),
    golden_principles_required BOOLEAN NOT NULL DEFAULT TRUE CHECK (golden_principles_required = TRUE),
    tests_required BOOLEAN NOT NULL DEFAULT TRUE CHECK (tests_required = TRUE),
    review_gate_required BOOLEAN NOT NULL DEFAULT TRUE CHECK (review_gate_required = TRUE),
    config_json JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS chief_intake_cfg.repo_intake_audit (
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

CREATE OR REPLACE FUNCTION chief_intake_cfg.block_audit_mutation()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'repo_intake_audit is append-only; UPDATE and DELETE are forbidden';
END;
$$;

DROP TRIGGER IF EXISTS trg_block_audit_mutation ON chief_intake_cfg.repo_intake_audit;
CREATE TRIGGER trg_block_audit_mutation
BEFORE UPDATE OR DELETE ON chief_intake_cfg.repo_intake_audit
FOR EACH ROW EXECUTE FUNCTION chief_intake_cfg.block_audit_mutation();
""".strip()


class ConfigValidationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class VersionConflictError(RuntimeError):
    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(f"version conflict: expected {expected}, actual {actual}")
        self.code = "version_conflict"


def validate_repo_config_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate schema invariants: source, immutable gates, role-based models, and named credential refs."""
    source = str(payload.get("source") or "").strip().lower()
    if source not in VALID_SOURCES:
        raise ConfigValidationError("invalid_source", f"source must be one of {sorted(VALID_SOURCES)}")

    cov = float(payload.get("coverage_floor", MIN_COVERAGE_FLOOR))
    if cov < MIN_COVERAGE_FLOOR:
        raise ConfigValidationError("immutable_gate_violation", "coverage_floor cannot be below 85.0")
    for gate_key in ("golden_principles_required", "tests_required", "review_gate_required"):
        if payload.get(gate_key, True) is not True:
            raise ConfigValidationError("immutable_gate_violation", f"{gate_key} cannot be disabled")

    for role_key in ("drafter_role_profile", "reviewer_role_profile", "implementer_role_profile"):
        val = str(payload.get(role_key) or "").strip()
        if val and _LITERAL_MODEL_RE.search(val):
            raise ConfigValidationError("invalid_role_profile", f"{role_key} must use a provider-agnostic role profile")

    for cred_key in ("app_credential_ref", "project_credential_ref"):
        val = str(payload.get(cred_key) or "").strip()
        if not val:
            continue
        if _RAW_SECRET_RE.search(val) or not _SAFE_CRED_REF_RE.fullmatch(val):
            raise ConfigValidationError("raw_secret_rejected", f"{cred_key} must be a safe named credential reference")

    return {
        "repo": str(payload.get("repo") or "").strip(),
        "source": source,
        "board_number": payload.get("board_number"),
        "issues_enabled": bool(payload.get("issues_enabled", False)),
        "chief": str(payload.get("chief") or "PLT").strip().upper(),
        "app_credential_ref": str(payload.get("app_credential_ref") or "").strip(),
        "project_credential_ref": str(payload.get("project_credential_ref") or "").strip(),
        "drafter_role_profile": str(payload.get("drafter_role_profile") or "role:drafter-standard").strip(),
        "coverage_floor": cov,
        "golden_principles_required": True,
        "tests_required": True,
        "review_gate_required": True,
    }


def _compute_chain_hash(prev_hash: str, record_core: Mapping[str, Any]) -> str:
    raw = prev_hash + "|" + json.dumps(record_core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class InMemoryIntakeConfigStore:
    """Versioned repo intake config store with append-only SHA-256 hash-chained audit trail."""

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
        refs: set[str] = set()
        for cfg in self._configs.values():
            for key in ("app_credential_ref", "project_credential_ref"):
                if cfg.get(key):
                    refs.add(str(cfg[key]))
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
            core = {
                "seq": entry["seq"],
                "slug": entry["slug"],
                "actor": entry["actor"],
                "action": entry["action"],
                "reason": entry["reason"],
                "before_state": entry["before_state"],
                "after_state": entry["after_state"],
            }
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
            raise KeyError(f"unknown repo slug: {slug}")
        cur_ver = int(existing["version"])
        if int(expected_version) != cur_ver:
            raise VersionConflictError(int(expected_version), cur_ver)
        if not (reason or "").strip():
            raise ConfigValidationError("missing_reason", "state change requires a non-empty reason")
        before = deepcopy(existing)
        after = {**before, "enabled": bool(enabled), "version": cur_ver + 1}
        self._configs[slug] = deepcopy(after)
        self._append_audit(
            slug=slug,
            actor=actor,
            action="enable" if enabled else "pause",
            reason=reason.strip(),
            before_state=before,
            after_state=after,
        )
        return deepcopy(after)


def seed_from_yaml_once(
    store: InMemoryIntakeConfigStore,
    yaml_repos: Iterable[Mapping[str, Any]],
    *,
    actor: str = "system-yaml-seed",
) -> dict[str, int]:
    """Seed legacy kaneo repositories once only when the store is empty."""
    if store.list_all():
        return {"seeded": 0}
    count = 0
    for item in yaml_repos:
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue
        store.upsert(slug, item, actor=actor, reason="initial_yaml_seed")
        count += 1
    return {"seeded": count}


def load_runtime_intake_configs(
    store: Any,
    *,
    diagnostic_sink: Callable[[str], Any] | None = None,
) -> list[dict[str, Any]]:
    """Per-pass live DB reader: fails closed (returns []) on any store or audit-chain error."""
    try:
        if not store.verify_audit_chain():
            if callable(diagnostic_sink):
                diagnostic_sink("intake_config_store_audit_chain_invalid: failing closed")
            return []
        return list(store.list_all())
    except Exception as exc:
        if callable(diagnostic_sink):
            diagnostic_sink(f"intake_config_store_unavailable: {type(exc).__name__}")
        return []


class IntakeConfigAPI:
    """RBAC + CSRF HTTP router for /api/intake/config/* and /api/intake/credentials."""

    def __init__(self, store: InMemoryIntakeConfigStore) -> None:
        self.store = store

    def handle(
        self,
        method: str,
        path: str,
        *,
        actor: str,
        role: str,
        csrf_valid: bool = False,
        payload: Mapping[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        m = method.upper()
        r = role.strip().lower()
        if r not in ("owner", "viewer"):
            return 403, {"code": "forbidden", "detail": "unknown role"}

        if m in ("PUT", "POST"):
            if r != "owner":
                return 403, {"code": "forbidden", "detail": "owner role required"}
            if not csrf_valid:
                return 403, {"code": "csrf_invalid", "detail": "missing or invalid CSRF token"}

        if m == "GET" and path == "/api/intake/credentials":
            return 200, {"credentials": self.store.credential_refs()}
        if m == "GET" and path == "/api/intake/config/repos":
            return 200, {"items": self.store.list_all()}

        m_repo = re.fullmatch(r"/api/intake/config/repos/([a-zA-Z0-9._-]+)", path)
        if m_repo:
            slug = m_repo.group(1)
            if m == "GET":
                item = self.store.get(slug)
                return (200, item) if item is not None else (404, {"code": "not_found"})
            if m == "PUT":
                body = payload or {}
                try:
                    saved = self.store.upsert(
                        slug,
                        body,
                        actor=actor,
                        expected_version=body.get("expected_version"),
                    )
                    return 200, saved
                except VersionConflictError as exc:
                    return 409, {"code": exc.code, "detail": str(exc)}
                except ConfigValidationError as exc:
                    return 422, {"code": exc.code, "detail": str(exc)}

        m_state = re.fullmatch(r"/api/intake/config/repos/([a-zA-Z0-9._-]+)/state", path)
        if m_state and m == "POST":
            slug = m_state.group(1)
            body = payload or {}
            try:
                updated = self.store.set_state(
                    slug,
                    enabled=bool(body.get("enabled")),
                    reason=str(body.get("reason") or ""),
                    actor=actor,
                    expected_version=int(body.get("expected_version", 0)),
                )
                return 200, updated
            except VersionConflictError as exc:
                return 409, {"code": exc.code, "detail": str(exc)}
            except ConfigValidationError as exc:
                return 422, {"code": exc.code, "detail": str(exc)}
            except KeyError:
                return 404, {"code": "not_found"}

        m_audit = re.fullmatch(r"/api/intake/config/repos/([a-zA-Z0-9._-]+)/audit", path)
        if m_audit and m == "GET":
            return 200, {"items": self.store.audit_for(m_audit.group(1))}

        return 404, {"code": "not_found"}
