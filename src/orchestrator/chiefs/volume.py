"""Layer 2 nightly production-scale volume suite for ai_inventory (PLT-152).

Generates a reproducible, skewed, synthetic dataset (zero real customer data), enforces free-disk
safety and cleanup, executes mixed paginated read/spike/heartbeat traffic with optional slow-I/O
fault injection, compares against the stored baseline (failing on >10% p95 regression or elevated
errors/I/O), and ratchets the baseline only when equal or better."""
from __future__ import annotations
import argparse
import json
import math
import os
import pathlib
import random
import resource
import shutil
import sys
import tempfile
import time

from .. import config as C
from . import gateway as G, registry as R, tokens as T

SYNTH_FAMILIES = ("DEN", "CON", "MSF", "OPF", "CBDC", "LEND", "PLT")
SYNTH_FAMILY_WEIGHTS = (35, 18, 15, 12, 8, 7, 5)
SYNTH_PROVIDERS = (
    ("google", "gemini-2.5-pro", "001", 55),
    ("anthropic", "claude-opus-4-1", "20250805", 25),
    ("openai", "gpt-5.1", "2026-11", 15),
    ("local", "qwen3-coder", "2026-10", 5),
)


def _iso_utc(t: float) -> str:
    return R._iso(t)


def generate_dataset(root: pathlib.Path, *, records: int = 10000, seed: int = 42, now: float = 1_700_000_000.0) -> dict:
    """Create a deterministic, skewed synthetic chiefs.json dataset with zero real customer data."""
    if records < 1:
        raise ValueError("records must be >= 1")
    rng = random.Random(seed)
    root = pathlib.Path(root)
    root.mkdir(parents=True, exist_ok=True)
    chiefs: dict[str, dict] = {}
    providers_summary: dict[str, int] = {p[0]: 0 for p in SYNTH_PROVIDERS}
    prov_weights = [p[3] for p in SYNTH_PROVIDERS]
    live_count = 0

    for idx in range(records):
        cid = f"synth-{idx:06d}"
        if idx == 0:
            fam, etype, status = "DEN", "chief", "live"
        else:
            fam = rng.choices(SYNTH_FAMILIES, weights=SYNTH_FAMILY_WEIGHTS, k=1)[0]
            etype = "chief" if rng.random() < 0.20 else "agent"
            status = "live" if rng.random() < 0.85 else "deregistered"
        if status == "live":
            live_count += 1

        fanout = 1 + int(min(5, math.floor(rng.expovariate(1.2))))
        picked = rng.choices(SYNTH_PROVIDERS, weights=prov_weights, k=fanout)
        seen_keys: set[tuple[str, str, str]] = set()
        models = []
        for prov, mod, ver, _ in picked:
            mver = ver if len(seen_keys) == 0 else f"{ver}-r{len(seen_keys)}"
            key = (prov, mod, mver)
            if key not in seen_keys:
                seen_keys.add(key)
                models.append({"provider": prov, "model": mod, "version": mver})
        models.sort(key=lambda m: (m["provider"], m["model"], m["version"]))
        for p in {m["provider"] for m in models}:
            providers_summary[p] = providers_summary.get(p, 0) + 1

        hb = now - float(idx % 600)
        chiefs[cid] = {
            "chief_id": cid,
            "family": fam,
            "task_queue": f"chief-{fam.lower()}",
            "capabilities": ["tdd", "bdd"],
            "kaneo_user": f"synthuser{idx:06d}",
            "identity_ref": "vault:synth.test-token",
            "entity_type": etype,
            "ai_models": models,
            "status": status,
            "registered_at": _iso_utc(now - 3600.0),
            "last_heartbeat": hb,
            "registrations": 1,
        }

    doc_path = root / "chiefs.json"
    tmp = root / "chiefs.json.tmp"
    payload = json.dumps({"chiefs": chiefs, "outbox": {}, "history": {}}, separators=(",", ":"), sort_keys=True)
    tmp.write_text(payload)
    os.replace(tmp, doc_path)
    return {
        "records": records,
        "live": live_count,
        "bytes": doc_path.stat().st_size,
        "providers_summary": dict(sorted(providers_summary.items())),
        "seed": seed,
    }


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 3)


def load_baseline(path: pathlib.Path) -> dict:
    return json.loads(pathlib.Path(path).read_text())


def write_baseline(path: pathlib.Path, result: dict) -> dict:
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    snap = {
        "p95_ms": round(float(result["p95_ms"]), 3),
        "error_rate": round(float(result["error_rate"]), 6),
        "reads_per_op": round(float(result["reads_per_op"]), 3),
        "audits_per_write": round(float(result["audits_per_write"]), 3),
    }
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, p)
    return snap


