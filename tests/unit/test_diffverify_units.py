"""Unit: normalisation of volatile fields, old-vs-new comparison, expected-diff handling, golden dataset integrity."""
import hashlib, json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import diffverify as D


def test_normalize_volatile_keys_timestamps_uuids():
    o = {"ts": "x", "id": 5, "nested": [{"createdAt": 1, "v": "2026-12-09T04:00:00Z", "u": "123e4567-e89b-12d3-a456-426614174000"}], "keep": "a"}
    n = D.normalize(o, ["ts", "id", "createdAt"])
    assert n == {"ts": "<volatile>", "id": "<volatile>", "nested": [{"createdAt": "<volatile>", "v": "<ts>", "u": "<uuid>"}], "keep": "a"}


def test_compare_finds_per_function_diffs_and_length_mismatch():
    old = [{"f": True, "g": "x"}, {"f": False, "g": "y"}]
    new = [{"f": True, "g": "x"}, {"f": True, "g": "y"}]
    assert D.compare(old, new, []) == [{"index": 1, "function": "f", "old": False, "new": True}]
    assert D.compare(old, old[:1], [])[0]["function"] == "<length>"
    assert D.compare([{"ts": 1}], [{"ts": 2}], ["ts"]) == []


def test_verdict_rules():
    d = [{"index": 1, "function": "f", "old": False, "new": True}]
    assert D.verdict([], changed=False, expected=[])["verdict"] == "verified"
    assert D.verdict(d, changed=False, expected=d)["verdict"] == "rejected"          # not declared Changed
    assert D.verdict(d, changed=True, expected=[])["verdict"] == "rejected"          # no expected-diff entry
    v = D.verdict(d, changed=True, expected=d)
    assert v["verdict"] == "verified" and v["expected_matched"] == 1 and v["unexpected"] == []


def test_dataset_integrity(tmp_path):
    (tmp_path / "inputs.jsonl").write_text('"a"\n{"x":1}\n')
    sha = hashlib.sha256((tmp_path / "inputs.jsonl").read_bytes()).hexdigest()
    (tmp_path / "dataset.yaml").write_text(f"version: v1\nsha256: {sha}\nvolatile: [ts]\n")
    ds = D.dataset(tmp_path)
    assert ds["version"] == "v1" and ds["inputs"] == ["a", {"x": 1}] and ds["volatile"] == ["ts"]
    (tmp_path / "dataset.yaml").write_text("version: v1\nsha256: 00\n")
    with pytest.raises(D.DatasetError, match="sha256"):
        D.dataset(tmp_path)


def test_record_has_hashes_and_versions():
    r = D.record("den-1.0.0", "den-2.0.0", "DEN-S2", {"version": "v1", "sha256": "ab"}, ["o1"], ["o2"], {"verdict": "verified", "unexpected": [], "expected_matched": 0}, (1, 2))
    assert r["inputs_sha256"] == "ab" and r["outputs_old_sha256"] == hashlib.sha256(b"o1\n").hexdigest()
    assert r["byte_equal"] is False and r["feature_versions"] == {"old": 1, "new": 2}


def test_load_expected(tmp_path):
    p = tmp_path / "e.yaml"; p.write_text("diffs:\n  - {index: 1, function: f, old: false, new: true}\n")
    assert D.load_expected(p) == [{"index": 1, "function": "f", "old": False, "new": True}]
    assert D.load_expected(tmp_path / "missing.yaml") == []


def test_the_committed_golden_dataset_is_intact():
    root = pathlib.Path(__file__).resolve().parents[1] / "fixtures/golden/DEN-S2/v1"
    ds = D.dataset(root)
    assert ds["version"] == "v1" and len(ds["inputs"]) >= 8
