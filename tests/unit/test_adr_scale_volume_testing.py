"""Red-first TDD acceptance tests for ORCH-9:
ADR PR: Scale and volume testing as a mandatory quality gate.

Trace: ORCH-9 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-9
Gherkin: features/backlog/orch_9.feature
"""

from __future__ import annotations

import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_9.feature"
ADR_DIR = ROOT / "docs" / "architecture" / "adr"
ADR_INDEX = ADR_DIR / "README.md"
ADR_FILE = ADR_DIR / "ADR-0023-scale-and-volume-testing.md"

_PII_RE = re.compile(
    r"(?:[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud|protonmail)\.[A-Za-z]{2,}"
    r"|/(?:Users|home)/[A-Za-z0-9._-]+/|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\)",
    re.IGNORECASE,
)

_REQUIRED_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ADR title", re.compile(r"#\s+ADR-0023:\s+Scale and volume testing as a mandatory quality gate")),
    ("Status Accepted", re.compile(r"\*\*Status:\*\*\s*Accepted")),
    ("Date 2026-12-13", re.compile(r"\*\*Date:\*\*\s*2026-12-13")),
    ("Context heading", re.compile(r"^##\s+Context\b", re.M)),
    ("Past production incident (48-hour banking cache flaw)", re.compile(r"cache-management.*48-hour|48-hour.*banking", re.S | re.I)),
    ("Decision heading", re.compile(r"^##\s+Decision\b", re.M)),
    ("Layer 1: per-PR static rules & I/O budgets", re.compile(r"###\s+Layer 1\b.*?(?:I/O budget|static rules)", re.S | re.I)),
    ("Layer 2: nightly & pre-release production-scale volume", re.compile(r"###\s+Layer 2\b.*?(?:synthetic data|volume|ratchet)", re.S | re.I)),
    ("Layer 3: staged rollout & automatic rollback", re.compile(r"###\s+Layer 3\b.*?(?:1%\s*->\s*10%\s*->\s*100%|rollback)", re.S | re.I)),
    ("Layer 4: agent permissions & proactive scope", re.compile(r"###\s+Layer 4\b.*?(?:read-only|proactive)", re.S | re.I)),
    ("Consequences heading", re.compile(r"^##\s+Consequences\b", re.M)),
)


def validate_scale_adr(adr_text: str, index_text: str) -> list[str]:
    """Validate ADR-0023 completeness, index link, and strict anonymity fail-closed."""
    errors: list[str] = []
    for label, pat in _REQUIRED_MARKERS:
        if not pat.search(adr_text):
            errors.append(f"missing required ADR element: {label}")
    if "ADR-0023-scale-and-volume-testing.md" not in index_text or "| 23 |" not in index_text:
        errors.append("docs/architecture/adr/README.md missing row 23 entry linking ADR-0023-scale-and-volume-testing.md")
    if _PII_RE.search(adr_text) or _PII_RE.search(index_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors


def test_orch_9_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_9.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-9", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-9"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 3
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_adr_0023_scale_and_volume_testing_exists_indexed_and_complete():
    assert ADR_FILE.is_file(), f"missing ADR file: {ADR_FILE}"
    assert ADR_INDEX.is_file(), f"missing ADR index: {ADR_INDEX}"
    adr_text = ADR_FILE.read_text(encoding="utf-8")
    index_text = ADR_INDEX.read_text(encoding="utf-8")
    errors = validate_scale_adr(adr_text, index_text)
    assert errors == [], f"ADR-0023 validation failed: {errors}"


def test_adr_validation_fails_closed_on_missing_sections_wrong_status_date_or_pii():
    assert ADR_FILE.is_file(), f"missing ADR file: {ADR_FILE}"
    good_adr = ADR_FILE.read_text(encoding="utf-8")
    good_idx = ADR_INDEX.read_text(encoding="utf-8")

    # Wrong status
    errs_status = validate_scale_adr(good_adr.replace("**Status:** Accepted", "**Status:** Proposed"), good_idx)
    assert any("Status Accepted" in e for e in errs_status)

    # Wrong date
    errs_date = validate_scale_adr(good_adr.replace("**Date:** 2026-12-13", "**Date:** 2027-01-01"), good_idx)
    assert any("Date 2026-12-13" in e for e in errs_date)

    # Missing Layer 3
    errs_l3 = validate_scale_adr(good_adr.replace("### Layer 3", "### Omitted"), good_idx)
    assert any("Layer 3" in e for e in errs_l3)

    # Missing index row
    errs_idx = validate_scale_adr(good_adr, "# Index\n")
    assert any("README.md" in e for e in errs_idx)

    # PII / host path leak
    errs_pii = validate_scale_adr(good_adr + "\nContact: ops@gmail.com\n", good_idx)
    assert any("anonymity" in e for e in errs_pii)


def test_adr_validation_is_idempotent_and_pr_keeps_production_src_untouched():
    assert ADR_FILE.is_file(), f"missing ADR file: {ADR_FILE}"
    adr_text = ADR_FILE.read_text(encoding="utf-8")
    index_text = ADR_INDEX.read_text(encoding="utf-8")
    assert validate_scale_adr(adr_text, index_text) == []
    assert validate_scale_adr(adr_text, index_text) == []

    # Verify zero production src/ files changed relative to origin/main
    proc = subprocess.run(
        ["git", "diff", "--name-only", "origin/main..HEAD"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode == 0:
        changed = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        assert not [p for p in changed if p.startswith("src/")], f"ORCH-9 must not modify src/: {changed}"
