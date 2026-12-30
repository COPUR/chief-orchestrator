"""LOCKED journey test for the golden principles (PLT golden-principles card, EL-141). Written by Engineering Lead.
The chief copies this file byte-for-byte to tests/journey/test_golden_principles_locked_journey.py and MUST NOT change it.
Its sha256 is recorded in the order; any change fails the gate.

Source: the owner, 25 Dec 2026 11:52 TSİ "golden principles" for all orchestrator agents (provider-agnostic) and gates;
11:53 TSİ line-by-line account of every source file.

Contract the implementation must satisfy (repo root = parents[2] of this file):
1. policy/golden-principles/ contains:
   sources/<same relative paths as the handover sources> for all source files (the 12 earlier files and
   v4.0-owner-1211/: the owner's .docx originals, .v4.txt extractions, reextracted/*.reextracted.md, t1175ua6.txt,
   t1175ua7.txt, REEXTRACTION-NOTE.md), SOURCES.sha256,
   modules/00-core-governance.md, modules/10-db-jpa.md, modules/20-go-rust-async.md,
   modules/30-kafka-rabbitmq-redis.md, modules/40-security-oidc-k8s.md (neutral Markdown, YAML front matter),
   rules-index.yaml, DECISION-LOG.md, TRACEABILITY.md, traceability.csv.
   traceability.csv columns: file,line_start,line_end,excerpt_sha256_16,rule_id,severity,target,normative,status,note,canonical_ref
   (extra columns allowed). canonical_ref names the v4 master line or canonical module line that holds the content.
   Canonical source of truth: the owner's v4.0 files uploaded 25 Dec 2026 12:11-12:13 TSİ (DEC-12): the v4.0 master
   v4.0-owner-1211/t1175ua6.txt and the v4.0 modules (reextracted/*.reextracted.md from the .docx; sync-ai-rules.v4.txt).
   Earlier files are "superseded-by-author (v4.0 files 12:11)" and map through canonical_ref to a v4.0 line.
   Owner, 25 Dec 2026 12:05 TSİ: the consolidation is his own optimization; his content is not re-merged or re-worded.
   Owner decisions 25 Dec 2026 12:23 TSİ (DEC-13): the Expand & Contract zero-downtime migration rule is restored into
   10-db-jpa as CRITICAL with new id RULE-DB-13; the earlier concurrent-update locking rule is not restored (covered by the
   owner's banking locking rule, DEC-07). DEC-14: where a v4.0 module line and the master table differ in severity, the
   stricter BLOCKER wins (RULE-KAFKA-01, RULE-KAFKA-02, RULE-KAFKA-04, RULE-SEC-04, RULE-REDIS-02). excerpt_sha256_16 = first 16 hex chars of sha256 of the verbatim source line (UTF-8, no newline).
2. Package orchestrator.golden_principles with:
   ADAPTERS: iterable of adapter names containing exactly
       "agents-md", "gemini-md", "claude", "cursor", "orchestrator-skill".
   generate(source_dir, target_repo, out_dir, adapters=None, role=None) -> dict[str, str]
       writes generated files under out_dir and returns {relative_output_path: content}. adapters=None means all.
       Output paths: AGENTS.md; GEMINI.md; CLAUDE.md and .claude/rules/<module>.md; .cursor/rules/<module>.mdc;
       skills/golden-core/SKILL.md and skills/golden-<module>/SKILL.md.
       Core always included; a domain module included when any file in target_repo matches its front-matter paths,
       or when role is "gate_a_checker" or "gate_b_reviewer" (all modules as reference).
   resolve_skill_set(role, repo_paths, provider=None) -> list[str]
       skill ids for an orchestrator agent role; always contains "golden-core"; domain skills "golden-<module>"
       (module file stem, e.g. "golden-10-db-jpa") by path match. Must not depend on provider.
   evaluate_gate(gate, changes, findings_extra=None) -> dict
       gate in {"gate_a", "gate_b"}; changes: list of {"path": str, "content": str} (added/changed files at PR head).
       Returns {"status": "red"|"green", "findings": [str, ...]}; each finding matches
       ^\\[(BLOCKER|CRITICAL|STANDARD)\\]\\[RULE-[A-Z0-9]+-[0-9]+\\] [^:\\s]+:\\d+ .+
       Any open BLOCKER => status "red". findings_extra lets callers add findings (e.g. coverage gate).
   validate_traceability(policy_dir) -> list[str]   (empty list = valid)
       errors when a source line is missing, a normative line lacks rule_id/severity/target/status,
       a mapped RULE-ID has no enforcement target, an excerpt hash mismatches, a normative row has no canonical_ref to an
       existing file:line, a row is still "present in earlier version, absent in v4.0 (the owner to decide)" or still awaits a
       decision, a restored row is not RULE-DB-13 CRITICAL, or a corrected line does not name a DEC- id.
   ROLES: iterable containing at least "chief", "business-architect", "drafter", "gate_a_checker",
       "gate_b_reviewer", "subagent_worker".
"""
from __future__ import annotations