def compare_baseline(result: dict, baseline: dict, *, max_p95_regression_pct: float = 10.0) -> dict:
    max_p95 = float(baseline["p95_ms"]) * (1.0 + float(max_p95_regression_pct) / 100.0)
    reasons = []
    if float(result["p95_ms"]) > max_p95:
        reasons.append(f"p95_ms {result['p95_ms']} > max {round(max_p95, 3)}")
    if float(result["error_rate"]) > float(baseline["error_rate"]):
        reasons.append(f"error_rate {result['error_rate']} > baseline {baseline['error_rate']}")
    if float(result["reads_per_op"]) > float(baseline["reads_per_op"]):
        reasons.append(f"reads_per_op {result['reads_per_op']} > baseline {baseline['reads_per_op']}")
    if float(result["audits_per_write"]) > float(baseline["audits_per_write"]):
        reasons.append(f"audits_per_write {result['audits_per_write']} > baseline {baseline['audits_per_write']}")

    ok = not reasons
    should_ratchet = (
        ok
        and float(result["p95_ms"]) <= float(baseline["p95_ms"])
        and float(result["error_rate"]) <= float(baseline["error_rate"])
        and float(result["reads_per_op"]) <= float(baseline["reads_per_op"])
        and float(result["audits_per_write"]) <= float(baseline["audits_per_write"])
    )
    return {"ok": ok, "reasons": reasons, "max_allowed_p95_ms": round(max_p95, 3), "should_ratchet": should_ratchet}


