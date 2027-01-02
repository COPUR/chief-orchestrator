"""Measured success KPIs for this repo's own TDD rules (the owner, 9 Dec 2026): real coverage, no skips/failures, no
inherited test missing, every suite still present, locked acceptance files unmodified. Writes var/kpi.json."""
from __future__ import annotations
import hashlib, json, pathlib, sys
import xml.etree.ElementTree as ET

SUITES = ("unit", "functional", "integration", "acceptance")
COVERAGE_MIN = 85.0


def parse_junit(text: str) -> dict:
    out = {}
    for tc in ET.fromstring(text).iter("testcase"):
        tid = f"{tc.get('classname')}::{tc.get('name')}"
        out[tid] = "failed" if (tc.find("failure") is not None or tc.find("error") is not None) else \
                   "skipped" if tc.find("skipped") is not None else "passed"
    return out


def canon_id(tid: str) -> str:
    """Canonical test id (the owner, 9 Dec 2026 10:50): '/' -> '.' ONLY inside the parametrize brackets '[...]'.
    Older manifest lines were written with '/' replaced by '.' inside the brackets; junit keeps the real '/'."""
    out, depth = [], 0
    for ch in tid:
        if ch == "[":
            depth += 1
        elif ch == "]" and depth:
            depth -= 1
        out.append("." if ch == "/" and depth else ch)
    return "".join(out)


def collisions(ids) -> list:
    """Groups of DISTINCT raw ids that canonicalize to the same id."""
    groups = {}
    for i in ids:
        groups.setdefault(canon_id(i), set()).add(i)
    return [{"canonical": c, "ids": sorted(v)} for c, v in sorted(groups.items()) if len(v) > 1]


def suite_of(tid: str) -> str:
    for s in SUITES:
        if f"tests.{s}." in tid:
            return s
    return "other"


def evaluate(results: dict, manifest: list, coverage: float, shas_ok: bool) -> dict:
    suites = {s: sum(1 for t, o in results.items() if suite_of(t) == s and o == "passed") for s in SUITES}
    canon_results = {}
    for t, o in results.items():
        canon_results.setdefault(canon_id(t), o)
    missing = [t for t in manifest if canon_results.get(canon_id(t)) != "passed"]
    coll = [{**c, "source": "results"} for c in collisions(results)] + [{**c, "source": "manifest"} for c in collisions(manifest)]
    skipped = sum(o == "skipped" for o in results.values())
    failed = sum(o == "failed" for o in results.values())
    bad = []
    if coverage < COVERAGE_MIN:
        bad.append("coverage")
    if missing:
        bad.append("inherited_missing")
    if skipped:
        bad.append("skipped")
    if failed:
        bad.append("failed")
    if coll:
        bad.append("id_collision")
    if not shas_ok:
        bad.append("locked_tests_modified")
    bad += [f"suite_{s}" for s in SUITES if suites[s] == 0]
    return {"status": "unmet" if bad else "met", "failed_kpis": bad, "coverage_lines": coverage, "coverage_min": COVERAGE_MIN,
            "tests_total": len(results), "suites": suites, "skipped": skipped, "failed": failed,
            "inherited_total": len(manifest), "inherited_missing": len(missing), "inherited_missing_ids": missing[:10],
            "id_collisions": coll, "locked_tests_unmodified": shas_ok}


def hashes_ok(sha_file: pathlib.Path, base: pathlib.Path) -> bool:
    sha_file = pathlib.Path(sha_file)
    if not sha_file.exists():
        return False
    for line in sha_file.read_text().splitlines():
        if not line.strip():
            continue
        digest, name = line.split(None, 1)
        f = pathlib.Path(base) / name.strip()
        if not f.exists() or hashlib.sha256(f.read_bytes()).hexdigest() != digest:
            return False
    return True


def main(junit, cov_json, manifest, out, shas_ok) -> dict:
    results = parse_junit(pathlib.Path(junit).read_text())
    cov = json.loads(pathlib.Path(cov_json).read_text())["totals"]["percent_covered"]
    ids = [l.strip() for l in pathlib.Path(manifest).read_text().splitlines() if l.strip() and not l.startswith("#")]
    k = evaluate(results, ids, round(cov, 2), shas_ok)
    pathlib.Path(out).write_text(json.dumps(k, indent=1))
    return k


def paths(root, argv):
    """argv[1] = tag: 'safe' reads var/junit.safe.xml + var/coverage.safe.json and writes var/kpi.safe.json, leaving kpi.json alone."""
    t = f".{argv[1]}" if len(argv) > 1 else ""
    return (root / f"var/junit{t}.xml", root / f"var/coverage{t}.json", root / "regression/chief-orch.manifest", root / f"var/kpi{t}.json")


if __name__ == "__main__":
    root = pathlib.Path(__file__).resolve().parents[2]
    k = main(*paths(root, sys.argv), hashes_ok(root / "acceptance.sha256", root / "tests/acceptance"))
    print(json.dumps(k, indent=1))
    sys.exit(0 if k["status"] == "met" else 1)
