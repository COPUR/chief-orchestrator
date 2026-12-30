"""Locked journey (UC-PLT-86 / PLT-FS-37 / PLT-F131): Golden principles gap addition (owner rules file, 25 Dec 2026 19:03 TSI).

Copy byte-for-byte to tests/journey/test_golden_principles_gap_addition_locked_journey.py (chmod 444).
Never edit, skip, xfail, or weaken this file.

Approval record:
- owner, 19:03 TSI, chat (25 Dec 2026): "Golden principles da farkları bul ve ekle"
  with rules file attached (457 lines, sha256 be12964ffd4291fae2fae76eea97ffd700d3ee05283a0e6f9973926e2f391b0c).
- Earlier owner decisions that still apply: 25 Dec 12:05 TSI canonical v4.0 modules are never
  re-merged or re-worded; 25 Dec 12:23 TSI RULE-DB-13 stays CRITICAL and the owner's banking
  locking rule is sufficient, so no extra locking rule is added.

Contract enforced by this locked test (repo root = parents[2] of this file):
1. Additions ONLY (no existing canonical v4.0 rule line changed, re-worded, re-ordered, or re-merged):
   - policy/golden-principles/modules/10-db-jpa.md:
     * All 44 existing body lines from baseline 1597e35 remain verbatim and in order (including
       RULE-DB-07 [BLOCKER] and RULE-DB-13 [CRITICAL]).
     * Appended section "Additions (owner file, 25 Dec 2026 19:03 TSI)" adds:
       - [BLOCKER][RULE-DB-14] (source alias RULE-MT-08): separate migration (DDL owner) and
         runtime (DML) roles with NOSUPERUSER and NOBYPASSRLS; tenant tables ENABLE and FORCE
         ROW LEVEL SECURITY; policy USING and WITH CHECK fail-closed via
         NULLIF(current_setting('app.current_tenant', true), '')::uuid; never string-built
         SET LOCAL, use parameterized SELECT set_config('app.current_tenant', $1, true) inside an
         open transaction (including read-only transactions); keep explicit WHERE tenant_id = $1
         for composite (tenant_id, ...) indexes; composite (tenant_id, id) primary keys and
         composite foreign keys rejecting cross-tenant references at schema level.
       - "Addendum to RULE-DB-07 (owner file, 25 Dec 2026 19:03 TSI)" (severity of RULE-DB-07
         unchanged at BLOCKER): behind PgBouncer in transaction pooling mode, tenant/session state
         only transaction-local; avoid session-level SET, LISTEN/NOTIFY, and session advisory
         locks; prepared-statement compatibility (PgBouncer 1.21+ max_prepared_statements or
         prepareThreshold=0); server TLS verify-full.
   - policy/golden-principles/modules/40-security-oidc-k8s.md:
     * All 19 existing body lines from baseline 1597e35 remain verbatim and in order.
     * Appended section "Additions (owner file, 25 Dec 2026 19:03 TSI)" adds:
       - [CRITICAL][RULE-SEC-10]: compliance audit trail enabling PostgreSQL pgAudit extension or
         ORM audit hooks to trace unauthorized access and data changes (GDPR, HIPAA, SOC 2). Does
         not repeat the export role check (RULE-SEC-06) or CSV writer (RULE-DB-08).
       - [BLOCKER][RULE-SEC-11]: tenant resolution using signed IAM tenant_id claim when present,
         else X-Tenant-Id header only after checking active membership of (provider, subject_id)
         in that tenant; reject malformed tenant ids and non-members with 403; request tenant
         context is fail-closed when absent and cleared after the request (no thread-pool leak).
   - Modules 00-core-governance.md, 20-go-rust-async.md, 30-kafka-rabbitmq-redis.md are unchanged.
2. Exclusions:
   - RULE-CONC-07 (held for owner decision as a locking rule) and RULE-CONC-08 (covered by
     RULE-CONC-06 [BLOCKER]) are absent from all canonical modules, rules-index.yaml, and
     generated outputs.
   - No new 50-* module, no .cursor-only rule file, no sync-ai-rules.sh (DEC-03/DEC-04).
3. Metadata, decision log, source archival, and line-by-line traceability:
   - Front-matter severity maps in 10-db-jpa.md and 40-security-oidc-k8s.md list the new IDs
     with exact severities (RULE-DB-14: BLOCKER, RULE-DB-07: BLOCKER, RULE-DB-13: CRITICAL;
     RULE-SEC-10: CRITICAL, RULE-SEC-11: BLOCKER).
   - policy/golden-principles/rules-index.yaml lists RULE-DB-14 (BLOCKER, alias RULE-MT-08),
     RULE-SEC-10 (CRITICAL), RULE-SEC-11 (BLOCKER); keeps RULE-DB-07 BLOCKER and RULE-DB-13
     CRITICAL; excludes RULE-CONC-07 and RULE-CONC-08.
   - policy/golden-principles/DECISION-LOG.md records DEC-15 with the 19:03 TSI request, the
     additions, held RULE-CONC-07, and covered RULE-CONC-08.
   - Owner rules file stored unchanged under policy/golden-principles/sources/ (457 lines, exact
     sha256 recorded in SOURCES.sha256), every line 1..457 ledgered in traceability.csv with exact
     excerpt_sha256_16 and delta_status in {covered, added, held-for-owner-decision} for normative
     rows (keeping the status column compatible with PLT-171's locked journey test so PLT-171 stays
     unchanged and green), summarized in TRACEABILITY.md, and accepted by validate_traceability.
4. Generator, skills, and gates (orchestrator.golden_principles):
   - generate() and resolve_skill_set() propagate RULE-DB-14, RULE-DB-07 addendum, RULE-SEC-10,
     and RULE-SEC-11 into provider-agnostic skill/rule outputs with zero model names and zero
     excluded rules.
   - evaluate_gate(gate, changes, findings_extra=None) detects BLOCKER violations of RULE-DB-14
     (string-built SET LOCAL app.current_tenant or BYPASSRLS/SUPERUSER runtime role) and
     RULE-SEC-11 (unverified X-Tenant-Id assigned to TenantContext without membership check or
     missing TenantContext.clear() in finally), keeps clean RLS/tenant code green, and keeps any
     open BLOCKER red.
"""
from __future__ import annotations

