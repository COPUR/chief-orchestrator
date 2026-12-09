"""WorkItem model: strict schema, stable id and content hash, Gherkin/KPI/Figma extraction, refinement rules."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator.intake import model as M

FAMS = {"DEN": {"chief": "DEN", "kaneo_project": "DEN"}}


def item(**kw):
    base = dict(source="mcp", source_id="agent-1", title="Do it", family="den", acceptance=F.GHERKIN, kpis=F.KPIS)
    return M.WorkItem(**{**base, **kw})


def test_ready_item_round_trips_with_stable_id_and_key():
    a = item()
    d = a.to_dict()
    assert d["schema"] == "1.0" and d["family"] == "DEN" and d["id"].startswith("wi-") and len(d["idempotency_key"]) == 64
    b = M.WorkItem.from_dict(d)
    assert (b.id, b.idempotency_key) == (a.id, a.idempotency_key)
    assert item(title="Other").id == a.id and item(title="Other").idempotency_key != a.idempotency_key
    assert M.validate(a, FAMS) == {**M.validate(a, FAMS), "status": "ready", "problems": []}


@pytest.mark.parametrize("kw,msg", [
    ({"source": "Bad Source"}, "source"), ({"source_id": ""}, "source_id"), ({"source_id": "a b"}, "source_id"),
    ({"title": "x" * 201}, "title"), ({"description": 5}, "text"), ({"priority": "urgent"}, "priority"),
    ({"design_refs": ["https://example.com/x"]}, "Figma"), ({"links": ["ftp://x"]}, "http"), ({"requester": []}, "objects"),
    ({"kpis": [{"measure": "c", "op": "~", "target": 1}]}, "op"), ({"kpis": [{"measure": "1bad", "op": ">", "target": 1}]}, "measure"),
    ({"kpis": [{"measure": "c", "op": ">", "target": ""}]}, "target"), ({"kpis": ["nonsense"]}, "KPI line"), ({"kpis": [7]}, "KPI must"),
])
def test_structurally_invalid_items_are_refused(kw, msg):
    with pytest.raises(M.ValidationError, match=msg):
        item(**kw)


def test_from_dict_refuses_unknown_fields_and_non_objects():
    with pytest.raises(M.ValidationError, match="unknown"):
        M.WorkItem.from_dict({"source": "mcp", "source_id": "a", "evil": 1})
    with pytest.raises(M.ValidationError):
        M.WorkItem.from_dict([])


@pytest.mark.parametrize("kw,problem", [
    ({"title": ""}, "title is required"), ({"family": None}, "product family is required"), ({"family": "XYZ"}, "unknown product family"),
    ({"acceptance": ""}, "acceptance"), ({"acceptance": "Feature: x\n  Scenario: y\n    Given a\n"}, "no Then"),
    ({"kpis": []}, "KPIs are required"), ({"kpis": [{"measure": "latency", "op": "<", "target": "fast"}]}, "numeric target"),
])
def test_missing_or_bad_acceptance_or_kpis_means_needs_refinement(kw, problem):
    v = M.validate(item(**kw), FAMS)
    assert v["status"] == "needs_refinement" and any(problem in p for p in v["problems"]), v["problems"]


def test_resolve_family_fills_project_and_chief_and_never_invents():
    a = M.resolve_family(item(), {"DEN": {"chief": "DEN", "kaneo_project": "den-board"}})
    assert (a.kaneo_project, a.chief) == ("den-board", "DEN")
    b = M.resolve_family(item(family="ZZZ"), FAMS)
    assert b.kaneo_project is None and b.chief is None


def test_extract_gherkin_from_fences_jira_code_and_plain_text():
    assert M.extract_gherkin("x\n```gherkin\nFeature: A\n```\n") == "Feature: A\n"
    assert M.extract_gherkin("{code:gherkin}Feature: B{code}") == "Feature: B\n"
    assert M.extract_gherkin("intro\n@smoke\nFeature: C\n  Scenario: s\n```\nafter").startswith("@smoke\nFeature: C")
    assert M.extract_gherkin("Feature: D\n  Scenario: s").startswith("Feature: D")
    assert M.extract_gherkin("") == "" and M.extract_gherkin("no feature here") == ""


def test_parse_kpis_only_from_kpi_blocks_or_prefixed_lines():
    assert [k.to_dict() for k in M.parse_kpis("```kpi\n- coverage >= 85\n- p95_ms < 300\n```")] == [
        {"measure": "coverage", "op": ">=", "target": 85}, {"measure": "p95_ms", "op": "<", "target": 300}]
    assert M.parse_kpis("speed > 3 is nice") == [] and M.parse_kpis("") == []
    assert M.parse_kpis("KPI: error_rate <= 0.5%")[0].target == 0.5
    assert M.parse_kpi("status == green").target == "green"
    assert M.parse_kpi(M.KPI("a", ">", 1)).measure == "a"


def test_figma_refs():
    r = M.figma_ref("https://www.figma.com/design/FIGMAFAKEFILE0000000/Pay?node-id=12-34&t=x", name="Frame", image_url="https://i/x.png")
    assert r == {"url": "https://www.figma.com/design/FIGMAFAKEFILE0000000/Pay?node-id=12-34&t=x", "file_key": "FIGMAFAKEFILE0000000",
                 "node_id": "12:34", "name": "Frame", "image_url": "https://i/x.png"}
    assert M.figma_ref("https://figma.com/file/FIGMAFAKEFILE0000000")["node_id"] is None
    assert len(M.figma_refs_in("see https://www.figma.com/proto/FIGMAFAKEFILE0000000/x and https://figma.com/board/ZZZZZZZZZZ12")) == 2
