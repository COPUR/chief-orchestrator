#!/usr/bin/env python3
"""nightly_train.py - one night's decision-model run on Colab (L4): SFT then DPO from the run4_sft champion.

Scores constant / base / champion (run4_sft) / SFT-only / SFT+DPO live on locked eval v2m and writes an
ADVISORY keep-or-revert. Never promotes. Writes results.json after every stage; status is "completed"
only if every stage ran. Torch lives in nightly_backend.py so this module is testable without a GPU.
Exit codes: 0 completed (KEEP or REVERT), 2 missing input, 3 locked-eval sha, 4 data sha/overlap,
5 champion adapter, 6 training/eval failure, 7 time budget exceeded.
"""

import argparse
import collections
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tarfile
import time
import traceback

LOCKED_EVAL_SHA = "47c0ebdd5ea95a290222e6d092ea8c571f1e0de206409da629fcc2c97740fb45"  # locked eval v2m (v2 masked with the stricter rules, locked 2026-12-27)
CHAMPION_WEIGHTS_SHA = "b245cd326233717bba20c4b8622b5852c8d99f2ea4f396fad27df47eefa32ad1"  # run4_sft adapter_model.safetensors
RULE_V2_SHA = "928f3ced50e35c8eb5c064873c2cb025d08daf633c7ff041df8619819f826362"
EXIT_INPUT, EXIT_EVAL, EXIT_DATA, EXIT_ADAPTER, EXIT_TRAIN, EXIT_BUDGET = 2, 3, 4, 5, 6, 7
CFG = {
    "base_model": "Qwen/Qwen3.5-9B",
    "max_seq_len": 3072,
    "sft_lr": 1e-4,
    "grad_accum": 8,
    "sft_max_rows": 1600,
    "dpo_beta": 0.3,
    "dpo_lr": 1e-5,
    "dpo_max_pairs": 240,
    "dpo_ladder": [2560, 2048],
    "max_new_tokens": 160,
    "sc_n": 30,
    "sc_samples": 5,
    "sc_temperature": 0.7,
    "min_parse_rate": 0.9,
    "max_oom_skip_frac": 0.05,
    "chunk_bytes": 10_000_000,
}
VL = re.compile(r"VERDICT:\s*\**\s*(APPROVE|REQUEST_CHANGES|CHANGES_REQUESTED|REJECT)")
VA = re.compile(r"\b(APPROVE|REQUEST_CHANGES|CHANGES_REQUESTED|REJECT)\b")


class RunError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def fsha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def load_jsonl(p):
    with open(p) as f:
        return [json.loads(line) for line in f if line.strip()]


def verdict(t):
    t = re.sub(r"<think>.*?</think>", " ", t or "", flags=re.S)
    m = VL.search(t)
    v = m.group(1) if m else (VA.findall(t) or [None])[-1]
    return None if v is None else ("APPROVE" if v == "APPROVE" else "CHANGES")


def metrics(golds, preds):
    n = len(golds)
    out = {"n": n, "n_changes": golds.count("CHANGES"), "n_approve": golds.count("APPROVE")}
    out["accuracy"] = round(sum(g == p for g, p in zip(golds, preds)) / n, 4) if n else None
    rec, f1s = {}, []
    for c in ("APPROVE", "CHANGES"):
        gi = [i for i, g in enumerate(golds) if g == c]
        rec[c] = sum(preds[i] == c for i in gi) / len(gi) if gi else None
        tp = sum(g == c and p == c for g, p in zip(golds, preds))
        fp = sum(g != c and p == c for g, p in zip(golds, preds))
        fn = sum(g == c and p != c for g, p in zip(golds, preds))
        f1s.append(0.0 if tp == 0 else 2 * tp / (2 * tp + fp + fn))
    out["approve_recall"] = None if rec["APPROVE"] is None else round(rec["APPROVE"], 4)
    out["changes_recall"] = None if rec["CHANGES"] is None else round(rec["CHANGES"], 4)
    vals = [v for v in rec.values() if v is not None]
    out["balanced_accuracy"] = round(sum(vals) / len(vals), 4) if vals else None
    out["macro_f1"] = round(sum(f1s) / 2, 4)
    out["parse_rate"] = round(sum(p is not None for p in preds) / n, 4) if n else None
    return out


