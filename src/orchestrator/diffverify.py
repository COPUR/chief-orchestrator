"""Differential verification: run the old and new package version of a feature over a versioned golden dataset,
normalise volatile fields and compare. Identical outputs, or differences only in a feature declared Changed that are
listed in its expected-diff file -> verified; anything else -> rejected with a diff report."""
from __future__ import annotations
import hashlib, json, pathlib, re, shutil, subprocess, tempfile
import yaml

TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})$")
UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class DatasetError(ValueError):
    pass


class ProbeError(RuntimeError):
    pass


def normalize(o, keys):
    if isinstance(o, dict):
        return {k: ("<volatile>" if k in keys else normalize(v, keys)) for k, v in o.items()}
    if isinstance(o, list):
        return [normalize(v, keys) for v in o]
    if isinstance(o, str):
        return "<ts>" if TS.match(o) else "<uuid>" if UUID.match(o) else o
    return o


def compare(old, new, volatile):
    if len(old) != len(new):
        return [{"index": None, "function": "<length>", "old": len(old), "new": len(new)}]
    out = []
    for i, (a, b) in enumerate(zip(old, new)):
        a, b = normalize(a, volatile), normalize(b, volatile)
        for fn in sorted(set(a) | set(b)):
            if a.get(fn) != b.get(fn):
                out.append({"index": i, "function": fn, "old": a.get(fn), "new": b.get(fn)})
    return out


def _key(d):
    return json.dumps({k: d.get(k) for k in ("index", "function", "old", "new")}, sort_keys=True)


def verdict(diffs, changed, expected):
    exp = {_key(d) for d in expected} if changed else set()
    unexpected = [d for d in diffs if _key(d) not in exp]
    return {"verdict": "verified" if not unexpected else "rejected", "unexpected": unexpected,
            "expected_matched": len(diffs) - len(unexpected)}


def dataset(d):
    d = pathlib.Path(d)
    meta = yaml.safe_load((d / "dataset.yaml").read_text())
    raw = (d / "inputs.jsonl").read_bytes()
    if hashlib.sha256(raw).hexdigest() != meta.get("sha256"):
        raise DatasetError(f"golden dataset {d} sha256 mismatch: inputs changed without a new dataset version")
    return {"version": meta["version"], "sha256": meta["sha256"], "volatile": list(meta.get("volatile") or []),
            "inputs": [json.loads(l) for l in raw.decode().splitlines() if l.strip()], "dir": str(d)}


def _sha_lines(lines):
    return hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest()


def record(old_id, new_id, feature, ds, outs_old, outs_new, result, versions):
    return {"old_package": old_id, "new_package": new_id, "feature": feature, "dataset_version": ds["version"],
            "inputs_sha256": ds["sha256"], "outputs_old_sha256": _sha_lines(outs_old), "outputs_new_sha256": _sha_lines(outs_new),
            "byte_equal": outs_old == outs_new, "feature_versions": {"old": versions[0], "new": versions[1]}, "result": result}


def load_expected(p):
    p = pathlib.Path(p)
    return list((yaml.safe_load(p.read_text()) or {}).get("diffs") or []) if p.exists() else []


RUNNER = """import * as m from './mod.ts';
import { readFileSync } from 'node:fs';
const fns = JSON.parse(process.argv[2]);
const lines = readFileSync(0, 'utf8').split('\\n').filter(l => l.length);
for (const l of lines) { const x = JSON.parse(l); const o = {};
  for (const f of fns) { if (typeof m[f] !== 'function') { console.error('missing export ' + f); process.exit(3); } o[f] = m[f](x); }
  console.log(JSON.stringify(o)); }
"""


def run_probe(mirror, commit, probe, inputs, timeout=120):
    """Materialise the probe module at <commit> (git show, no checkout) and run its pure functions under node."""
    g = subprocess.run(["git", "-C", str(mirror), "show", f"{commit}:{probe['module']}"], capture_output=True, text=True, timeout=60)
    if g.returncode != 0:
        raise ProbeError(f"git show {commit[:12]}:{probe['module']} failed: {g.stderr.strip()[-200:]}")
    d = pathlib.Path(tempfile.mkdtemp(prefix="probe-"))
    try:
        (d / "mod.ts").write_text(g.stdout); (d / "run.mjs").write_text(RUNNER)
        (d / "package.json").write_text('{"type":"module"}')
        p = subprocess.run(["node", "--no-warnings", "run.mjs", json.dumps(probe["functions"])], cwd=d, timeout=timeout,
                           input="".join(json.dumps(i) + "\n" for i in inputs), capture_output=True, text=True)
        if p.returncode != 0:
            raise ProbeError(f"node probe failed ({p.returncode}): {p.stderr.strip()[-200:]}")
        return p.stdout.splitlines()
    finally:
        shutil.rmtree(d, ignore_errors=True)
