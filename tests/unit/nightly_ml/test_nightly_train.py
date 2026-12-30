import json
import os
import shutil
import pytest
import nightly_train as T
from conftest import FIX, FIX_SHA, sha, jl

ALL_A = lambda rows: ["VERDICT: APPROVE"] * len(rows)  # noqa: E731


class StubOOM(Exception):
    pass


class Stub:
    """Fake backend: predicts gold for the stages listed in good, otherwise always APPROVE."""

    OOM = StubOOM

    def __init__(self, gold, good=("sft_dpo",), oom=0, sft_info=None, dpo_steps=3, broken=None, short=False):
        self.gold, self.good, self.oom, self.broken, self.short = gold, good, oom, broken, short
        self.sft_info = sft_info or {"steps": 2, "oom_skipped": 0}
        self.dpo_steps, self.stage, self.calls = dpo_steps, "base", []

    def __call__(self, cfg, seed, log):
        return self

    def env(self):
        return {"gpu": "stub"}

    def load_base(self):
        self.calls.append("load_base")

    def load_adapter(self, d):
        self.calls.append("load_adapter:" + os.path.basename(d))
        self.stage = "sft_only" if d.endswith("adapter_sft") else "champion"

    def generate(self, prompts, sample=False, n=1, adapter=True):
        stage = self.stage if adapter else "base"
        if self.broken == stage:
            return ["garbage"] * (len(prompts) * n)
        out = []
        for p in prompts:
            g = self.gold[p] if stage in self.good else "APPROVE"
            out += ["<think>x</think>VERDICT: " + ("APPROVE" if g == "APPROVE" else "REQUEST_CHANGES")] * n
        return out[1:] if self.short else out

    def train_sft(self, rows):
        self.stage = "sft_only"
        return dict(self.sft_info)

    def train_dpo(self, pairs, maxlen):
        if self.oom:
            self.oom -= 1
            raise StubOOM()
        self.stage = "sft_dpo"
        return {"steps": self.dpo_steps, "max_len": maxlen}

    def snapshot(self):
        return self.stage

    def restore(self, s):
        self.stage = s

    def save(self, d):
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "adapter_model.safetensors"), "w").write("x" * 100)


@pytest.fixture
def env(tmp_path, eval_rows):
    data = tmp_path / "data"
    data.mkdir()
    tr = [
        {
            "id": "t1",
            "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "train prompt"}, {"role": "assistant", "content": "VERDICT: APPROVE"}],
        }
    ]
    dp = [
        {
            "id": "d1",
            "area": "data",
            "prompt": [{"role": "user", "content": "dpo prompt"}],
            "chosen": [{"role": "assistant", "content": "VERDICT: APPROVE"}],
            "rejected": [{"role": "assistant", "content": "no"}],
        }
    ]
    jl(data / "train_sft.jsonl", tr)
    jl(data / "dpo.jsonl", dp)
    (data / "SHA256SUMS").write_text("".join(f"{sha(data / n)}  {n}\n" for n in ("train_sft.jsonl", "dpo.jsonl")))
    champ = tmp_path / "champ"
    champ.mkdir()
    (champ / "adapter_model.safetensors").write_text("w")
    (champ / "adapter_config.json").write_text("{}")
    (tmp_path / "rule.json").write_text("{}")
    argv = [
        "--data-dir",
        str(data),
        "--eval",
        FIX,
        "--champion-dir",
        str(champ),
        "--rule-v2",
        str(tmp_path / "rule.json"),
        "--run-dir",
        str(tmp_path / "run"),
        "--seed",
        "1",
    ]
    gold = {r["prompt"]: r["gold"] for r in eval_rows}
    return dict(argv=argv, gold=gold, data=data, champ=champ, run=tmp_path / "run", adapter_sha=sha(champ / "adapter_model.safetensors"))


def go(env, be, argv=None, eval_sha=FIX_SHA, adapter_sha=None, cfg=None):
    return T.main(
        argv or env["argv"], backend_factory=be, cfg=dict({"chunk_bytes": 64}, **(cfg or {})), eval_sha=eval_sha, adapter_sha=adapter_sha or env["adapter_sha"]
    )


def results(env):
    return json.load(open(env["run"] / "results.json"))