import csv
import hashlib
import re
import shutil
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY = REPO_ROOT / "policy" / "golden-principles"
SOURCE_FILES = [
    "files/production-backend-architect-ruleset-v2.1.md",
    "files/production-backend-platform-ruleset-v3.md",
    "files/production-backend-platform-ruleset-v4.md",
    "files/v4-final-answer.md",
    "files/v4-final-turn-answer.md",
    "files/share2/production-backend-platform-ruleset-v4.md",
    "mdc/00-core-governance.mdc",
    "mdc/10-db-jpa.mdc",
    "mdc/20-go-rust-async.mdc",
    "mdc/30-kafka-rabbitmq-redis.mdc",
    "mdc/40-security-oidc-k8s.mdc",
    "mdc/sync-ai-rules.sh",
    "v4.0-owner-1211/t1175ua6.txt",
    "v4.0-owner-1211/t1175ua7.txt",
    "v4.0-owner-1211/00-core-governance.v4.txt",
    "v4.0-owner-1211/10-db-jpa.v4.txt",
    "v4.0-owner-1211/20-go-rust-async.v4.txt",
    "v4.0-owner-1211/30-kafka-rabbitmq-redis.v4.txt",
    "v4.0-owner-1211/40-security-oidc-k8s.v4.txt",
    "v4.0-owner-1211/sync-ai-rules.v4.txt",
    "v4.0-owner-1211/reextracted/00-core-governance.reextracted.md",
    "v4.0-owner-1211/reextracted/10-db-jpa.reextracted.md",
    "v4.0-owner-1211/reextracted/20-go-rust-async.reextracted.md",
    "v4.0-owner-1211/reextracted/30-kafka-rabbitmq-redis.reextracted.md",
    "v4.0-owner-1211/reextracted/40-security-oidc-k8s.reextracted.md",
    "v4.0-owner-1211/reextracted/sync-ai-rules.reextracted.md",
]
DOCX_FILES = [
    "v4.0-owner-1211/00-core-governance.docx",
    "v4.0-owner-1211/10-db-jpa.docx",
    "v4.0-owner-1211/20-go-rust-async.docx",
    "v4.0-owner-1211/30-kafka-rabbitmq-redis.docx",
    "v4.0-owner-1211/40-security-oidc-k8s.docx",
    "v4.0-owner-1211/sync-ai-rules.docx",
]
CANONICAL_PREFIX = "v4.0-owner-1211/"
SUPERSEDED = "superseded-by-author (v4.0 files 12:11)"
ABSENT = "present in earlier version, absent in v4.0 (the owner to decide)"
MODULES = ["10-db-jpa", "20-go-rust-async", "30-kafka-rabbitmq-redis", "40-security-oidc-k8s"]
ADAPTERS = {"agents-md", "gemini-md", "claude", "cursor", "orchestrator-skill"}
FINDING = re.compile(r"^\[(BLOCKER|CRITICAL|STANDARD)\]\[RULE-[A-Z0-9]+-[0-9]+\] [^:\s]+:\d+ .+")
REQUIRED_ROLES = {"chief", "business-architect", "drafter", "gate_a_checker", "gate_b_reviewer", "subagent_worker"}
RESTORED = "restored (DEC-13)"
EXCLUDED_LOCK = "excluded: covered by DEC-07 per owner 12:23"
DECISIONS_PREFIX = "decisions/"
STRICTER_BLOCKER = {"RULE-KAFKA-01", "RULE-KAFKA-02", "RULE-KAFKA-04", "RULE-SEC-04", "RULE-REDIS-02"}
STATUSES = {"implemented", "extraction copy of canonical v4.0 .docx", SUPERSEDED, RESTORED, "corrected",
            "deliberately-excluded", "non-normative"}


def gp():
    import importlib
    return importlib.import_module("orchestrator.golden_principles")