import csv
import hashlib
import importlib
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY = REPO_ROOT / "policy" / "golden-principles"
MODULES_DIR = POLICY / "modules"

OWNER_FILE_SHA256 = "be12964ffd4291fae2fae76eea97ffd700d3ee05283a0e6f9973926e2f391b0c"
OWNER_FILE_LINE_COUNT = 457
OWNER_KEY_LINE_HASHES = {
    4: "038cb05d8a1eec3c",
    5: "0d7ff34afd6aee73",
    6: "fa5cca0439258d5e",
    451: "0d51e0be2fa874d4",
    452: "85436fbf542361cd",
    453: "b0bd93004fec281a",
    454: "06609b8e4cda072b",
    455: "ff75565dc78e52db",
}

ADDITIONS_MARKER = "Additions (owner file, 25 Dec 2026 19:03 TSI)"
DB07_ADDENDUM_MARKER = "Addendum to RULE-DB-07 (owner file, 25 Dec 2026 19:03 TSI)"
DB07_ORIGINAL_LINE_HASH = "d1d8388a72fac4f4"
DB13_ORIGINAL_LINE_HASH = "9fd87be9acf463a4"

CANONICAL_MODULES = (
    "00-core-governance.md",
    "10-db-jpa.md",
    "20-go-rust-async.md",
    "30-kafka-rabbitmq-redis.md",
    "40-security-oidc-k8s.md",
)

UNTOUCHED_MODULE_SHA256 = {
    "00-core-governance.md": "c91f9336a6cf2f79574315e14667023aa0d6d189c434c9fa2464c82d12d4bd2b",
    "20-go-rust-async.md": "1fc059201811538905b45d13ead538be515bbc893e25c13a7b611f02117815ec",
    "30-kafka-rabbitmq-redis.md": "6e8f038880da4a600675cb358badfde22f130b790faae5d85e3cd7f4b22bbc3c",
}

