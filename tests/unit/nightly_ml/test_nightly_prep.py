import json
import os
import sqlite3
import stat
import subprocess
import time
import pytest
import nightly_prep as P
from conftest import FIX, FIX_SHA, sha, jl

STUBS = os.path.join(os.path.dirname(__file__), "stubs")


def git(d, *a):
    subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a], check=True, capture_output=True)


def commit(d, name, msg):
    (d / name).write_text(name + msg)
    git(d, "add", "-A")
    git(d, "commit", "-qm", msg)


@pytest.fixture
def env(tmp_path):
    repo = tmp_path / "roots" / "widgetrepo"
    repo.mkdir(parents=True)
    git(repo, "init", "-qb", "main")
    git(repo, "remote", "add", "origin", "https://example.invalid/acme/widgetrepo.git")
    for i in range(3):
        commit(repo, f"a{i}.py", f"feat: merged change {i} SECRETWORD")
    git(repo, "checkout", "-qb", "side")
    commit(repo, "b.py", "feat: needs follow-up")
    commit(repo, "b.py", "fix: follow-up")
    commit(repo, "c.py", "feat: reverted thing")
    first = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    commit(repo, "c.py", "Revert thing\n\nThis reverts commit " + first)
    base = tmp_path / "base"
    base.mkdir()
    row = lambda i, lab: {"id": f"b{i}", "area": "data", "label": lab, "messages": [{"content": "s"}, {"content": f"base prompt {i}"}, {"content": "a"}]}  # noqa: E731
    jl(base / "train_sft.jsonl", [row(i, "APPROVE" if i % 2 else "CHANGES") for i in range(10)])
    jl(
        base / "dpo.jsonl",
        [{"id": "bd", "area": "data", "basis": "x", "prompt": [{"content": "base dpo"}], "chosen": [{"content": "c"}], "rejected": [{"content": "r"}]}],
    )
    brain = tmp_path / "brain"
    db = tmp_path / "conv.db"
    con = sqlite3.connect(db)
    con.execute("create table conversation_summaries(conversation_id,agent_name,status,killed)")

    def conv(cid, rows, status="CASCADE_RUN_STATUS_IDLE"):
        d = brain / cid / ".system_generated" / "logs"
        d.mkdir(parents=True)
        jl(d / "transcript_full.jsonl", rows)
        con.execute("insert into conversation_summaries values(?,?,?,0)", (cid, "data-architect", status))

    ts = "2026-12-20T00:00:00Z"
    x = lambda kind, prompt, verdict=None, prs=(): {"kind": kind, "prompt": prompt, "response": "because", "verdict": verdict, "prs": list(prs), "ts": ts}  # noqa: E731
    conv(
        "aaaaaaaa1",
        [
            x("review", "review one", "APPROVE"),
            x("review", "review two", "REQUEST_CHANGES"),
            x("order", "ci is red on #1", prs=["?#1"]),
            x("order", "checks green #2", prs=["?#2"]),
            x("message", "hello"),
        ],
    )
    conv("bbbbbbbb1", [x("review", "still running", "APPROVE")], status="CASCADE_RUN_STATUS_RUNNING")
    con.commit()
    con.close()
    mlog = tmp_path / "md.jsonl"
    jl(mlog, [{"pr": 2, "repo": "a/widgetrepo", "head": "h", "reason": "all green"}])
    gl = tmp_path / "gitleaks"
    gl.write_text('#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = "--report-path" ] && echo "[]" > "$2"; shift; done\n')
    gl.chmod(gl.stat().st_mode | stat.S_IEXEC)
    rules = tmp_path / "names.json"
    rules.write_text(json.dumps([["N", "(?i)zed", "<OWNER>"]]))
    repos = tmp_path / "repos.txt"
    repos.write_text("otherrepo\n")
    argv = [
        "--out",
        str(tmp_path / "out"),
        "--eval",
        FIX,
        "--eval-sha",
        FIX_SHA,
        "--seed",
        "3",
        "--base-dir",
        str(base),
        "--base-train-sha",
        sha(base / "train_sft.jsonl"),
        "--base-dpo-sha",
        sha(base / "dpo.jsonl"),
        "--masker-dir",
        STUBS,
        "--name-rules",
        str(rules),
        "--repos-list",
        str(repos),
        "--repos-root",
        str(tmp_path / "roots"),
        "--brain-dir",
        str(brain),
        "--conv-db",
        str(db),
        "--merge-log",
        str(mlog),
        "--gitleaks",
        str(gl),
        "--since",
        "2000-01-01T00:00:00Z",
        "--now",
        str(time.time() + 10**6),
        "--min-new",
        "3",
        "--min-new-changes",
        "1",
        "--max-rows",
        "40",
    ]
    return dict(argv=argv, out=tmp_path / "out", tmp=tmp_path)