def test_keep_run_computes_champion_live_and_packages(env):
    assert go(env, Stub(env["gold"])) == 0
    r = results(env)
    assert r["status"] == "completed" and r["keep_or_revert"]["decision"] == "KEEP" and r["candidate"] == "sft_dpo"
    assert r["champion"]["overall"]["balanced_accuracy"] == 0.5 and r["sft_dpo"]["overall"]["balanced_accuracy"] == 1.0
    assert r["constant"]["overall"]["changes_recall"] == 0 and r["base"]["self_consistency"]["samples"] == 5
    assert r["keep_or_revert_v2"]["info_only"] and r["sft_only_info"]["decision"] == "REVERT"
    out = env["run"] / "out"
    for line in open(out / "SHA256SUMS"):
        h, n = line.split()
        assert sha(out / n if (out / n).exists() else env["run"] / n) == h
    joined = b"".join((out / n).read_bytes() for n in sorted(os.listdir(out)) if n.startswith("adapter_final"))
    assert joined == (env["run"] / "adapter_final.tgz").read_bytes()


def test_champion_score_follows_the_model_not_a_constant(env):
    assert go(env, Stub(env["gold"], good=("champion", "sft_only", "sft_dpo"))) == 0
    r = results(env)
    assert r["champion"]["overall"]["balanced_accuracy"] == 1.0 and r["keep_or_revert"]["decision"] == "REVERT"


def test_resume_skips_sft_and_rejects_other_run(env):
    class Boom(Stub):
        def train_dpo(self, *a):
            raise ValueError("preempted")

    assert go(env, Boom(env["gold"])) == T.EXIT_TRAIN
    assert results(env)["status"] == "failed"
    be = Stub(env["gold"])
    assert go(env, be) == 0
    assert "load_adapter:adapter_sft" in be.calls and results(env)["resumed"]
    other = env["argv"][:-1] + ["2"]
    assert go(env, Stub(env["gold"]), argv=other) == T.EXIT_DATA


def test_oom_ladder_then_sft_only(env):
    assert go(env, Stub(env["gold"], oom=1)) == 0
    assert [a["max_len"] for a in results(env)["dpo"]["attempts"]] == [2560, 2048]
    shutil.rmtree(env["run"])
    assert go(env, Stub(env["gold"], oom=2, good=("sft_only",))) == 0
    r = results(env)
    assert r["candidate"] == "sft_only" and r["dpo"]["stage"] == "sft_only" and r["sft_dpo"] is None


@pytest.mark.parametrize("kw,code", [(dict(eval_sha="0" * 64), T.EXIT_EVAL), (dict(adapter_sha="0" * 64), T.EXIT_ADAPTER)])
def test_sha_failures(env, kw, code):
    assert go(env, Stub(env["gold"]), **kw) == code
    assert results(env)["status"] == "failed"


@pytest.mark.parametrize("be_kw,cfg", [(dict(broken="champion"), {}), (dict(sft_info={"steps": 0}), {}), (dict(dpo_steps=0), {}), (dict(short=True), {})])
def test_training_failures_never_complete(env, be_kw, cfg):
    assert go(env, Stub(env["gold"], **be_kw), cfg=cfg) == T.EXIT_TRAIN
    r = results(env)
    assert r["status"] == "failed" and "keep_or_revert" not in r
    assert "DONE" not in (env["run"] / "train.log").read_text()


def test_missing_inputs_data_and_budget(env, tmp_path):
    bad = list(env["argv"])
    bad[bad.index("--champion-dir") + 1] = str(tmp_path / "nope")
    assert go(env, Stub(env["gold"]), argv=bad) == T.EXIT_ADAPTER
    bad = list(env["argv"])
    bad[bad.index("--eval") + 1] = str(tmp_path / "nope")
    assert go(env, Stub(env["gold"]), argv=bad) == T.EXIT_INPUT
    (env["champ"] / "adapter_config.json").unlink()
    assert go(env, Stub(env["gold"])) == T.EXIT_ADAPTER
    (env["champ"] / "adapter_config.json").write_text("{}")
    with open(env["data"] / "dpo.jsonl", "a") as f:
        f.write("\n")
    assert go(env, Stub(env["gold"])) == T.EXIT_DATA


def test_budget_exceeded(env, monkeypatch):
    ticks = iter(range(0, 10**6, 100))
    r = T.Run(T.parse_args(env["argv"] + ["--max-seconds", "1"]), Stub(env["gold"]), dict(T.CFG), FIX_SHA, env["adapter_sha"], clock=lambda: next(ticks))
    with pytest.raises(T.RunError) as e:
        r.go()
    assert e.value.code == T.EXIT_BUDGET