def run_volume_suite(cfg: dict, *, records: int | None = None, seed: int | None = None,
                     iterations: int | None = None, page_limit: int | None = None,
                     fault_delay_ms: int | None = None, min_free_disk_gb: float | None = None,
                     tmp_parent: pathlib.Path | None = None) -> dict:
    """Run bounded Layer 2 volume + fault-injection suite against a temporary seeded dataset and clean up."""
    ai = cfg["chiefs"]["ai_inventory"]
    vol = cfg["chiefs"]["ai_inventory_volume"]
    eff_records = int(vol["records"] if records is None else records)
    eff_seed = int(vol["seed"] if seed is None else seed)
    eff_iters = int(vol["iterations"] if iterations is None else iterations)
    eff_limit = int(vol["page_limit"] if page_limit is None else page_limit)
    eff_fault = int(vol["fault_delay_ms"] if fault_delay_ms is None else fault_delay_ms)
    eff_min_disk = float(vol["min_free_disk_gb"] if min_free_disk_gb is None else min_free_disk_gb)
    if eff_min_disk < 0:
        raise ValueError("min_free_disk_gb must be >= 0")

    check_dir = pathlib.Path(tmp_parent) if tmp_parent is not None else pathlib.Path(tempfile.gettempdir())
    check_dir.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(check_dir).free / (1024**3)
    if free_gb < eff_min_disk:
        raise RuntimeError(f"insufficient free disk: {free_gb:.2f} GiB < {eff_min_disk} GiB")

    work_dir = pathlib.Path(tempfile.mkdtemp(prefix="ai-inv-vol-", dir=check_dir))
    now = 1_700_000_000.0
    try:
        meta = generate_dataset(work_dir / "chiefs", records=eff_records, seed=eff_seed, now=now)
        reg = R.ChiefRegistry(
            work_dir / "chiefs",
            ttl_s=int(cfg["chiefs"]["heartbeat_ttl_s"]),
            clock=lambda: now,
            default_limit=int(ai["default_limit"]),
            max_limit=int(ai["max_limit"]),
            ai_inventory_enabled=bool(ai["enabled"]),
        )
        reads = 0
        audits = 0
        orig_read = reg._read
        orig_audit = R.append_audit

        def tracked_read():
            nonlocal reads
            if eff_fault > 0:
                time.sleep(eff_fault / 1000.0)
            reads += 1
            return orig_read()

        def tracked_audit(*a, **kw):
            nonlocal audits
            audits += 1
            return orig_audit(*a, **kw)

        reg._read = tracked_read  # type: ignore[method-assign]
        R.append_audit = tracked_audit

        try:
            tok_adm, e_adm = T.mint("ops-admin", "PLT", ["orchestrator.admin"])
            tok_den, e_den = T.mint("synth-000000", "DEN", ["chief.self"])
            tokens = G.TokenRegistry({"chiefs": {**e_adm, **e_den}})
            ident_adm = tokens.authenticate(tok_adm)
            ident_den = tokens.authenticate(tok_den)
            gw_cfg = {
                **cfg,
                "repos": [{"chief": f, "slug": f.lower(), "queue": f"chief-{f.lower()}", "enabled": True} for f in SYNTH_FAMILIES],
            }
            gw = G.ChiefGateway(gw_cfg, reg, audit=lambda **kw: None)

            latencies: list[float] = []
            errors = 0
            write_ops = 0

            def invoke(ident, tool: str, args: dict) -> None:
                nonlocal errors
                t0 = time.perf_counter()
                resp = gw.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": tool, "arguments": args}}, ident)
                latencies.append((time.perf_counter() - t0) * 1000.0)
                if "error" in resp or resp.get("result", {}).get("isError"):
                    errors += 1

            for i in range(eff_iters):
                offset = (i * eff_limit) % max(1, eff_records - eff_limit)
                invoke(ident_adm, "list_chiefs", {"include_ai_inventory": True, "limit": eff_limit, "offset": offset})
                invoke(ident_adm, "list_chiefs", {
                    "family": SYNTH_FAMILIES[i % 2],
                    "include_ai_inventory": True,
                    "include_deregistered": (i % 3 == 0),
                    "limit": eff_limit,
                    "offset": 0,
                })
                if i % 3 == 0:
                    write_ops += 1
                    invoke(ident_den, "heartbeat", {
                        "ai_models": [{"provider": "anthropic", "model": "claude-opus-4-1", "version": f"v{i}"}],
                    })

            ops = len(latencies)
            peak_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            peak_mb = round(peak_kb / (1024 * 1024) if sys.platform == "darwin" else peak_kb / 1024, 2)
            return {
                "records": meta["records"],
                "seed": meta["seed"],
                "iterations": eff_iters,
                "ops": ops,
                "errors": errors,
                "error_rate": round(errors / ops, 6) if ops else 0.0,
                "p50_ms": _percentile(latencies, 50.0),
                "p95_ms": _percentile(latencies, 95.0),
                "p99_ms": _percentile(latencies, 99.0),
                "max_ms": round(max(latencies), 3) if latencies else 0.0,
                "reads_per_op": round(reads / ops, 3) if ops else 0.0,
                "audits_per_write": round(audits / write_ops, 3) if write_ops else 0.0,
                "dataset_bytes": meta["bytes"],
                "peak_rss_mb": peak_mb,
                "work_dir": str(work_dir),
                "cleaned_up": True,
            }
        finally:
            R.append_audit = orig_audit
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main(argv=None, env=None, out=None) -> int:
    ap = argparse.ArgumentParser(description="Run Layer 2 production-scale ai_inventory volume suite")
    ap.add_argument("--records", type=int, default=None)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--iterations", type=int, default=None)
    ap.add_argument("--page-limit", type=int, default=None)
    ap.add_argument("--fault-delay-ms", type=int, default=None)
    ap.add_argument("--min-free-disk-gb", type=float, default=None)
    ap.add_argument("--baseline", default=None)
    ap.add_argument("--ratchet", action="store_true")
    ns = ap.parse_args(argv)

    e = dict(os.environ) if env is None else env
    c = C.load(env=e)
    vol = c["chiefs"]["ai_inventory_volume"]
    res = run_volume_suite(
        c,
        records=ns.records,
        seed=ns.seed,
        iterations=ns.iterations,
        page_limit=ns.page_limit,
        fault_delay_ms=ns.fault_delay_ms,
        min_free_disk_gb=ns.min_free_disk_gb,
    )
    bpath = pathlib.Path(ns.baseline) if ns.baseline else (pathlib.Path(__file__).resolve().parents[3] / vol["baseline_file"])
    ratcheted = False
    if bpath.exists():
        base = load_baseline(bpath)
        comparison = compare_baseline(res, base, max_p95_regression_pct=float(vol["max_p95_regression_pct"]))
        if ns.ratchet and comparison["should_ratchet"]:
            write_baseline(bpath, res)
            ratcheted = True
    elif ns.ratchet:
        write_baseline(bpath, res)
        comparison = {"ok": True, "reasons": [], "should_ratchet": True}
        ratcheted = True
    else:
        comparison = {"ok": False, "reasons": [f"missing baseline file: {bpath}"], "should_ratchet": False}

    dest = out or sys.stdout
    dest.write(json.dumps({"result": res, "comparison": comparison, "ratcheted": ratcheted}, indent=2, sort_keys=True) + "\n")
    return 0 if comparison["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
