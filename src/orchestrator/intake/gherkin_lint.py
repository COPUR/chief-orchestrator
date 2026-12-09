"""Gherkin acceptance lint with the real Cucumber parser (gherkin-official). A work item may only be dispatched when its
acceptance parses and every scenario is a real Given/When/Then scenario with no skip-like tag."""
from __future__ import annotations
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner

SKIP_TAGS = {"@skip", "@ignore", "@wip", "@pending", "@disabled"}


def _scenarios(feature):
    for ch in feature.get("children", []):
        if "scenario" in ch:
            yield ch["scenario"]
        elif "rule" in ch:
            for rch in ch["rule"].get("children", []):
                if "scenario" in rch:
                    yield rch["scenario"]


def _tags(node):
    return {t["name"].lower() for t in node.get("tags", [])}


def lint(text: str) -> dict:
    """{ok, scenarios, names, errors}. Never raises for bad input."""
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "scenarios": 0, "names": [], "errors": ["acceptance is empty: a Gherkin feature is required"]}
    try:
        doc = Parser().parse(TokenScanner(text))
    except Exception as e:  # CompositeParserException and friends
        return {"ok": False, "scenarios": 0, "names": [], "errors": [f"gherkin parse error: {str(e).splitlines()[0][:300]}"]}
    feat = doc.get("feature")
    if not feat:
        return {"ok": False, "scenarios": 0, "names": [], "errors": ["no Feature: found"]}
    errors, names = [], []
    if _tags(feat) & SKIP_TAGS:
        errors.append(f"feature is tagged {sorted(_tags(feat) & SKIP_TAGS)}: skipped acceptance is not acceptance")
    for sc in _scenarios(feat):
        name = sc.get("name") or f"line {sc['location']['line']}"
        names.append(name)
        if _tags(sc) & SKIP_TAGS:
            errors.append(f"scenario {name!r} is tagged {sorted(_tags(sc) & SKIP_TAGS)}")
        kinds, last = [], None
        for st in sc.get("steps", []):
            k = st.get("keywordType")
            k = last if k in ("Conjunction", "Unknown", None) else k
            kinds.append(k); last = k
        if "Outcome" not in kinds:
            errors.append(f"scenario {name!r} has no Then step")
        if not ({"Context", "Action"} & set(kinds)):
            errors.append(f"scenario {name!r} has no Given or When step")
        if sc.get("keyword", "").strip().lower() in ("scenario outline", "scenario template"):
            if not any(ex.get("tableBody") for ex in sc.get("examples", [])):
                errors.append(f"scenario outline {name!r} has no Examples rows")
    if not names:
        errors.append("feature has no Scenario")
    return {"ok": not errors, "scenarios": len(names), "names": names, "errors": errors}