def setarg(argv, k, v):
    a = list(argv)
    a[a.index(k) + 1] = v
    return a


def counts(env):
    return json.load(open(env["out"] / "counts.json"))


def test_build_masks_gates_and_writes(env):
    assert P.main(env["argv"]) == 0
    c = counts(env)
    assert c["gate"]["pass"] and not c["overlap_final"] and not c["skip"]
    assert c["new_by_source_label"]["chief-workdir"]["CHANGES"] >= 2 and c["new_by_source_label"]["antigravity"] == {"APPROVE": 2, "CHANGES": 2, "unlabeled": 1}
    assert c["sources"]["transcripts"]["open_or_unknown"] == 1
    text = (env["out"] / "train_sft.jsonl").read_text()
    assert "SECRETWORD" not in text and "widgetrepo" not in text and "_commits" not in text
    for line in open(env["out"] / "SHA256SUMS"):
        h, n = line.split()
        assert sha(env["out"] / n) == h
    assert P.main(env["argv"]) == P.EXIT_INPUT  # never overwrites


def test_state_then_skip_night(env):
    assert P.main(env["argv"]) == 0
    second = setarg(env["argv"], "--out", str(env["tmp"] / "out2")) + ["--state", str(env["out"] / "state.next.json")]
    assert P.main(second) == P.EXIT_SKIP
    c = json.load(open(env["tmp"] / "out2" / "counts.json"))
    assert c["skip"] and c["unseen_labelled"] == 0 and not (env["tmp"] / "out2" / "train_sft.jsonl").exists()


def test_eval_overlap_is_excluded(env, tmp_path, eval_rows):
    ev = tmp_path / "ev.jsonl"
    jl(ev, eval_rows + [{"id": "zz", "prompt": "review one", "gold": "APPROVE", "area": "data", "conv": "nope"}])
    argv = setarg(setarg(env["argv"], "--eval", str(ev)), "--eval-sha", sha(ev))
    assert P.main(argv) == 0
    g = P.EvalGuard([{"id": "i", "prompt": "p <REPO_3> q", "conv": "cccccccc", "ref": "deadbeefcafe"}], lambda s: s)
    row = lambda **k: dict({"id": "n", "messages": [{}, {"content": "other"}]}, **k)  # noqa: E731
    assert g.hit(row(id="i")) == "id" and g.hit(row(messages=[{}, {"content": "p <REPO_3> q"}])) == "exact_prompt"
    assert g.hit(row(messages=[{}, {"content": "p <REPO> q"}])) == "prefix300"
    assert g.hit(row(conv="cccccccc")) == "conv" and g.hit(row(_commits=["deadbeef00"])) == "commit" and g.hit(row()) is None


def test_failures(env, monkeypatch, tmp_path):
    a = env["argv"]
    assert P.main(setarg(a, "--eval-sha", "0" * 64)) == P.EXIT_EVAL
    assert P.main(setarg(a, "--base-train-sha", "0" * 64)) == P.EXIT_DATA
    assert P.main(setarg(a, "--merge-log", str(tmp_path / "no"))) == P.EXIT_INPUT
    assert P.main(a[: a.index("--conv-db")] + a[a.index("--conv-db") + 2 :]) == P.EXIT_INPUT
    monkeypatch.setenv("STUB_SELFTEST", "FAIL")
    assert P.main(a) == P.EXIT_GATE


@pytest.mark.parametrize("how", ["masker", "gitleaks"])
def test_gate_failure_removes_training_files(env, monkeypatch, how):
    argv = env["argv"]
    if how == "masker":
        monkeypatch.setenv("STUB_FINDINGS", "1")
    else:
        argv = setarg(argv, "--gitleaks", "false")
    assert P.main(argv) == P.EXIT_GATE
    assert not (env["out"] / "train_sft.jsonl").exists() and not (env["out"] / "SHA256SUMS").exists()


def test_balance_and_replay():
    import random

    rows = (
        [{"area": "a", "label": "APPROVE"}] * 100 + [{"area": "a", "label": "CHANGES"}] * 10 + [{"area": "b", "label": "APPROVE"}] * 200 + [{"area": "c"}] * 300
    )
    out = P.rebalance(rows, random.Random(1))
    t = P.table(out)
    assert t["a"] == {"APPROVE": 100, "CHANGES": 50} and t["b"] == {"APPROVE": 100} and t["c"] == {"unlabeled": 150}
    assert len(P.replay(rows, 50, random.Random(1))) <= 50 and len(P.replay(rows, 10**4, random.Random(1))) == len(rows)


def test_masker_extended_rules():
    m = P.Masker(STUBS)
    out = m.text("mail a@b.co at /home/x/y ~/z host.local 10.1.2.3 127.0.0.1 sk-" + "a" * 24)
    assert out == "mail <EMAIL> at <PATH> <PATH> <HOST> <IP> 127.0.0.1 <SECRET>"
