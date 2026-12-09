"""Unit: ingest feature events from merged PRs (labels or .release/feature.yaml) and backfill files."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import events as E, ingest as I

FY = """
features:
  - {id: DEN-S2, change: changed, mvp: MVP-2, tests: [DEN-S2-S1], paths: [g.ts], expected_diff: x.yaml}
  - {id: DEN-J7, change: added, mvp: MVP-2, tests: [DEN-J7-S1], paths: [j.ts]}
"""


def test_parse_feature_yaml_and_labels():
    d = I.parse_feature_yaml(FY)
    assert [x["id"] for x in d] == ["DEN-S2", "DEN-J7"] and d[0]["expected_diff"] == "x.yaml"
    with pytest.raises(I.IngestError, match="change"):
        I.parse_feature_yaml("features: [{id: A, change: renamed}]")
    with pytest.raises(I.IngestError, match="id"):
        I.parse_feature_yaml("features: [{change: added}]")
    assert I.parse_feature_yaml("") == []
    assert I.parse_labels(["bug", "feature:DEN-S2:changed", "feature:X:added"]) == [
        {"id": "DEN-S2", "change": "changed"}, {"id": "X", "change": "added"}]
    with pytest.raises(I.IngestError):
        I.parse_labels(["feature:X:moved"])


def test_ingest_pr_computes_versions_and_is_idempotent(tmp_path):
    s = E.FileStore(tmp_path)
    pr1 = {"number": 21, "merge_commit": "c1", "merged_at": "2026-12-06T05:05:35Z", "author": "COPUR", "labels": [],
           "feature_yaml": "features: [{id: DEN-S2, change: added, mvp: MVP-1, tests: [T1], paths: [g.ts]}]"}
    assert [e["version"] for e in I.ingest_pr(s, "den", pr1)] == [1]
    assert I.ingest_pr(s, "den", pr1) == []                  # same PR again: nothing new
    pr2 = {"number": 25, "merge_commit": "c2", "merged_at": "2026-12-08T19:03:54Z", "author": "COPUR",
           "labels": ["feature:DEN-S2:changed"], "feature_yaml": None, "mvp": "MVP-2"}
    out = I.ingest_pr(s, "den", pr2)
    assert out[0]["type"] == "FeatureChanged" and out[0]["version"] == 2 and out[0]["tests"] == ["T1"]
    pr3 = {"number": 26, "merge_commit": "c3", "merged_at": "2026-12-08T20:00:00Z", "author": "COPUR",
           "labels": ["feature:DEN-S2:removed"], "feature_yaml": None, "mvp": "MVP-2"}
    assert I.ingest_pr(s, "den", pr3)[0]["type"] == "FeatureRemoved"
    with pytest.raises(I.IngestError, match="not added"):
        I.ingest_pr(s, "den", {**pr2, "number": 99, "merge_commit": "c9", "labels": ["feature:NOPE:changed"]})
    assert I.ingest_pr(s, "den", {**pr2, "number": 98, "merge_commit": "c8", "labels": []}) == []


def test_backfill_file_uses_the_same_contract(tmp_path):
    bf = tmp_path / "bf.yaml"
    bf.write_text("""
repo: den
entries:
  - {pr: 21, commit: c1, ts: "2026-12-06T05:05:35Z", actor: backfill, mvp: MVP-1,
     features: [{id: F1, change: added, tests: [T1], paths: [a.ts]}]}
  - {pr: 25, commit: c2, ts: "2026-12-08T19:03:54Z", actor: backfill, mvp: MVP-2,
     features: [{id: F1, change: changed, tests: [T1], paths: [a.ts], expected_diff: e.yaml}]}
""")
    s = E.FileStore(tmp_path / "st")
    out = I.backfill(s, bf)
    assert [(e["type"], e["version"], e["mvp"]) for e in out] == [("FeatureAdded", 1, "MVP-1"), ("FeatureChanged", 2, "MVP-2")]
    assert out[1]["data"]["expected_diff"] == "e.yaml" and I.backfill(s, bf) == []
