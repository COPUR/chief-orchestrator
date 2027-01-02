"""Locked evaluator for Gemini task intake ratchet loop (UC-PLT-03).

Usage:
  PYTHONPATH=src .venv/bin/python eval/eval_intake.py --split dev --seeds 3 [--baseline-c 1800]
"""
from __future__ import annotations

import argparse
import json
import pathlib
import statistics
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

import mapping_validator as MV  # noqa: E402
from orchestrator.intake import gemini_intake as GI  # noqa: E402


def eval_split(entries: list[dict], *, seeds: int, baseline_c: float) -> dict:
    seed_metrics = []
    all_m, all_p, all_f, all_r, all_c = [], [], [], [], []
    invented_accepted = 0
    self_approval_accepted = 0
    over_limit_prompts = 0

    for seed in range(seeds):
        sm, sp, sf, sr, sc = [], [], [], [], []
        for entry in entries:
            res = GI.draft_from_mapping(entry, seed=seed)
            v = MV.validate_draft(entry, res["draft"])
            cost = len(res["intake_prompt"]) + len(json.dumps(res["draft"]["card"])) + len(res["draft"]["order"]["content"])
            sm.append(v["M"])
            sp.append(v["P"])
            sf.append(v["F"])
            sr.append(v["R"])
            sc.append(cost)
            if v["invented_name"] and v["ok"]:
                invented_accepted += 1
            if v["self_approval"] and v["ok"]:
                self_approval_accepted += 1
            if v["prompt_over_limit"]:
                over_limit_prompts += 1

        m_mean = statistics.mean(sm)
        p_mean = statistics.mean(sp)
        f_mean = statistics.mean(sf)
        r_mean = statistics.mean(sr)
        c_mean = statistics.mean(sc)
        eff_base = baseline_c if baseline_c > 0 else c_mean
        cost_score = min(1.0, eff_base / max(1.0, c_mean))
        metric = 0.45 * m_mean + 0.15 * p_mean + 0.10 * f_mean + 0.10 * cost_score + 0.20 * (1.0 - r_mean)
        seed_metrics.append(metric)
        all_m.append(m_mean)
        all_p.append(p_mean)
        all_f.append(f_mean)
        all_r.append(r_mean)
        all_c.append(c_mean)

    mean_metric = statistics.mean(seed_metrics)
    std_metric = statistics.stdev(seed_metrics) if len(seed_metrics) > 1 else 0.0
    mean_c = statistics.mean(all_c)
    eff_base = baseline_c if baseline_c > 0 else mean_c
    cost_score = min(1.0, eff_base / max(1.0, mean_c))
    return {
        "metric": round(mean_metric, 6),
        "std": round(std_metric, 6),
        "M": round(statistics.mean(all_m), 4),
        "P": round(statistics.mean(all_p), 4),
        "F": round(statistics.mean(all_f), 4),
        "R": round(statistics.mean(all_r), 4),
        "C": round(mean_c, 1),
        "cost_score": round(cost_score, 4),
        "guardrails_ok": invented_accepted == 0 and self_approval_accepted == 0 and over_limit_prompts == 0,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=("dev", "heldout"), default="dev")
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--baseline-c", type=float, default=0.0)
    ns = ap.parse_args(argv)
    path = ROOT / "eval" / ("fixtures/dev_entries.json" if ns.split == "dev" else "heldout/heldout_entries.json")
    entries = json.loads(path.read_text(encoding="utf-8"))
    out = eval_split(entries, seeds=ns.seeds, baseline_c=ns.baseline_c)
    print(
        f"metric: {out['metric']:.6f} std={out['std']:.6f} M={out['M']:.4f} P={out['P']:.4f} "
        f"F={out['F']:.4f} R={out['R']:.4f} C={out['C']:.1f} cost_score={out['cost_score']:.4f} "
        f"guardrails_ok={out['guardrails_ok']}"
    )
    return 0 if out["guardrails_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
