"""TDD gates for ORCH-1..4 guardrail documents and PlantUML/SVG diagrams."""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
GUARDRAILS = ROOT / "docs" / "guardrails"
DIAGRAMS = GUARDRAILS / "diagrams"

ANALYSIS_DOCS = {
    "PRD-Details.md": "ORCH-1",
    "PRD-Implementation.md": "ORCH-2",
    "RACI-Matrix.md": "ORCH-3",
    "Product-Roadmap.md": "ORCH-4",
}

NFRS = [f"NFR-{i:02d}" for i in range(1, 11)]
IMG_RE = re.compile(r"!\[[^\]]*\]\((diagrams/[^)]+\.svg)\)")
SECRET_RE = re.compile(
    r"(AIza[0-9A-Za-z_-]{20,}|ghp_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,}|sk-[0-9A-Za-z]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY)"
)


def test_all_guardrail_docs_exist_and_have_orch_ids_and_nfrs() -> None:
    assert (GUARDRAILS / "Kaneo-ORCH.md").exists()
    for filename, orch_id in ANALYSIS_DOCS.items():
        path = GUARDRAILS / filename
        assert path.exists(), f"missing {filename}"
        text = path.read_text(encoding="utf-8")
        assert orch_id in text, f"{filename} missing {orch_id}"
        missing_nfrs = [nfr for nfr in NFRS if nfr not in text]
        assert not missing_nfrs, f"{filename} missing NFRs: {missing_nfrs}"


def test_all_guardrail_docs_have_gherkin_and_kpis() -> None:
    for filename in ANALYSIS_DOCS:
        text = (GUARDRAILS / filename).read_text(encoding="utf-8")
        has_feature = ("Feature:" in text) or ("Özellik:" in text)
        has_scenario = ("Scenario:" in text) or ("Senaryo:" in text)
        has_given = ("Given " in text) or ("Diyelim ki " in text)
        has_when = ("When " in text) or ("Eğer " in text)
        has_then = ("Then " in text) or ("O zaman " in text)
        assert has_feature and has_scenario and has_given and has_when and has_then, (
            f"{filename} missing complete Gherkin acceptance block"
        )
        assert re.search(r"(?i)\bKPI\b", text), f"{filename} missing KPI section/table"


def test_all_referenced_diagrams_exist_with_puml_and_svg() -> None:
    referenced: set[str] = set()
    for md in sorted(GUARDRAILS.glob("*.md")):
        for rel in IMG_RE.findall(md.read_text(encoding="utf-8")):
            referenced.add(rel)
    assert referenced, "no diagrams referenced in docs/guardrails/*.md"
    for rel in sorted(referenced):
        svg = GUARDRAILS / rel
        puml = svg.with_suffix(".puml")
        assert puml.exists(), f"missing PlantUML source {puml.name}"
        assert svg.exists(), f"missing rendered SVG {svg.name}"
        svg_text = svg.read_text(encoding="utf-8")
        assert "<svg" in svg_text and "</svg>" in svg_text, f"invalid SVG content in {svg.name}"


def test_diagrams_do_not_reference_migrated_den109_as_active_card() -> None:
    offenders = [
        p.name
        for p in sorted(DIAGRAMS.glob("*.puml"))
        if re.search(r"\bDEN-?109\b", p.read_text(encoding="utf-8"))
    ]
    assert not offenders, f"diagrams still reference migrated DEN-109 instead of ORCH-8: {offenders}"


def test_raci_matrix_and_diagram_align_and_respect_family_boundary() -> None:
    raci_md = (GUARDRAILS / "RACI-Matrix.md").read_text(encoding="utf-8")
    raci_puml = (DIAGRAMS / "raci-class.puml").read_text(encoding="utf-8")

    for actor in ("BDAT", "DevSecOps", "PLT"):
        assert actor in raci_puml, f"raci-class.puml missing actor {actor}"
    assert ("SecurityCve" in raci_puml) or ("security-cve" in raci_puml), (
        "raci-class.puml missing security-cve worker"
    )

    assert "R (vekil)" not in raci_md, (
        "RACI-Matrix.md still assigns shared orchestrator infra to den-chief via R (vekil); PLT owns ORCH/shared infra"
    )
    assert "Eskalasyon" in raci_md, "RACI-Matrix.md missing Escalation Matrix"
    assert "u1opi2ouhqw9sotunoks4yvy" in raci_md, "RACI-Matrix.md missing Kaneo ORCH project ID"


def test_product_roadmap_doc_and_diagram_phases_align() -> None:
    roadmap_md = (GUARDRAILS / "Product-Roadmap.md").read_text(encoding="utf-8")
    roadmap_puml = (DIAGRAMS / "product-roadmap.puml").read_text(encoding="utf-8")

    for token in ("Faz 0", "Faz 1", "Faz 2", "Faz 3", "ORCH-1..4", "ORCH-5..7", "ORCH-8"):
        assert token in roadmap_puml, f"product-roadmap.puml missing aligned token {token!r}"
    for stale in ("Faz 4", "Faz 5"):
        assert stale not in roadmap_puml, f"product-roadmap.puml contains stale phase {stale!r}"

    assert "ORCH-1..8" in roadmap_md, "Product-Roadmap.md missing ORCH-1..8 dependency/gate table"
    for card in ("ORCH-5", "ORCH-6", "ORCH-7", "ORCH-8"):
        assert card in roadmap_md, f"Product-Roadmap.md missing {card}"


def test_guardrails_contain_no_plaintext_secrets() -> None:
    for path in list(GUARDRAILS.glob("*.md")) + list(DIAGRAMS.glob("*.puml")):
        text = path.read_text(encoding="utf-8")
        assert not SECRET_RE.search(text), f"potential plaintext secret in {path.name}"