BASELINE_BODY_LINE_HASHES = {
    "00-core-governance.md": [
        "75441ce48ef67bbe", "e3b0c44298fc1c14", "47af8b1dfe03c9dc", "d062b7bae8cd9a4a",
        "a88f9c8486f7995d", "5516bbd6539a4de8", "23e49663c0eeaf39", "e3b0c44298fc1c14",
        "064216442e1e6b50", "9f36def1d50df0b4", "7a6f185b88943d2b", "56520e4094b258fb",
        "7c7a3b1c84e2c091", "49f8e4c28d63454f", "e3b0c44298fc1c14", "324526521db15329",
        "cdd514b1651c0044", "01f64d9d4123725f", "f510715050918994", "03a160409a44dcc8",
        "e3b0c44298fc1c14", "123817bf63e1c1de", "a37e712eb2338034", "e3b0c44298fc1c14",
        "b5787c92519e275c",
    ],
    "10-db-jpa.md": [
        "7092a2599eb0cc1b", "a2e46be1545985c5", "253c18184a4fcec5", "94b2559522126368",
        "ed4e30a1b700822f", "858fc2b48bee28ef", "6e0008bd33185b21", "44d6e5caf72cd328",
        "d705ea08c1f0f329", "06c230106b48788f", "fe7d157dbdb6b7f9", "8f543cc5cc62a0ea",
        "c3e5df8adbc7b9c5", "d8721aad26a0fb35", "8ab4e3b911b791fd", "679808e459151992",
        "9932e1b824b9093f", "1ab68821a5fde4e6", "f1f9071e6b508691", "f985a4e3d4ad61c8",
        "6038325d698c2025", "62fa794980ccf9eb", "478d83f3f886373e", "dca5f0b211e61b53",
        "d1d8388a72fac4f4", "60c4355fc4e7aaba", "e3b0c44298fc1c14", "b81854df1d3f3f9d",
        "2517664c9f52d7ab", "e3b0c44298fc1c14", "6e6199ad0c576b94", "cdfb07f525cff786",
        "3c823b4fc8da0c04", "ba2741cdc28157ed", "6a1a817e8cbf5ddd", "e3b0c44298fc1c14",
        "6b2c984c5774222f", "6fb94fb7beb98121", "804b9843d0f9e623", "2c4357ef4cb7b868",
        "70f8e56520abb963", "e3b0c44298fc1c14", "9c4a98b468cdbd8d", "9fd87be9acf463a4",
    ],
    "20-go-rust-async.md": [
        "1466f2d2aaa79556", "cf1a8ee49b49fb4d", "5d23ac34cfd89702", "d118f56c34e2bae4",
        "66f275d5d47d2e76", "ee6dff8dc60a77f2", "01aead82e02b5d83", "47e6af278fb2fb1c",
        "78ea742ba9f6474e", "dcc884a1fcaeb050", "2e3f20b907a6695b", "8f151875b09e5882",
        "5b3539cfe4f3c613", "35d48bae7d913f5f", "bfd0e34a79259fc1", "2dc37829425b48dd",
        "3f4195ef1f85e69e", "69916927e5a5e7b1", "6d50e69358659df1", "cda3d5f5789f4a4c",
    ],
    "30-kafka-rabbitmq-redis.md": [
        "e2a72072c4e7b4fd", "ed0591048ba81585", "3735c3db998cea12", "49e82c49efe54c7f",
        "2d7937db4bc21e0a", "f3fcf7d804753379", "e784bf627096c833", "76a9ee6b4151d25f",
        "9c68f6591f19e180", "0b18ca26f72e382a", "73625fdbaeffa284", "935950706fb2a625",
        "9465a021676cfdd0", "3071f740dcdfea8c", "158c173a90cfec8a", "026247fc728cb73d",
        "769ddac4a3530764", "ddfb247a48c4977a", "b2144ff8ef46b6a7", "35f72c1865151ec7",
    ],
    "40-security-oidc-k8s.md": [
        "92d43c596db61a4f", "896b603dcc8d1410", "fe8c512711edc845", "2c37de9b8e1841b3",
        "1c18ffb9cf9ff09e", "63382e037145d4cf", "d9db0150256a231c", "da5b96926c14b54e",
        "6d907dd6cb4a2a2e", "56156a4bdc64d2ee", "a25ef4f9d5cacdeb", "f79af64923eb54b8",
        "f5ad0c65844cda38", "38190e95b3313d03", "ae89191f892ece6d", "7e786226b084062c",
        "500109ffe5da54e0", "76814fa768fa218d", "cc7fdec3f3534389",
    ],
}

FINDING_RE = re.compile(r"^\[(BLOCKER|CRITICAL|STANDARD)\]\[RULE-[A-Z0-9]+-[0-9]+\] [^:\s]+:\d+ .+")
MODEL_NAME_RE = re.compile(r"gemini-[0-9a-z.\-]+|gpt-[0-9]|claude-[0-9]", re.I)


def _gp():
    try:
        return importlib.import_module("orchestrator.golden_principles")
    except ModuleNotFoundError as exc:
        pytest.fail(f"orchestrator.golden_principles not available: {exc}")


def _load_yaml(text: str):
    try:
        yaml = importlib.import_module("yaml")
    except ModuleNotFoundError as exc:
        pytest.fail(f"PyYAML required to parse golden-principles metadata: {exc}")
    return yaml.safe_load(text)


def _read_text(path: Path) -> str:
    assert path.is_file(), f"missing required file: {path.relative_to(REPO_ROOT)}"
    return path.read_text(encoding="utf-8")


def _lines(text: str) -> list[str]:
    ls = text.split("\n")
    if ls and ls[-1] == "":
        ls = ls[:-1]
    return ls