def _lines(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    return lines


# ---------- source of truth ----------

def test_sources_present_and_unchanged():
    src = POLICY / "sources"
    sums = (POLICY / "SOURCES.sha256").read_text(encoding="utf-8")
    for rel in SOURCE_FILES + DOCX_FILES:
        p = src / rel
        assert p.is_file(), f"missing source {rel}"
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        assert h in sums, f"SOURCES.sha256 does not record {rel}"
    for m in ["00-core-governance"] + MODULES:
        text = (POLICY / "modules" / f"{m}.md").read_text(encoding="utf-8")
        assert text.startswith("---"), f"{m}: missing YAML front matter"
        fm = text.split("---", 2)[1]
        for key in ("id:", "description:", "paths:", "always_apply:", "severity:"):
            assert key in fm, f"{m}: front matter lacks {key}"


def test_corrections_applied():
    core = (POLICY / "modules" / "00-core-governance.md").read_text(encoding="utf-8")
    assert "Gate A" in core and "Gate B" in core, "RULE-GOV-03 must name orchestrator Gate A/Gate B approval"
    assert not re.search(r"insan onay|human approval|HITL", core, re.I), "human-approval merge condition remains in core"
    assert "Java 25" in core and not re.search(r"Java 2[67]\b|21-27", core)
    for rid in ("RULE-GATE-01", "RULE-GATE-02", "RULE-GATE-03", "RULE-GATE-04"):
        assert f"[BLOCKER][{rid}]" in core, f"{rid} missing as BLOCKER in core"
    db = (POLICY / "modules" / "10-db-jpa.md").read_text(encoding="utf-8")
    for needle in ("READ_COMMITTED", "PESSIMISTIC_WRITE", "REQUIRES_NEW", "readOnly", "rollbackFor", "XA", "Outbox", "Saga", "Initiated", "Booked", "Settled", "Reversed"):
        assert needle in db, f"banking/BIAN rule text missing in 10-db-jpa: {needle}"
    assert re.search(r"\[CRITICAL\]\[RULE-DB-13\][^\n]*Expand & Contract", db), "DEC-13: RULE-DB-13 Expand & Contract missing as CRITICAL in 10-db-jpa"
    assert not re.search(r"\[(BLOCKER|STANDARD)\]\[RULE-DB-13\]", db), "DEC-13: RULE-DB-13 must be CRITICAL"
    log = (POLICY / "DECISION-LOG.md").read_text(encoding="utf-8")
    for dec in [f"DEC-{i:02d}" for i in range(1, 15)]:
        assert dec in log, f"{dec} missing from decision log"


# ---------- gates ----------

BAD_JAVA = """package com.example.web;

import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.bind.annotation.*;

@RestController
public class PaymentWebhookController {
    private final ShipmentClient shipmentClient;
    private final PaymentRepository repo;

    @PostMapping("/webhook")
    @Transactional
    public Payment handle(@RequestBody Payment payment) {
        Payment saved = repo.save(payment);
        shipmentClient.notify(saved);
        return saved;
    }
}
"""
BAD_LOG = """package com.example.web;

import org.slf4j.Logger;

public class ResetController {
    private static final Logger log = org.slf4j.LoggerFactory.getLogger(ResetController.class);
    private static final String API_KEY = "AKIA1234567890EXAMPLE";

    public void reset(String resetUrl, String authorizationHeader) {
        log.info("reset url {} auth {}", resetUrl, authorizationHeader);
    }
}
"""
CLEAN_JAVA = """package com.example.payment;

import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

@Service
public class PaymentQueryService {
    private final PaymentReader reader;

    public PaymentQueryService(PaymentReader reader) {
        this.reader = reader;
    }

    @Transactional(readOnly = true)
    public PaymentView find(long id) {
        return reader.projection(id);
    }
}
"""


@pytest.mark.parametrize("gate", ["gate_a", "gate_b"])
def test_violating_pr_gets_blocker_findings_and_red_gate(gate):
    res = gp().evaluate_gate(gate, [
        {"path": "src/main/java/com/example/web/PaymentWebhookController.java", "content": BAD_JAVA},
        {"path": "src/main/java/com/example/web/ResetController.java", "content": BAD_LOG},
    ])
    assert res["status"] == "red"
    findings = res["findings"]
    assert findings, "no findings"
    for f in findings:
        assert FINDING.match(f), f"bad finding format: {f}"
    blockers = {f.split("][")[1].split("]")[0] for f in findings if f.startswith("[BLOCKER]")}
    assert "RULE-DB-01" in blockers, findings
    assert blockers & {"RULE-DB-03", "RULE-DB-04"}, f"external call inside transaction not reported: {findings}"
    assert "RULE-SEC-01" in blockers, findings


@pytest.mark.parametrize("gate", ["gate_a", "gate_b"])
def test_clean_pr_passes(gate):
    res = gp().evaluate_gate(gate, [
        {"path": "src/main/java/com/example/payment/PaymentQueryService.java", "content": CLEAN_JAVA},
    ])
    assert res["status"] == "green", res
    assert not [f for f in res["findings"] if f.startswith("[BLOCKER]")]


def test_extra_blocker_keeps_gate_red():
    res = gp().evaluate_gate("gate_b", [
        {"path": "src/main/java/com/example/payment/PaymentQueryService.java", "content": CLEAN_JAVA},
    ], findings_extra=["[BLOCKER][RULE-GATE-01] pom.xml:1 coverage 80% < 85%"])
    assert res["status"] == "red"


# ---------- generator ----------

def _sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample-java"
    (repo / "src/main/java/com/example").mkdir(parents=True)
    (repo / "src/main/java/com/example/App.java").write_text("class App {}\n", encoding="utf-8")
    (repo / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    return repo


def test_generator_outputs_core_and_matching_modules(tmp_path):
    mod = gp()
    assert set(mod.ADAPTERS) == ADAPTERS
    repo = _sample_repo(tmp_path)
    out = tmp_path / "out"
    written = mod.generate(POLICY, repo, out, adapters=None, role=None)
    paths = set(written)
    for p in ("AGENTS.md", "GEMINI.md", "CLAUDE.md", ".cursor/rules/00-core-governance.mdc", "skills/golden-core/SKILL.md"):
        assert p in paths, f"missing {p}; got {sorted(paths)}"
        assert (out / p).is_file()
    joined = "\n".join(written[p] for p in ("AGENTS.md", "GEMINI.md", "CLAUDE.md"))
    assert "RULE-GOV-03" in joined and "RULE-GATE-01" in joined
    # Java repo: db module applies, Go/Rust/async messaging modules only if their globs match
    assert any("10-db-jpa" in p for p in paths), sorted(paths)
    for unrelated in ("30-kafka-rabbitmq-redis",):
        assert not any(unrelated in p for p in paths), f"{unrelated} loaded for a repo without matching paths"
    for p, content in written.items():
        assert not re.search(r"gemini-[0-9a-z.\-]+|gpt-[0-9]|claude-[0-9]", content, re.I), f"model name in {p}"


def test_generator_is_deterministic(tmp_path):
    mod = gp()
    repo = _sample_repo(tmp_path)
    a = mod.generate(POLICY, repo, tmp_path / "a")
    b = mod.generate(POLICY, repo, tmp_path / "b")
    assert a == b


# ---------- agent skill sets ----------

@pytest.mark.parametrize("role", sorted(REQUIRED_ROLES))
def test_every_agent_role_resolves_core(role):
    mod = gp()
    assert REQUIRED_ROLES <= set(mod.ROLES)
    skills = mod.resolve_skill_set(role, ["src/main/java/com/example/App.java"])
    assert "golden-core" in skills, (role, skills)
    assert mod.resolve_skill_set(role, ["src/main/java/com/example/App.java"], provider="stub-other") == skills


def test_modules_resolve_by_path():
    mod = gp()
    java = mod.resolve_skill_set("chief", ["src/main/java/com/example/App.java"])
    assert "golden-10-db-jpa" in java
    go = mod.resolve_skill_set("chief", ["cmd/server/main.go"])
    assert "golden-20-go-rust-async" in go


# ---------- traceability ledger ----------

def _ledger():
    with open(POLICY / "traceability.csv", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_ledger_covers_every_source_line():
    rows = _ledger()
    seen = {(r["file"], int(r["line_start"])) for r in rows}
    for rel in SOURCE_FILES:
        n = len(_lines(POLICY / "sources" / rel))
        missing = [i for i in range(1, n + 1) if (rel, i) not in seen]
        assert not missing, f"{rel}: missing lines {missing[:10]}"
    assert (POLICY / "TRACEABILITY.md").is_file()
    docx_rows = {r["file"] for r in rows}
    for rel in DOCX_FILES:
        assert rel in docx_rows, f"docx original not ledgered: {rel}"


def _ref_exists(ref: str) -> bool:
    m = re.search(r"(\S+?):(\d+)", ref)
    if not m:
        return False
    p = POLICY / "sources" / m.group(1)
    return p.is_file() and 1 <= int(m.group(2)) <= len(_lines(p))


def test_canonical_source_is_v4_0_and_owner_decisions_are_applied():
    rows = _ledger()
    for r in rows:
        if r["normative"].strip().lower() not in ("yes", "true", "1"):
            continue
        assert r["status"] != ABSENT, f"row still pending an owner decision {r['file']}:{r['line_start']}"
        assert r.get("decision_for_owner", "").strip() == "", f"row still awaits a decision {r['file']}:{r['line_start']}"
        refs = [x.strip() for x in r["canonical_ref"].split(";") if x.strip()]
        assert refs, f"normative line without canonical_ref {r['file']}:{r['line_start']}"
        assert all(_ref_exists(x) for x in refs), f"canonical_ref does not resolve {r['file']}:{r['line_start']}: {refs}"
        if r["status"] in (RESTORED, "deliberately-excluded"):
            assert any(x.startswith(DECISIONS_PREFIX) for x in refs), f"restored/excluded row must point at the decision record {r['file']}:{r['line_start']}"
        else:
            assert any(x.startswith(CANONICAL_PREFIX) for x in refs), f"canonical_ref not a v4.0 line {r['file']}:{r['line_start']}"
        if not r["file"].startswith(CANONICAL_PREFIX):
            assert r["status"] in (SUPERSEDED, "corrected", RESTORED, "deliberately-excluded"), r
    assert not [r for r in rows if r["status"] == ABSENT], "no row may stay pending an owner decision (DEC-13)"
    restored = [r for r in rows if r["status"] == RESTORED]
    assert len(restored) == 5, f"expected 5 restored migration rows, got {len(restored)}"
    for r in restored:
        assert r["rule_id"] == "RULE-DB-13" and r["severity"] == "CRITICAL", r
        assert "DEC-13" in r["note"], r
    excluded = [r for r in rows if r["status"] == "deliberately-excluded"]
    assert len(excluded) == 4, f"expected 4 excluded locking rows, got {len(excluded)}"
    for r in excluded:
        assert EXCLUDED_LOCK in r["note"], r


def test_dec14_stricter_severity_wins():
    rows = _ledger()
    seen = set()
    for r in rows:
        if r["normative"].strip().lower() in ("yes", "true", "1") and r["rule_id"] in STRICTER_BLOCKER:
            seen.add(r["rule_id"])
            assert r["severity"] == "BLOCKER", f"DEC-14: {r['rule_id']} must be BLOCKER at {r['file']}:{r['line_start']}"
    assert seen == STRICTER_BLOCKER, seen


def test_ledger_rows_are_mapped_and_hashed():
    rows = _ledger()
    targets_by_rule: dict[str, set[str]] = {}
    for r in rows:
        if r["file"] in DOCX_FILES:
            # binary original: one row, hash of the file bytes; paragraph rows come from the re-extraction
            assert hashlib.sha256((POLICY / "sources" / r["file"]).read_bytes()).hexdigest()[:16] == r["excerpt_sha256_16"], r["file"]
        else:
            src = _lines(POLICY / "sources" / r["file"])
            line = src[int(r["line_start"]) - 1]
            assert hashlib.sha256(line.encode("utf-8")).hexdigest()[:16] == r["excerpt_sha256_16"], (r["file"], r["line_start"])
        assert r["status"] in STATUSES, r
        if r["normative"].strip().lower() in ("yes", "true", "1"):
            for col in ("rule_id", "severity", "target", "status"):
                assert r[col].strip(), f"unmapped normative line {r['file']}:{r['line_start']} ({col})"
            assert r["status"] != "non-normative"
            assert r["status"] in STATUSES, r
            targets_by_rule.setdefault(r["rule_id"], set()).add(r["target"].strip())
            if r["status"] in (SUPERSEDED, "extraction copy of canonical v4.0 .docx"):
                assert re.search(r"\S+:\d+", r["canonical_ref"]), r
            if r["status"] == "corrected":
                assert "DEC-" in r["note"], r
            if r["status"] == "deliberately-excluded":
                assert len(r["note"].strip()) > 5, r
    for rid, tg in targets_by_rule.items():
        assert any(tg), f"{rid} has no enforcement target"


def test_validator_accepts_repo_ledger_and_detects_tampering(tmp_path):
    mod = gp()
    assert mod.validate_traceability(POLICY) == []
    copy = tmp_path / "gp"
    shutil.copytree(POLICY, copy)
    rows = list(csv.DictReader(open(copy / "traceability.csv", newline="", encoding="utf-8")))
    fields = list(rows[0].keys())
    # drop one normative line
    idx = next(i for i, r in enumerate(rows) if r["normative"].strip().lower() in ("yes", "true", "1"))
    dropped = rows[:idx] + rows[idx + 1:]
    with open(copy / "traceability.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(dropped)
    assert mod.validate_traceability(copy), "validator missed a missing source line"
    # unmap a normative line
    rows2 = [dict(r) for r in rows]
    rows2[idx]["target"] = ""
    with open(copy / "traceability.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows2)
    assert mod.validate_traceability(copy), "validator missed an unmapped normative line"
