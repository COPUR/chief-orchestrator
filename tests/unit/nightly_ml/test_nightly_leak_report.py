import json
import os
import pathlib
import shutil
import sys

import pytest

import nightly_prep as P
from conftest import FIX, FIX_SHA, sha

# Reuse the preparation fixture and helpers.
from tests.unit.nightly_ml.test_nightly_prep import env, setarg  # noqa: F401

ROOT = pathlib.Path(__file__).resolve().parents[3]
FAKE = "FAKEONLY" + "Credential" + "7Hq29LmX83"


@pytest.fixture
def leaking(env, monkeypatch):
    monkeypatch.setitem(sys.modules, "mask", sys.modules.get("mask"))
    sys.modules.pop("mask", None)
    monkeypatch.setattr(sys, "path", list(sys.path))
    d = env["tmp"] / "run"
    d.mkdir()
    env["out"] = d / "data"
    env["argv"] = setarg(env["argv"], "--out", str(env["out"]))
    gl = env["tmp"] / "detecting-gitleaks"
    gl.write_text(
        "#!" + sys.executable + "\n"
        + """import json, pathlib, sys
root = pathlib.Path(sys.argv[2])
secret = "FAKEONLY" + "Credential" + "7Hq29LmX83"
hits = []
for p in sorted(root.rglob("*")):
    if p.is_file():
        for i, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
            if secret in line:
                hits.append({"File": str(p), "RuleID": "generic-api-key", "Secret": secret,
                             "Match": secret, "StartLine": i, "EndLine": i})
            if os.environ.get("PERSIST") and "PERSISTENT_LEAK" in line and secret not in line:
                hits.append({"File": str(p), "RuleID": "persistent-rule", "Secret": "",
                             "Match": "", "StartLine": i, "EndLine": i})
pathlib.Path(sys.argv[sys.argv.index("--report-path") + 1]).write_text(json.dumps(hits))
""".replace("import json,", "import os, json,", 1)
    )
    gl.chmod(0o755)
    env["argv"] = setarg(env["argv"], "--gitleaks", str(gl))
    return env


def inject(monkeypatch, fn, change):
    original = P.dump_jsonl
    done = set()

    def wrapped(path, rows):
        name = os.path.basename(path)
        if name == fn and name not in done:
            rows = [dict(r) for r in rows]
            rows[0] = json.loads(json.dumps(rows[0]))
            change(rows[0])
            done.add(name)
        return original(path, rows)

    monkeypatch.setattr(P, "dump_jsonl", wrapped)


def content(row, value):
    if "messages" in row:
        row["messages"][2]["content"] = value
    else:
        row["chosen"][0]["content"] = value


def report(env):
    return json.loads(pathlib.Path(P.leak_report_path(str(env["out"]))).read_text())


def assert_clean(env):
    for p in env["out"].iterdir():
        if p.is_file():
            assert FAKE not in p.read_text()
    text = pathlib.Path(P.leak_report_path(str(env["out"]))).read_text()
    assert FAKE not in text
    assert str(env["tmp"]) not in text
    assert json.loads((env["out"] / "counts.json").read_text())["gate"]["pass"]
    assert sha(FIX) == FIX_SHA
    for line in (env["out"] / "SHA256SUMS").read_text().splitlines():
        h, name = line.split()
        assert sha(env["out"] / name) == h


@pytest.mark.parametrize("fn", ["train_sft.jsonl", "dpo.jsonl"])
def test_fake_secret_is_redacted_reported_and_preparation_succeeds(leaking, monkeypatch, capsys, fn):
    env = leaking
    ids = []

    def change(row):
        ids.append(row["id"])
        content(row, "before " + FAKE + " after")

    inject(monkeypatch, fn, change)
    calls = []
    original = P.Masker.gate

    def gate(self, d, gitleaks):
        result = original(self, d, gitleaks)
        calls.append(result)
        return result

    monkeypatch.setattr(P.Masker, "gate", gate)
    assert P.main(env["argv"]) == 0
    captured = capsys.readouterr()
    assert FAKE not in captured.out + captured.err
    assert "LEAK_REPORT" in captured.err
    assert not calls[0]["pass"] and calls[-1]["pass"]
    rep = report(env)
    assert rep["total"] == 1 and rep["redacted"] == 1 and rep["dropped"] == 0
    assert rep["by_rule"] == {"generic-api-key": 1}
    finding = rep["findings"][0]
    assert finding["file"] == fn and finding["record_id"] == ids[0]
    assert finding["action"] == "redacted"
    assert "before <REDACTED> after" in (env["out"] / fn).read_text()
    assert_clean(env)


