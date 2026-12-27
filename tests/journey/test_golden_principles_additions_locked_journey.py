"""Locked acceptance test for chief-orchestrator Golden Principles Additions
(RULE-DB-14 applicability, RULE-DB-07 addendum, RULE-SEC-10, RULE-SEC-11, RULE-K8S-01).
"""
from __future__ import annotations

import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SESSION_STATE_BAN = re.compile(
    r"\b(?:SET\s+LOCAL\s+app\.|LISTEN\s+[a-z_]+|NOTIFY\s+[a-z_]+|pg_advisory_lock\s*\()",
    re.IGNORECASE,
)


def _concat_matching(root: pathlib.Path, suffixes: tuple[str, ...]) -> str:
    if not root.is_dir():
        return ""
    parts: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix in suffixes:
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def test_rule_db_14_and_sec_11_applicability_adr_and_role_split() -> None:
    adrs = _concat_matching(REPO_ROOT / "docs" / "adr", (".md",))
    assert "RULE-DB-14" in adrs and "RULE-SEC-11" in adrs, (
        "RULE-DB-14/SEC-11: applicability ADR under docs/adr/ must record single-operator scope"
    )
    adrs_upper = adrs.upper()
    assert "FORCE ROW LEVEL SECURITY" in adrs_upper, (
        "RULE-DB-14: ADR must bind FORCE ROW LEVEL SECURITY if tenant-owned tables are added"
    )
    assert "NOSUPERUSER" in adrs_upper and "NOBYPASSRLS" in adrs_upper, (
        "RULE-DB-14: ADR must specify NOSUPERUSER and NOBYPASSRLS runtime role separation"
    )

    events_and_sql = (REPO_ROOT / "src" / "orchestrator" / "events.py").read_text(encoding="utf-8")
    events_and_sql += "\n" + _concat_matching(REPO_ROOT / "deploy", (".sql", ".sh"))
    assert "NOSUPERUSER" in events_and_sql.upper() and "NOBYPASSRLS" in events_and_sql.upper(), (
        "RULE-DB-14: chief_release DB setup must separate DDL owner from NOSUPERUSER NOBYPASSRLS DML role"
    )


def test_rule_db_07_addendum_tls_verify_full_and_pgbouncer_pooling() -> None:
    compose = (REPO_ROOT / "compose.yml").read_text(encoding="utf-8")
    cfg = (REPO_ROOT / "config" / "orchestrator.yaml").read_text(encoding="utf-8")
    deploy = _concat_matching(REPO_ROOT / "deploy", (".ini", ".yml", ".yaml", ".conf"))
    combined = f"{compose}\n{cfg}\n{deploy}"

    assert "verify-full" in combined or "SQL_TLS_ENABLE_HOST_VERIFICATION" in combined, (
        "RULE-DB-07 addendum: PostgreSQL TLS verify-full / host verification must be enforced"
    )
    assert "pool_mode" in combined, (
        "RULE-DB-07 addendum: PgBouncer pool_mode = transaction configuration required"
    )
    assert "max_prepared_statements" in combined or "prepareThreshold=0" in combined, (
        "RULE-DB-07 addendum: max_prepared_statements or prepareThreshold=0 required"
    )

    src_text = _concat_matching(REPO_ROOT / "src" / "orchestrator", (".py",))
    assert not SESSION_STATE_BAN.search(src_text), (
        "RULE-DB-07 addendum: runtime code must not use session-level SET/LISTEN/NOTIFY/pg_advisory_lock"
    )


def test_rule_sec_10_compliance_audit_and_rule_sec_11_tenant_guard() -> None:
    web_src = (REPO_ROOT / "src" / "orchestrator" / "web.py").read_text(encoding="utf-8")
    events_src = (REPO_ROOT / "src" / "orchestrator" / "events.py").read_text(encoding="utf-8")
    deploy_sql = _concat_matching(REPO_ROOT / "deploy", (".sql", ".conf", ".yml", ".yaml"))
    combined_lower = f"{web_src}\n{events_src}\n{deploy_sql}".lower()

    has_pgaudit_or_unauth_audit = "pgaudit" in combined_lower or (
        "auditaction" in combined_lower and "unauthorized" in web_src.lower()
    )
    assert has_pgaudit_or_unauth_audit, (
        "RULE-SEC-10: pgAudit extension or compliance audit hook logging unauthorized web access is required"
    )

    assert "X-Tenant-Id" in web_src or "x-tenant-id" in web_src.lower(), (
        "RULE-SEC-11: src/orchestrator/web.py must reject unsolicited/malformed X-Tenant-Id fail-closed with 403"
    )


def test_rule_k8s_01_compose_images_pinned_by_sha256_digest() -> None:
    compose = (REPO_ROOT / "compose.yml").read_text(encoding="utf-8")
    image_lines = [
        line.strip()
        for line in compose.splitlines()
        if line.strip().startswith("image:")
    ]
    assert image_lines, "compose.yml must declare service images"
    unpinned = [line for line in image_lines if "@sha256:" not in line]
    assert not unpinned, f"RULE-K8S-01: unpinned compose.yml images without @sha256: digest: {unpinned}"