def _h16(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8")).hexdigest()[:16]


def _split_front_matter(text: str) -> tuple[dict, str]:
    assert text.startswith("---"), "module must begin with YAML front matter"
    parts = text.split("---", 2)
    assert len(parts) == 3, "malformed YAML front matter"
    fm = _load_yaml(parts[1]) or {}
    return fm, parts[2].lstrip("\n")


def _extract_after_marker(text: str, marker: str) -> str:
    idx = text.find(marker)
    assert idx != -1, f"missing required marker: {marker!r}"
    return text[idx:]


# 1. RULE-DB-14 [BLOCKER] (alias RULE-MT-08) in 10-db-jpa + RULE-DB-13 stays CRITICAL
def test_locked_rule_db_14_rls_and_composite_schema_added_in_10_db_jpa():
    text = _read_text(MODULES_DIR / "10-db-jpa.md")
    _, body = _split_front_matter(text)
    additions = _extract_after_marker(body, ADDITIONS_MARKER)

    assert "[BLOCKER][RULE-DB-14]" in additions, "RULE-DB-14 must be added as [BLOCKER] in 10-db-jpa additions section"
    assert not re.search(r"\[(CRITICAL|STANDARD)\]\[RULE-DB-14\]", text), "RULE-DB-14 must be BLOCKER"
    assert "RULE-MT-08" in additions, "RULE-DB-14 must record source alias RULE-MT-08"

    for needle in (
        "NOSUPERUSER",
        "NOBYPASSRLS",
        "ENABLE ROW LEVEL SECURITY",
        "FORCE ROW LEVEL SECURITY",
        "USING",
        "WITH CHECK",
        "NULLIF(current_setting('app.current_tenant', true), '')::uuid",
        "SET LOCAL",
        "set_config('app.current_tenant'",
        "WHERE tenant_id = $1",
        "(tenant_id, id)",
    ):
        assert needle in additions, f"RULE-DB-14 additions section missing required contract clause: {needle}"

    assert re.search(r"read[- ]only", additions, re.I), "RULE-DB-14 must cover read-only transactions"
    assert re.search(r"composite.*foreign key|kompozit.*(FK|foreign key)", additions, re.I), (
        "RULE-DB-14 must require composite foreign keys preventing cross-tenant references"
    )
    assert re.search(r"\[CRITICAL\]\[RULE-DB-13\]", body), "RULE-DB-13 must remain [CRITICAL]"
    assert not re.search(r"\[(BLOCKER|STANDARD)\]\[RULE-DB-13\]", body), "RULE-DB-13 severity must stay CRITICAL"


# 2. Addendum to RULE-DB-07 in 10-db-jpa; existing RULE-DB-07 line unchanged and still BLOCKER
def test_locked_rule_db_07_pgbouncer_addendum_and_unchanged_base_rule():
    text = _read_text(MODULES_DIR / "10-db-jpa.md")
    _, body = _split_front_matter(text)
    body_lines = _lines(body)

    assert DB07_ORIGINAL_LINE_HASH in [_h16(line) for line in body_lines], (
        "original RULE-DB-07 line must remain verbatim in 10-db-jpa.md"
    )
    assert "[BLOCKER][RULE-DB-07]" in body
    assert not re.search(r"\[(CRITICAL|STANDARD)\]\[RULE-DB-07\]", body), "RULE-DB-07 must stay BLOCKER"

    addendum = _extract_after_marker(body, DB07_ADDENDUM_MARKER)
    assert re.search(r"PgBouncer", addendum, re.I), "addendum must address PgBouncer"
    assert re.search(r"transaction pooling|pool_mode\s*=\s*transaction", addendum, re.I), (
        "addendum must specify PgBouncer transaction pooling mode"
    )
    assert re.search(r"transaction[- ]local", addendum, re.I), "addendum must restrict tenant/session state to transaction-local"
    assert "LISTEN" in addendum and "NOTIFY" in addendum, "addendum must forbid session-level LISTEN/NOTIFY"
    assert re.search(r"advisory lock", addendum, re.I), "addendum must forbid session advisory locks"
    assert "max_prepared_statements" in addendum and "prepareThreshold=0" in addendum, (
        "addendum must state prepared-statement compatibility (max_prepared_statements or prepareThreshold=0)"
    )
    assert "verify-full" in addendum, "addendum must specify server TLS verify-full"


# 3. RULE-SEC-10 [CRITICAL] in 40-security-oidc-k8s without duplicating RULE-SEC-06 or RULE-DB-08
def test_locked_rule_sec_10_audit_trail_added_without_duplication_in_40():
    text = _read_text(MODULES_DIR / "40-security-oidc-k8s.md")
    _, body = _split_front_matter(text)
    additions = _extract_after_marker(body, ADDITIONS_MARKER)

    m10 = re.search(r"\[CRITICAL\]\[RULE-SEC-10\]", additions)
    assert m10 is not None, "RULE-SEC-10 must be added as [CRITICAL] in 40-security-oidc-k8s additions section"
    assert not re.search(r"\[(BLOCKER|STANDARD)\]\[RULE-SEC-10\]", text), "RULE-SEC-10 must be CRITICAL"

    m11 = re.search(r"\[BLOCKER\]\[RULE-SEC-11\]", additions[m10.start():])
    sec10_block = additions[m10.start():m10.start() + m11.start()] if m11 else additions[m10.start():]

    assert re.search(r"pgAudit", sec10_block, re.I), "RULE-SEC-10 must name PostgreSQL pgAudit"
    assert re.search(r"ORM.*audit\s+hook|audit\s+hook", sec10_block, re.I), "RULE-SEC-10 must name ORM audit hooks"
    for framework in ("GDPR", "HIPAA", "SOC 2"):
        assert framework in sec10_block, f"RULE-SEC-10 must reference {framework}"
    assert not re.search(r"/admin/export|commons\s+csv|\bcsv\b", sec10_block, re.I), (
        "RULE-SEC-10 must not repeat export role check (RULE-SEC-06) or CSV writer (RULE-DB-08)"
    )


# 4. RULE-SEC-11 [BLOCKER] tenant resolution in 40-security-oidc-k8s
def test_locked_rule_sec_11_tenant_resolution_added_in_40():
    text = _read_text(MODULES_DIR / "40-security-oidc-k8s.md")
    _, body = _split_front_matter(text)
    additions = _extract_after_marker(body, ADDITIONS_MARKER)

    m11 = re.search(r"\[BLOCKER\]\[RULE-SEC-11\]", additions)
    assert m11 is not None, "RULE-SEC-11 must be added as [BLOCKER] in 40-security-oidc-k8s additions section"
    assert not re.search(r"\[(CRITICAL|STANDARD)\]\[RULE-SEC-11\]", text), "RULE-SEC-11 must be BLOCKER"

    sec11_block = additions[m11.start():]
    for needle in ("tenant_id", "X-Tenant-Id", "(provider, subject_id)", "403"):
        assert needle in sec11_block, f"RULE-SEC-11 missing required clause: {needle}"
    assert re.search(r"fail[- ]closed", sec11_block, re.I), "RULE-SEC-11 must specify fail-closed tenant context"
    assert re.search(r"clear|finally|thread[- ]pool", sec11_block, re.I), (
        "RULE-SEC-11 must require clearing tenant context after the request (no thread-pool leak)"
    )
    assert re.search(r"active membership|membership", sec11_block, re.I), (
        "RULE-SEC-11 must verify active membership before accepting X-Tenant-Id"
    )


# 5. Exclusions enforced & every existing line of all five canonical modules at 1597e35 preserved verbatim
def test_locked_exclusions_and_canonical_v4_lines_preserved_verbatim():
    assert MODULES_DIR.is_dir(), "missing policy/golden-principles/modules"
    actual_modules = sorted(p.name for p in MODULES_DIR.glob("*.md"))
    assert actual_modules == list(CANONICAL_MODULES), (
        f"only the 5 canonical modules may exist (no 50-* module); got {actual_modules}"
    )

    db_text = _read_text(MODULES_DIR / "10-db-jpa.md")
    sec_text = _read_text(MODULES_DIR / "40-security-oidc-k8s.md")
    assert "[BLOCKER][RULE-DB-14]" in db_text and "[BLOCKER][RULE-SEC-11]" in sec_text, (
        "gap additions must be present before validating preservation"
    )

    for forbidden_path in (
        REPO_ROOT / "scripts" / "sync-ai-rules.sh",
        REPO_ROOT / "sync-ai-rules.sh",
        REPO_ROOT / ".cursor" / "rules" / "50-multi-tenancy-saas.mdc",
    ):
        assert not forbidden_path.exists(), f"forbidden provider-specific file present: {forbidden_path}"

    for mod_name in CANONICAL_MODULES:
        p = MODULES_DIR / mod_name
        raw = _read_text(p)
        assert "RULE-CONC-07" not in raw, f"held RULE-CONC-07 must not be added to {mod_name}"
        assert "RULE-CONC-08" not in raw, f"covered RULE-CONC-08 must not be added to {mod_name}"

        if mod_name in UNTOUCHED_MODULE_SHA256:
            actual_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            assert actual_sha == UNTOUCHED_MODULE_SHA256[mod_name], (
                f"untouched canonical module {mod_name} was modified"
            )

        _, body = _split_front_matter(raw)
        actual_hashes = [_h16(line) for line in _lines(body)]
        expected_hashes = BASELINE_BODY_LINE_HASHES[mod_name]
        assert actual_hashes[:len(expected_hashes)] == expected_hashes, (
            f"existing baseline lines of {mod_name} at 1597e35 were altered, re-ordered, or removed"
        )

    assert DB13_ORIGINAL_LINE_HASH in [_h16(line) for line in _lines(_split_front_matter(db_text)[1])]


# 6. Front-matter severity maps of touched modules & rules-index.yaml updated accurately
def test_locked_front_matter_severity_maps_and_rules_index_updated():
    db_fm, _ = _split_front_matter(_read_text(MODULES_DIR / "10-db-jpa.md"))
    sec_fm, _ = _split_front_matter(_read_text(MODULES_DIR / "40-security-oidc-k8s.md"))

    db_sev = db_fm.get("severity")
    sec_sev = sec_fm.get("severity")
    assert isinstance(db_sev, dict), "10-db-jpa.md front matter severity must be a rule-to-severity map"
    assert isinstance(sec_sev, dict), "40-security-oidc-k8s.md front matter severity must be a rule-to-severity map"

    assert db_sev.get("RULE-DB-14") == "BLOCKER", db_sev
    assert db_sev.get("RULE-DB-07") == "BLOCKER", db_sev
    assert db_sev.get("RULE-DB-13") == "CRITICAL", db_sev
    assert sec_sev.get("RULE-SEC-10") == "CRITICAL", sec_sev
    assert sec_sev.get("RULE-SEC-11") == "BLOCKER", sec_sev

    for fm_sev in (db_sev, sec_sev):
        assert "RULE-CONC-07" not in fm_sev and "RULE-CONC-08" not in fm_sev

    idx_data = _load_yaml(_read_text(POLICY / "rules-index.yaml")) or {}
    rules = idx_data.get("rules") or []
    by_id = {r["id"]: r for r in rules if isinstance(r, dict) and "id" in r}

    assert "RULE-DB-14" in by_id and by_id["RULE-DB-14"].get("severity") == "BLOCKER", by_id.get("RULE-DB-14")
    assert "RULE-MT-08" in (by_id["RULE-DB-14"].get("aliases") or []), "RULE-DB-14 must list alias RULE-MT-08"
    assert by_id["RULE-DB-14"].get("targets"), "RULE-DB-14 must have enforcement targets"

    assert "RULE-SEC-10" in by_id and by_id["RULE-SEC-10"].get("severity") == "CRITICAL", by_id.get("RULE-SEC-10")
    assert by_id["RULE-SEC-10"].get("targets"), "RULE-SEC-10 must have enforcement targets"

    assert "RULE-SEC-11" in by_id and by_id["RULE-SEC-11"].get("severity") == "BLOCKER", by_id.get("RULE-SEC-11")
    assert by_id["RULE-SEC-11"].get("targets"), "RULE-SEC-11 must have enforcement targets"

    assert by_id.get("RULE-DB-07", {}).get("severity") == "BLOCKER"
    assert by_id.get("RULE-DB-13", {}).get("severity") == "CRITICAL"
    assert by_id.get("RULE-CONC-06", {}).get("severity") == "BLOCKER"
    assert "RULE-CONC-07" not in by_id, "RULE-CONC-07 must stay absent from rules-index.yaml"
    assert "RULE-CONC-08" not in by_id, "RULE-CONC-08 must stay absent from rules-index.yaml"


# 7. Decision log records DEC-15 with 19:03 request, gap result, held RULE-CONC-07, covered RULE-CONC-08
def test_locked_decision_log_records_dec_15_gap_and_exclusions():
    log_text = _read_text(POLICY / "DECISION-LOG.md")
    for dec in [f"DEC-{i:02d}" for i in range(1, 16)]:
        assert dec in log_text, f"{dec} missing from DECISION-LOG.md"

    m = re.search(r"DEC-15.*", log_text, re.S)
    assert m is not None
    dec15 = m.group(0)
    for needle in (
        "19:03",
        "RULE-DB-14",
        "RULE-MT-08",
        "RULE-DB-07",
        "RULE-SEC-10",
        "RULE-SEC-11",
        "RULE-CONC-07",
        "RULE-CONC-08",
        "RULE-CONC-06",
    ):
        assert needle in dec15, f"DEC-15 must record {needle}"
    assert re.search(r"held|owner decision", dec15, re.I), "DEC-15 must record RULE-CONC-07 as held for owner decision"
    assert re.search(r"covered", dec15, re.I), "DEC-15 must record RULE-CONC-08 as already covered"


# 8. Owner source file stored unchanged, hashed in SOURCES.sha256, and ledgered line-by-line (1..457)
def test_locked_owner_source_stored_hashed_and_ledgered_line_by_line():
    sources_dir = POLICY / "sources"
    assert sources_dir.is_dir(), "missing policy/golden-principles/sources"

    matches = [
        p for p in sources_dir.rglob("*")
        if p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest() == OWNER_FILE_SHA256
    ]
    assert matches, (
        f"owner 19:03 rules file (sha256 {OWNER_FILE_SHA256}) not stored unchanged under policy/golden-principles/sources/"
    )
    stored = matches[0]
    rel = stored.relative_to(sources_dir).as_posix()
    src_lines = _lines(stored.read_text(encoding="utf-8"))
    assert len(src_lines) == OWNER_FILE_LINE_COUNT

    sums = _read_text(POLICY / "SOURCES.sha256")
    assert OWNER_FILE_SHA256 in sums, "SOURCES.sha256 must record the owner 19:03 rules file"

    csv_path = POLICY / "traceability.csv"
    assert csv_path.is_file(), "missing traceability.csv"
    with csv_path.open(newline="", encoding="utf-8") as fh:
        all_rows = list(csv.DictReader(fh))

    file_rows = {int(r["line_start"]): r for r in all_rows if r.get("file") == rel}
    missing_lines = [i for i in range(1, OWNER_FILE_LINE_COUNT + 1) if i not in file_rows]
    assert not missing_lines, f"{rel}: missing ledger lines {missing_lines[:10]}"

    def _delta(row: dict[str, str]) -> str:
        return (row.get("delta_status") or row.get("status") or "").strip()

    seen_delta: set[str] = set()
    for line_no in range(1, OWNER_FILE_LINE_COUNT + 1):
        row = file_rows[line_no]
        expected_h = _h16(src_lines[line_no - 1])
        assert row.get("excerpt_sha256_16") == expected_h, f"hash mismatch at {rel}:{line_no}"
        if line_no in OWNER_KEY_LINE_HASHES:
            assert expected_h == OWNER_KEY_LINE_HASHES[line_no]
        if (row.get("normative") or "").strip().lower() in ("yes", "true", "1"):
            ds = _delta(row)
            assert ds in {"covered", "added", "held-for-owner-decision"}, (
                f"{rel}:{line_no} normative row must carry covered/added/held-for-owner-decision; got {ds!r}"
            )
            seen_delta.add(ds)
            for col in ("rule_id", "severity", "target"):
                assert (row.get(col) or "").strip(), f"{rel}:{line_no} missing {col}"

    assert seen_delta == {"covered", "added", "held-for-owner-decision"}, (
        f"ledger must record all three delta statuses; got {seen_delta}"
    )

    assert _delta(file_rows[4]) == "held-for-owner-decision", "line 4 (RULE-CONC-07) must be held-for-owner-decision"
    assert _delta(file_rows[5]) == "covered", "line 5 (RULE-CONC-08) must be covered"
    assert file_rows[5]["rule_id"] == "RULE-CONC-06" and file_rows[5]["severity"] == "BLOCKER", file_rows[5]
    assert _delta(file_rows[6]) == "added", "line 6 (RULE-SEC-10) must be added"
    assert file_rows[6]["rule_id"] == "RULE-SEC-10" and file_rows[6]["severity"] == "CRITICAL", file_rows[6]
    for ln in range(451, 456):
        assert _delta(file_rows[ln]) == "added", f"line {ln} (RULE-MT-08) must be added"
        assert file_rows[ln]["rule_id"] == "RULE-DB-14" and file_rows[ln]["severity"] == "BLOCKER", file_rows[ln]

    assert _gp().validate_traceability(POLICY) == [], "validate_traceability must return zero errors"

    trace_md = _read_text(POLICY / "TRACEABILITY.md")
    assert rel in trace_md or "DEC-15" in trace_md, "TRACEABILITY.md must document the 19:03 owner source file"
    for term in ("covered", "added", "held-for-owner-decision"):
        assert term in trace_md, f"TRACEABILITY.md must report {term} status"


# 9. Generator and skill resolution propagate additions across all provider-agnostic adapters
def test_locked_generator_and_skills_propagate_additions_without_exclusions(tmp_path):
    mod = _gp()
    repo = tmp_path / "sample-multi-tenant"
    (repo / "db/migration").mkdir(parents=True)
    (repo / "src/main/java/com/example").mkdir(parents=True)
    (repo / "db/migration/V1__rls.sql").write_text("ALTER TABLE orders ENABLE ROW LEVEL SECURITY;\n", encoding="utf-8")
    (repo / "src/main/java/com/example/OrderRepository.java").write_text("interface OrderRepository {}\n", encoding="utf-8")
    (repo / "src/main/java/com/example/SecurityTenantFilter.java").write_text("class SecurityTenantFilter {}\n", encoding="utf-8")

    out = tmp_path / "generated"
    written = mod.generate(POLICY, repo, out, adapters=None, role=None)

    for rel_out in ("skills/golden-10-db-jpa/SKILL.md", ".claude/rules/10-db-jpa.md", ".cursor/rules/10-db-jpa.mdc"):
        assert rel_out in written, f"missing generated output {rel_out}"
        content = written[rel_out]
        assert "RULE-DB-14" in content and "RULE-MT-08" in content, f"{rel_out} missing RULE-DB-14/RULE-MT-08"
        assert DB07_ADDENDUM_MARKER in content, f"{rel_out} missing RULE-DB-07 addendum"

    for rel_out in (
        "skills/golden-40-security-oidc-k8s/SKILL.md",
        ".claude/rules/40-security-oidc-k8s.md",
        ".cursor/rules/40-security-oidc-k8s.mdc",
    ):
        assert rel_out in written, f"missing generated output {rel_out}"
        content = written[rel_out]
        assert "RULE-SEC-10" in content and "RULE-SEC-11" in content, f"{rel_out} missing RULE-SEC-10/RULE-SEC-11"

    for rel_out, content in written.items():
        assert "50-" not in rel_out, f"unexpected 50-* generated output: {rel_out}"
        assert "RULE-CONC-07" not in content and "RULE-CONC-08" not in content, (
            f"excluded concurrency rule leaked into {rel_out}"
        )
        assert not MODEL_NAME_RE.search(content), f"hard-coded model name in {rel_out}"

    skills_a = mod.resolve_skill_set(
        "chief",
        ["db/migration/V1__rls.sql", "src/main/java/com/example/SecurityTenantFilter.java"],
        provider="provider-alpha",
    )
    skills_b = mod.resolve_skill_set(
        "chief",
        ["db/migration/V1__rls.sql", "src/main/java/com/example/SecurityTenantFilter.java"],
        provider="provider-beta",
    )
    assert skills_a == skills_b, "resolve_skill_set must remain provider-agnostic"
    assert {"golden-core", "golden-10-db-jpa", "golden-40-security-oidc-k8s"} <= set(skills_a)


# 10 & 11. Gate A and Gate B enforce new BLOCKER rules (RULE-DB-14, RULE-SEC-11) and keep open BLOCKER red
BAD_RLS_SQL = """-- Unsafe migration & string-built SET LOCAL
CREATE ROLE app_runtime LOGIN SUPERUSER BYPASSRLS;
SET LOCAL app.current_tenant = '00000000-0000-0000-0000-000000000001';
"""

BAD_TENANT_FILTER_JAVA = """package com.example.security;

import jakarta.servlet.http.HttpServletRequest;

public class UnsafeTenantFilter {
    public void handle(HttpServletRequest request) {
        String tenantHeader = request.getHeader("X-Tenant-Id");
        TenantContext.set(java.util.UUID.fromString(tenantHeader));
    }
}
"""

CLEAN_RLS_SQL = """CREATE ROLE app_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
ALTER TABLE orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE orders FORCE ROW LEVEL SECURITY;
SELECT set_config('app.current_tenant', $1, true);
"""

CLEAN_TENANT_FILTER_JAVA = """package com.example.security;

import jakarta.servlet.FilterChain;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.util.UUID;

public class SafeTenantFilter {
    private final MembershipVerifier membershipVerifier;

    public SafeTenantFilter(MembershipVerifier membershipVerifier) {
        this.membershipVerifier = membershipVerifier;
    }

    public void doFilter(HttpServletRequest request, HttpServletResponse response, FilterChain chain, String subject) throws Exception {
        try {
            UUID tenantId = UUID.fromString(request.getHeader("X-Tenant-Id"));
            if (!membershipVerifier.isActiveMember("oidc", subject, tenantId)) {
                response.sendError(403, "Forbidden");
                return;
            }
            TenantContext.set(tenantId);
            chain.doFilter(request, response);
        } finally {
            TenantContext.clear();
        }
    }
}
"""


@pytest.mark.parametrize("gate", ["gate_a", "gate_b"])
def test_locked_gates_enforce_new_blockers_and_keep_gate_red(gate):
    mod = _gp()

    bad = mod.evaluate_gate(
        gate,
        [
            {"path": "db/migration/V2__unsafe_rls.sql", "content": BAD_RLS_SQL},
            {"path": "src/main/java/com/example/security/UnsafeTenantFilter.java", "content": BAD_TENANT_FILTER_JAVA},
        ],
    )
    assert bad["status"] == "red", bad
    findings = bad["findings"]
    assert findings, "expected findings for RULE-DB-14 and RULE-SEC-11 violations"
    for f in findings:
        assert FINDING_RE.match(f), f"invalid finding format: {f}"
    blockers = {f.split("][")[1].split("]")[0] for f in findings if f.startswith("[BLOCKER]")}
    assert "RULE-DB-14" in blockers, f"RULE-DB-14 BLOCKER not reported: {findings}"
    assert "RULE-SEC-11" in blockers, f"RULE-SEC-11 BLOCKER not reported: {findings}"

    clean = mod.evaluate_gate(
        gate,
        [
            {"path": "db/migration/V2__safe_rls.sql", "content": CLEAN_RLS_SQL},
            {"path": "src/main/java/com/example/security/SafeTenantFilter.java", "content": CLEAN_TENANT_FILTER_JAVA},
        ],
    )
    assert clean["status"] == "green", clean
    assert not [f for f in clean["findings"] if f.startswith("[BLOCKER]")]

    extra_red = mod.evaluate_gate(
        gate,
        [{"path": "db/migration/V2__safe_rls.sql", "content": CLEAN_RLS_SQL}],
        findings_extra=["[BLOCKER][RULE-DB-14] db/migration/V2__safe_rls.sql:2 missing FORCE ROW LEVEL SECURITY"],
    )
    assert extra_red["status"] == "red", "open BLOCKER finding must keep gate red"
