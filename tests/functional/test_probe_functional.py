"""Functional: run the real DEN DEN-S2 module (guardrails.ts) at two commits over the golden dataset with Node."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from orchestrator import config as C, diffverify as D, release as R

V1, V2 = "fc646d6da2613a583e492aa7ab21d48e27a728ef", "edc2206a6055af186c77b421209f632646e785aa"
ROOT = pathlib.Path(__file__).resolve().parents[2]


def setup():
    c = C.load(env={}); den = C.repo(c, "den"); f = den["features"]["DEN-S2"]
    return den, f, D.dataset(ROOT / f["golden"])


def test_v1_vs_v2_differs_exactly_as_declared():
    den, f, ds = setup()
    old = D.run_probe(den["mirror"], V1, f["probe"], ds["inputs"])
    new = D.run_probe(den["mirror"], V2, f["probe"], ds["inputs"])
    assert len(old) == len(new) == len(ds["inputs"])
    diffs = D.compare([R.loads(o) for o in old], [R.loads(n) for n in new], ds["volatile"])
    exp = D.load_expected(ROOT / "tests/fixtures/golden/DEN-S2/expected-diff/v1-to-v2.yaml")
    assert D.verdict(diffs, changed=True, expected=exp) == {"verdict": "verified", "unexpected": [], "expected_matched": 4}


def test_same_commit_is_byte_for_byte_equal():
    den, f, ds = setup()
    assert D.run_probe(den["mirror"], V1, f["probe"], ds["inputs"]) == D.run_probe(den["mirror"], V1, f["probe"], ds["inputs"])


def test_probe_errors_are_reported(tmp_path):
    den, f, ds = setup()
    import pytest
    with pytest.raises(D.ProbeError, match="git show"):
        D.run_probe(den["mirror"], "0" * 40, f["probe"], ds["inputs"])
    with pytest.raises(D.ProbeError, match="node"):
        D.run_probe(den["mirror"], V1, {**f["probe"], "functions": ["doesNotExist"]}, ds["inputs"])


def test_rollback_patch_is_a_path_limited_reverse_patch():
    den, f, _ = setup()
    patch = R.rollback_patch(den["mirror"], V2, V1, f["paths"])
    assert patch.startswith("diff --git a/nodejs/src/services/newsPublishing/guardrails.ts")
    assert "-const KNOWN_TOKEN_RE = /(?<![A-Za-z0-9-])" in patch and patch.count("diff --git") == 1