@pytest.mark.parametrize("persistent", [False, True])
def test_unsafe_or_surviving_match_drops_only_affected_record(leaking, monkeypatch, persistent):
    env = leaking
    ids = []

    def change(row):
        if persistent:
            content(row, FAKE + " PERSISTENT_LEAK")
        else:
            row["conv"] = FAKE
        ids.append(row["id"])

    monkeypatch.setenv("PERSIST", "1" if persistent else "")
    inject(monkeypatch, "train_sft.jsonl", change)
    assert P.main(env["argv"]) == 0
    rep = report(env)
    assert any(f["action"] == "dropped" and f["record_id"] == ids[0] for f in rep["findings"])
    rows = P.load_jsonl(env["out"] / "train_sft.jsonl")
    assert rows
    assert not any(FAKE in json.dumps(r) or "PERSISTENT_LEAK" in json.dumps(r) for r in rows)
    assert json.loads((env["out"] / "counts.json").read_text())["train_rows"] == len(rows)
    assert_clean(env)


def test_extended_and_masker_matches_are_redacted(leaking, monkeypatch):
    env = leaking
    masker_dir = env["tmp"] / "masker"
    shutil.copytree(ROOT / "tests/unit/nightly_ml/stubs", masker_dir)
    (masker_dir / "mask.py").write_text(
        """import json, pathlib, re, sys
SCAN = [("TEST_MASK", re.compile("MASK" + "MEVALUE"))]
def mask_text(s):
    return SCAN[0][1].sub("<SECRET>", s)
if __name__ == "__main__":
    if sys.argv[1] == "selftest":
        print(json.dumps({"result": "PASS"}))
    else:
        root = pathlib.Path(sys.argv[sys.argv.index("--in") + 1])
        n = sum(len(SCAN[0][1].findall(p.read_text())) for p in root.iterdir() if p.is_file())
        print(json.dumps({"regex_findings": n}))
"""
    )
    env["argv"] = setarg(env["argv"], "--masker-dir", str(masker_dir))
    email = "synthetic.person" + "@" + "example.invalid"
    inject(monkeypatch, "train_sft.jsonl", lambda r: content(r, "MASK" + "MEVALUE " + email))
    assert P.main(env["argv"]) == 0
    rep = report(env)
    assert set(rep["by_rule"]) == {"TEST_MASK", "EMAIL"}
    assert rep["redacted"] == 2
    text = (env["out"] / "train_sft.jsonl").read_text()
    assert email not in text and "MASKMEVALUE" not in text
    assert_clean(env)


def test_unmapped_scanner_finding_is_isolated_and_dropped(leaking, monkeypatch):
    env = leaking
    # A scanner can report a decoded value that is absent from the stored field.
    monkeypatch.setattr(
        P,
        "_gitleaks_details",
        lambda d, g: [{"File": str(pathlib.Path(d) / "train_sft.jsonl"), "RuleID": "generic-api-key",
                       "Secret": "different-decoded-value"}],
    )
    ids = []

    def change(row):
        ids.append(row["id"])
        content(row, FAKE)

    inject(monkeypatch, "train_sft.jsonl", change)
    assert P.main(env["argv"]) == 0
    rep = report(env)
    assert rep["dropped_records"] == 1
    assert rep["findings"][0]["action"] == "dropped"
    assert_clean(env)


def test_redaction_that_overlaps_locked_eval_drops_record(leaking, monkeypatch):
    env = leaking
    original = P.EvalGuard.hit

    def hit(self, row, new=True):
        if "<REDACTED>" in json.dumps(row):
            return "exact_prompt"
        return original(self, row, new=new)

    monkeypatch.setattr(P.EvalGuard, "hit", hit)
    inject(monkeypatch, "train_sft.jsonl", lambda r: content(r, FAKE))
    assert P.main(env["argv"]) == 0
    finding = report(env)["findings"][0]
    assert finding["action"] == "dropped"
    assert finding["reason"] == "eval_overlap_after_redaction"
    assert_clean(env)


def test_clean_preparation_writes_empty_local_report(leaking):
    assert P.main(leaking["argv"]) == 0
    rep = report(leaking)
    assert rep["total"] == 0 and rep["findings"] == []
    assert not (leaking["out"] / "leak_report.json").exists()


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="gitleaks is not installed")
def test_real_gitleaks_match_is_redacted(leaking, monkeypatch):
    env = leaking
    env["argv"] = setarg(env["argv"], "--gitleaks", shutil.which("gitleaks"))
    fake = "ghp_" + "aB3dE5fG7hJ9kL2mN4pQ6rS8tU1vW3xY5zA7"
    # The extended scanner also detects this token; both gates must be clean afterwards.
    inject(monkeypatch, "train_sft.jsonl", lambda r: content(r, "value " + fake))
    assert P.main(env["argv"]) == 0
    rep = report(env)
    assert any(f["gate"] == "gitleaks" and f["action"] == "redacted" for f in rep["findings"])
    assert fake not in (env["out"] / "train_sft.jsonl").read_text()
    assert fake not in json.dumps(rep)
    assert_clean(env)