def report(ev, preds):
    golds = [r["gold"] for r in ev]
    o = {"overall": metrics(golds, preds), "by_area": {}, "by_case": {}}
    for a in sorted({r["area"] for r in ev}):
        ix = [i for i, r in enumerate(ev) if r["area"] == a]
        o["by_area"][a] = metrics([golds[i] for i in ix], [preds[i] for i in ix])
    for c in sorted({str(r.get("case")) for r in ev}):
        ix = [i for i, r in enumerate(ev) if str(r.get("case")) == c]
        o["by_case"][c] = round(sum(preds[i] == golds[i] for i in ix) / len(ix), 4)
    return o


def sc_subset(ev, n):
    ch = sorted([r for r in ev if r["gold"] == "CHANGES"], key=lambda r: r["id"])
    ap = sorted([r for r in ev if r["gold"] == "APPROVE"], key=lambda r: r["id"])
    return ch[: n // 2] + ap[: n - min(len(ch), n // 2)]


def self_consistency(rows, outs, k, temperature):
    full = share = mv = 0
    for i, r in enumerate(rows):
        c = collections.Counter(verdict(x) for x in outs[i * k : (i + 1) * k])
        top, cnt = c.most_common(1)[0]
        full += cnt == k
        share += cnt / k
        mv += top == r["gold"]
    n = max(1, len(rows))
    return {
        "n": len(rows),
        "samples": k,
        "temperature": temperature,
        "full_agreement_rate": round(full / n, 4),
        "mean_majority_share": round(share / n, 4),
        "majority_vote_accuracy": round(mv / n, 4),
    }


KEYS = ("balanced_accuracy", "macro_f1", "changes_recall")


def beats(cand, champ):
    return all((cand["overall"][k] or 0) > (champ["overall"][k] or 0) for k in KEYS)


def _ba(rep, area):
    return (rep["by_area"].get(area) or {}).get("balanced_accuracy") or 0


def keep_or_revert(cand, champ):
    """Pre-registered strict rule (the decision)."""
    bad = [a for a, m in champ["by_area"].items() if m["n"] >= 5 and _ba(cand, a) < _ba(champ, a)]
    b = beats(cand, champ)
    return {
        "rule": "strict v1",
        "advisory_only": True,
        "beats_champion": b,
        "regressed_areas": bad,
        "decision": "KEEP" if b and not bad else "REVERT",
        "champion_vs_candidate": {k: [champ["overall"][k], cand["overall"][k]] for k in ("accuracy",) + KEYS + ("approve_recall",)},
    }


def keep_or_revert_v2(cand, champ):
    """Small-area tolerance rule. Information only: its owner approval is unverified."""
    bad = []
    for a, m in champ["by_area"].items():
        if m["n"] < 5:
            continue
        drop = _ba(champ, a) - _ba(cand, a)
        if m["n"] >= 30:
            if drop > 1e-9:
                bad.append(a)
        else:
            cr = (cand["by_area"].get(a) or {}).get("changes_recall") or 0
            if drop > 0.05 + 1e-9 or cr < (m.get("changes_recall") or 0):
                bad.append(a)
    b = beats(cand, champ)
    return {"rule": "v2 (info only)", "info_only": True, "beats_champion": b, "regressed_areas": bad, "decision": "KEEP" if b and not bad else "REVERT"}


def _side(d):
    c = d["chosen"]
    return verdict(c[-1]["content"] if isinstance(c, list) else c) or "none"


def select_dpo(pairs, n, seed):
    """Area x chosen-verdict balanced selection; tonight's new pairs are used before replay pairs."""
    areas = sorted({d["area"] for d in pairs})
    if not areas:
        return []
    quota, out, rnd = n // len(areas), [], random.Random(seed)
    for a in areas:
        groups = collections.defaultdict(list)
        for d in pairs:
            if d["area"] == a:
                groups[_side(d)].append(d)
        keys = sorted(groups)
        for k in keys:
            rnd.shuffle(groups[k])
            groups[k].sort(key=lambda d: not d.get("new"))
        for i in range(quota):
            k = keys[i % len(keys)]
            g = groups[k]
            out.append(g[(i // len(keys)) % len(g)])
    rnd.shuffle(out)
    return out


def check_inputs(a):
    for p in (a.eval, a.data_dir, a.champion_dir, a.rule_v2):
        if not os.path.exists(p):
            raise RunError(EXIT_ADAPTER if p == a.champion_dir else EXIT_INPUT, "missing input: " + os.path.basename(p))


def check_eval(path, sha):
    if fsha(path) != sha:
        raise RunError(EXIT_EVAL, "locked eval sha mismatch")


def check_adapter(d, sha):
    w, c = os.path.join(d, "adapter_model.safetensors"), os.path.join(d, "adapter_config.json")
    if not (os.path.isfile(w) and os.path.isfile(c)):
        raise RunError(EXIT_ADAPTER, "champion adapter files missing")
    if fsha(w) != sha:
        raise RunError(EXIT_ADAPTER, "champion adapter sha mismatch")


def load_data(data_dir, ev):
    sums = os.path.join(data_dir, "SHA256SUMS")
    if not os.path.isfile(sums):
        raise RunError(EXIT_DATA, "no SHA256SUMS in data dir")
    want = {}
    with open(sums) as f:
        for line in f:
            h, n = line.split()
            want[n] = h
    for n in ("train_sft.jsonl", "dpo.jsonl"):
        p = os.path.join(data_dir, n)
        if n not in want or not os.path.isfile(p) or fsha(p) != want[n]:
            raise RunError(EXIT_DATA, "data sha mismatch: " + n)
    tr, dp = load_jsonl(os.path.join(data_dir, "train_sft.jsonl")), load_jsonl(os.path.join(data_dir, "dpo.jsonl"))
    if not tr or not dp:
        raise RunError(EXIT_DATA, "empty train or dpo file")

    def norm(s):
        return re.sub(r"\s+", " ", s)[:300]

    ids = {e["id"] for e in ev}
    pre = {norm(e["prompt"]) for e in ev}
    users = [r["messages"][1]["content"] for r in tr] + [d["prompt"][-1]["content"] for d in dp]
    hits = sum(r["id"] in ids for r in tr + dp) + sum(norm(u) in pre for u in users)
    if hits:
        raise RunError(EXIT_DATA, f"train/eval overlap: {hits}")
    return tr, dp, {n: want[n] for n in ("train_sft.jsonl", "dpo.jsonl")}


def chunk(path, out_dir, size):
    names = []
    with open(path, "rb") as f:
        for i, b in enumerate(iter(lambda: f.read(size), b"")):
            n = f"{os.path.basename(path)}.part{i:03d}"
            with open(os.path.join(out_dir, n), "wb") as g:
                g.write(b)
            names.append(n)
    return names


def package(run_dir, size):
    """Tar outputs, split into parts, write out/SHA256SUMS (whole files first, then parts)."""
    out = os.path.join(run_dir, "out")
    os.makedirs(out, exist_ok=True)
    sums = []
    sets = {
        "eval_out.tgz": [f for f in os.listdir(run_dir) if f.startswith("preds_") or f in ("results.json", "train.log")],
        "adapter_final.tgz": ["adapter_final"],
    }
    for tgz, members in sets.items():
        p = os.path.join(run_dir, tgz)
        with tarfile.open(p, "w:gz") as t:
            for m in members:
                if os.path.exists(os.path.join(run_dir, m)):
                    t.add(os.path.join(run_dir, m), arcname=m)
        sums.append((fsha(p), tgz))
        sums += [(fsha(os.path.join(out, n)), n) for n in chunk(p, out, size)]
    with open(os.path.join(out, "SHA256SUMS"), "w") as f:
        f.writelines(f"{h}  {n}\n" for h, n in sums)


class Run:
    def __init__(self, a, backend_factory, cfg, eval_sha, adapter_sha, clock=time.time):
        self.a, self.factory, self.cfg, self.eval_sha, self.adapter_sha, self.clock = a, backend_factory, cfg, eval_sha, adapter_sha, clock
        os.makedirs(a.run_dir, exist_ok=True)
        self.rp = os.path.join(a.run_dir, "results.json")
        self.res = {}
        self.t0 = clock()

    def log(self, *m):
        line = time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + " ".join(str(x) for x in m)
        with open(os.path.join(self.a.run_dir, "train.log"), "a") as f:
            f.write(line + "\n")
        print(line, flush=True)

    def save(self):
        with open(self.rp + ".tmp", "w") as f:
            json.dump(self.res, f, indent=1)
        os.replace(self.rp + ".tmp", self.rp)

    def stage(self, name, value):
        self.res[name] = value
        self.save()
        self.log("STAGE", name)

    def budget(self):
        if self.a.max_seconds and self.clock() - self.t0 > self.a.max_seconds:
            raise RunError(EXIT_BUDGET, "time budget exceeded")

    def evaluate(self, be, ev, tag, adapter=True):
        self.budget()
        c = self.cfg
        outs = be.generate([r["prompt"] for r in ev], sample=False, n=1, adapter=adapter)
        if len(outs) != len(ev):
            raise RunError(EXIT_TRAIN, "generation count mismatch")
        preds = [verdict(o) for o in outs]
        rep = report(ev, preds)
        sub = sc_subset(ev, c["sc_n"])
        so = be.generate([r["prompt"] for r in sub], sample=True, n=c["sc_samples"], adapter=adapter)
        rep["self_consistency"] = self_consistency(sub, so, c["sc_samples"], c["sc_temperature"])
        with open(os.path.join(self.a.run_dir, f"preds_{tag}.json"), "w") as f:
            json.dump([{"id": r["id"], "area": r["area"], "gold": r["gold"], "pred": p, "out": o[:600]} for r, p, o in zip(ev, preds, outs)], f, indent=1)
        self.log("eval", tag, json.dumps(rep["overall"]))
        if adapter and rep["overall"]["parse_rate"] < c["min_parse_rate"]:
            raise RunError(EXIT_TRAIN, f"{tag} parse_rate too low: model or adapter is broken")
        return rep

    def go(self):
        a, c = self.a, self.cfg
        check_inputs(a)
        check_eval(a.eval, self.eval_sha)
        check_adapter(a.champion_dir, self.adapter_sha)
        if fsha(a.rule_v2) != RULE_V2_SHA and self.eval_sha == LOCKED_EVAL_SHA:
            raise RunError(EXIT_INPUT, "keep_or_revert_v2 rule file sha mismatch")
        ev = load_jsonl(a.eval)
        tr, dp, data_sha = load_data(a.data_dir, ev)
        key = {"data": data_sha, "eval": self.eval_sha, "champion": self.adapter_sha, "seed": a.seed, "cfg": c}
        if os.path.exists(self.rp):
            with open(self.rp) as f:
                old = json.load(f)
            if old.get("key") != json.loads(json.dumps(key)):
                raise RunError(EXIT_DATA, "run dir belongs to a different run; use a new one")
            self.res = old
        self.res.update(status="running", key=key, resumed="sft" in self.res, eval_sha256_start=self.eval_sha)
        self.res.pop("error", None)
        self.save()
        self.log("eval", len(ev), "train", len(tr), "dpo", len(dp))
        be = self.factory(c, a.seed, self.log)
        self.stage("env", be.env())
        const = collections.Counter(r["gold"] for r in ev).most_common(1)[0][0]
        self.stage("constant", report(ev, [const] * len(ev)))
        be.load_base()
        if "base" not in self.res:
            self.stage("base", self.evaluate(be, ev, "base", adapter=False))
        sft_dir = os.path.join(a.run_dir, "adapter_sft")
        resume = "sft" in self.res and os.path.isdir(sft_dir)
        be.load_adapter(sft_dir if resume else a.champion_dir)
        if "champion" not in self.res:
            if resume:
                raise RunError(EXIT_DATA, "resume without a champion score")
            self.stage("champion", self.evaluate(be, ev, "champion"))
        if not resume:
            self.budget()
            rows = tr[: c["sft_max_rows"]]
            info = be.train_sft(rows)
            if not info.get("steps") or info.get("oom_skipped", 0) > c["max_oom_skip_frac"] * len(rows):
                raise RunError(EXIT_TRAIN, "SFT did not train (no steps or too many OOM skips)")
            be.save(sft_dir)
            tgz = os.path.join(a.run_dir, "adapter_sft.tgz")
            with tarfile.open(tgz, "w:gz") as t:
                t.add(sft_dir, arcname="adapter_sft")
            info["adapter_sft_tgz_sha256"] = fsha(tgz)
            self.res.pop("sft_only", None)
            self.stage("sft", info)
        if "sft_only" not in self.res:
            self.stage("sft_only", self.evaluate(be, ev, "sft_only"))
        if "sft_dpo" not in self.res:
            self.dpo(be, ev, dp)
        check_eval(a.eval, self.eval_sha)
        cand_name = "sft_dpo" if self.res["sft_dpo"] is not None else "sft_only"
        cand, champ = self.res[cand_name], self.res["champion"]
        self.res["candidate"] = cand_name
        self.stage("keep_or_revert", keep_or_revert(cand, champ))
        self.res["keep_or_revert_v2"] = keep_or_revert_v2(cand, champ)
        self.res["sft_only_info"] = keep_or_revert(self.res["sft_only"], champ)
        be.save(os.path.join(a.run_dir, "adapter_final"))
        self.res.update(eval_sha256_end=fsha(a.eval), eval_unchanged=True, total_seconds=round(self.clock() - self.t0), status="completed")
        self.save()
        self.log("DECISION", self.res["keep_or_revert"]["decision"], "(advisory)")
        package(a.run_dir, c["chunk_bytes"])
        self.log("DONE")

    def dpo(self, be, ev, dp):
        pairs = select_dpo(dp, self.cfg["dpo_max_pairs"], self.a.seed)
        snap = be.snapshot()
        attempts = []
        for ml in self.cfg["dpo_ladder"]:
            self.budget()
            try:
                info = be.train_dpo(pairs, ml)
            except be.OOM:
                self.log("DPO_OOM at max_len", ml)
                be.restore(snap)
                attempts.append({"max_len": ml, "ok": False, "err": "OOM"})
                continue
            if not info.get("steps"):
                raise RunError(EXIT_TRAIN, "DPO took no steps")
            attempts.append({"max_len": ml, "ok": True})
            self.stage("dpo", dict(info, attempts=attempts))
            self.stage("sft_dpo", self.evaluate(be, ev, "sft_dpo"))
            return
        self.stage("dpo", {"failed": True, "attempts": attempts, "stage": "sft_only"})
        self.stage("sft_dpo", None)


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--eval", required=True)
    ap.add_argument("--champion-dir", required=True)
    ap.add_argument("--rule-v2", required=True)
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--max-seconds", type=int, default=12600, help="budget guard (about 9.6 units on L4)")
    return ap.parse_args(argv)


def default_backend(cfg, seed, log):
    subprocess.run([sys.executable, "-m", "pip", "-q", "install", "transformers==5.27.1", "peft==0.22.0", "accelerate"], check=True)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from nightly_backend import TorchBackend

    return TorchBackend(cfg, seed, log)


def main(argv=None, backend_factory=default_backend, cfg=None, eval_sha=LOCKED_EVAL_SHA, adapter_sha=CHAMPION_WEIGHTS_SHA):
    """The CLI cannot override the eval or champion sha; only tests pass them in."""
    r = Run(parse_args(argv), backend_factory, dict(CFG, **(cfg or {})), eval_sha, adapter_sha)
    try:
        r.go()
        return 0
    except RunError as e:
        code, msg = e.code, str(e)
    except Exception:
        code, msg = EXIT_TRAIN, traceback.format_exc()[-2000:]
    if code != EXIT_DATA or not os.path.exists(r.rp):
        r.res.update(status="failed", exit_code=code, error=msg)
        r.save()
    r.log("FAILED", code, msg)
    return code


if __name__ == "__main__":
    sys.exit(main())