def test_load_data_errors(env, eval_rows):
    d = env["data"]
    jl(d / "train_sft.jsonl", [{"id": eval_rows[0]["id"], "messages": [{}, {"content": eval_rows[0]["prompt"]}, {}]}])
    (d / "SHA256SUMS").write_text("".join(f"{sha(d / n)}  {n}\n" for n in ("train_sft.jsonl", "dpo.jsonl")))
    with pytest.raises(T.RunError, match="overlap"):
        T.load_data(str(d), eval_rows)
    jl(d / "train_sft.jsonl", [])
    (d / "SHA256SUMS").write_text("".join(f"{sha(d / n)}  {n}\n" for n in ("train_sft.jsonl", "dpo.jsonl")))
    with pytest.raises(T.RunError, match="empty"):
        T.load_data(str(d), eval_rows)
    (d / "SHA256SUMS").unlink()
    with pytest.raises(T.RunError, match="SHA256SUMS"):
        T.load_data(str(d), eval_rows)


def test_metric_math():
    m = T.metrics(["APPROVE", "APPROVE", "APPROVE", "CHANGES"], ["APPROVE", "APPROVE", "CHANGES", None])
    assert m["approve_recall"] == 0.6667 and m["changes_recall"] == 0 and m["balanced_accuracy"] == 0.3333
    assert m["macro_f1"] == 0.4 and m["parse_rate"] == 0.75 and m["accuracy"] == 0.5
    assert T.metrics(["APPROVE"], ["APPROVE"])["changes_recall"] is None


def test_verdict_parsing():
    assert T.verdict("<think>VERDICT: APPROVE</think> VERDICT: **REQUEST_CHANGES") == "CHANGES"
    assert T.verdict("I would REJECT, no APPROVE") == "APPROVE"
    assert T.verdict("nothing") is None and T.verdict(None) is None


def rep(overall, areas):
    k = ("accuracy", "balanced_accuracy", "macro_f1", "changes_recall", "approve_recall")
    return {"overall": {x: overall for x in k}, "by_area": {a: {"n": n, "balanced_accuracy": b, "changes_recall": c} for a, (n, b, c) in areas.items()}}


def test_keep_rules_strict_and_v2():
    champ = rep(0.8, {"big": (30, 0.8, 0.8), "small": (10, 0.8, 0.5), "tiny": (3, 1.0, 1.0)})
    cand = rep(0.9, {"big": (30, 0.8, 0.8), "small": (10, 0.76, 0.5), "tiny": (3, 0.0, 0.0)})
    assert T.keep_or_revert(cand, champ)["decision"] == "REVERT" and T.keep_or_revert(cand, champ)["regressed_areas"] == ["small"]
    assert T.keep_or_revert_v2(cand, champ)["decision"] == "KEEP"
    worse = rep(0.9, {"big": (30, 0.79, 0.8), "small": (10, 0.9, 0.4), "tiny": (3, 1, 1)})
    assert T.keep_or_revert_v2(worse, champ)["regressed_areas"] == ["big", "small"]
    assert T.keep_or_revert(rep(0.8, {}), rep(0.8, {}))["decision"] == "REVERT"


def test_dpo_selection_prefers_new_and_balances():
    mk = lambda a, v, new, i: {"area": a, "chosen": [{"content": "VERDICT: " + v}], "new": new, "i": i}  # noqa: E731
    pool = [mk("x", "APPROVE", False, i) for i in range(10)] + [mk("x", "APPROVE", True, 99), mk("x", "REJECT", False, 50), mk("y", "APPROVE", False, 1)]
    sel = T.select_dpo(pool, 4, 1)
    assert len(sel) == 4 and any(d["i"] == 99 for d in sel) and sum(d["area"] == "y" for d in sel) == 2
    assert T.select_dpo([], 4, 1) == []


def test_default_backend_pins_versions(monkeypatch):
    seen = {}
    monkeypatch.setattr(T.subprocess, "run", lambda c, check: seen.update(cmd=c))
    import sys
    import types

    monkeypatch.setitem(sys.modules, "nightly_backend", types.SimpleNamespace(TorchBackend=lambda *a: "be"))
    assert T.default_backend({}, 1, print) == "be" and "transformers==5.27.1" in seen["cmd"]
