"""Static, read-only gates over a git repo: TDD gate, policy check, secret scan.

All functions are pure w.r.t. the repo (read-only git plumbing) and return
{"ok": bool, "violations": [{"code", "detail"}], "metrics": {...}}.
"""
from __future__ import annotations
import fnmatch, json, re, subprocess, tempfile, os
from .mask import mask

SKIP_TAGS = re.compile(r"@(skip|wip|ignore|pending|todo)\b", re.I)
VITEST_TEST = re.compile(r"\b(?:it|test)(?:\.(?:only|concurrent|each\([^)]*\)|each`[^`]*`))?\s*\(\s*(['\"`])(.+?)\1")
VITEST_SKIP = re.compile(r"\b(?:it|test|describe)\.(?:skip|todo|skipIf\([^)]*\))\b|\bx(?:it|test|describe)\s*\(")
GHERKIN_SC = re.compile(r"^\s*Scenario(?: Outline| Template)?:\s*(.+?)\s*$", re.M)
PRAGMA = re.compile(r"(v8 ignore|istanbul ignore|c8 ignore|pragma:\s*no cover|coverage:\s*ignore|@vitest-coverage-ignore)", re.I)
COV_KEYS = re.compile(r"\b(exclude|include|all|thresholds?|lines|statements|branches|functions|perFile|autoUpdate|skipFull|ignoreClassMethods)\b")
COV_RE = re.compile(r"Coverage:\s*([0-9.]+)%\s*Lines", re.I)


def git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", repo, *args], text=True, capture_output=True)
    if check and r.returncode != 0:
        raise RuntimeError(mask(f"git {' '.join(args)}: {r.stderr.strip()}"))
    return r.stdout


def glob_match(path: str, pattern: str) -> bool:
    rx, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            rx += r"(?:.*/)?"; i += 3
        elif pattern.startswith("**", i):
            rx += r".*"; i += 2
        elif pattern[i] == "*":
            rx += r"[^/]*"; i += 1
        elif pattern[i] == "?":
            rx += r"[^/]"; i += 1
        else:
            rx += re.escape(pattern[i]); i += 1
    return re.fullmatch(rx, path) is not None


def any_match(path, globs):
    return any(glob_match(path, g) for g in globs or [])


def parse_tests(src: str, kind: str):
    if kind == "gherkin":
        names = GHERKIN_SC.findall(src)
        skips = len(SKIP_TAGS.findall(src))
        return names, skips
    names = [m.group(2) for m in VITEST_TEST.finditer(src)]
    skips = len(VITEST_SKIP.findall(src))
    return names, skips


def parse_manifest(txt: str) -> dict:
    cov = COV_RE.search(txt)
    rows = []
    for line in txt.splitlines():
        if line.startswith("#") or line.count("|") < 4:
            continue
        parts = [p.strip() for p in line.split("|")]
        rows.append({"id": parts[0], "loc": parts[1], "tags": parts[2], "name": parts[3], "status": parts[-1]})
    active = [r for r in rows if not r["status"].upper().startswith("FROZEN")]
    passed = sum(1 for r in active if r["status"].upper() == "PASS")
    return {"coverage_lines": float(cov.group(1)) if cov else None, "rows": rows,
            "frozen": len(rows) - len(active), "pass_ratio": (passed / len(active)) if active else None}


SECRET_FILE = re.compile(r"(^|/)(\.env(\.[^/]*)?|tokens\.env|[^/]*\.pem|[^/]*\.key|[^/]*\.p12|[^/]*\.pfx|id_(rsa|ed25519|ecdsa)[^/]*)$")
TEMPLATE = re.compile(r"\.(example|sample|template|dist)$")


def is_secret_file(p: str) -> bool:
    return bool(SECRET_FILE.search(p)) and not TEMPLATE.search(p) and not p.endswith(".pub")


def added_ignore_pragmas(diff: str) -> int:
    return sum(1 for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++") and PRAGMA.search(l))


def eval_kpis(kpis, measured):
    if not kpis:
        return "undefined", []
    rows, status = [], "met"
    ops = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, "==": lambda a, b: a == b, ">": lambda a, b: a > b}
    for k in kpis:
        v = measured.get(k["measure"])
        if v is None:
            rows.append({**k, "value": None, "met": False}); status = "unmeasured" if status == "met" else status
            continue
        ok = ops[k["op"]](v, k["target"])
        rows.append({**k, "value": v, "met": ok})
        if not ok:
            status = "unmet"
    return status, rows


def _files(repo, ref):
    return git(repo, "ls-tree", "-r", "--name-only", ref).splitlines()


def _show(repo, ref, path):
    return git(repo, "show", f"{ref}:{path}", check=False)


def inventory(repo, ref, policy):
    files = _files(repo, ref)
    inv = {}
    for suite, cfg in (policy.get("suites") or {}).items():
        ex = re.compile(cfg["exclude_regex"]) if cfg.get("exclude_regex") else None
        tests, skips, nfiles = {}, 0, 0
        for f in files:
            if any_match(f, cfg["globs"]) and not (ex and ex.search(f)):
                names, s = parse_tests(_show(repo, ref, f), cfg["kind"])
                nfiles += 1; skips += s
                for n in names:
                    tests[f"{f}::{n}"] = 1
        extra = [f for f in files if any_match(f, cfg.get("also_files"))]
        inv[suite] = {"tests": sorted(tests), "count": len(tests) + len(extra), "files": nfiles + len(extra), "skips": skips}
    manifests = sorted(f for f in files if glob_match(f, policy.get("manifest_glob", "regression/*.manifest")))
    man = {f: parse_manifest(_show(repo, ref, f)) for f in manifests}
    return inv, man, set(files)


def _latest_cov(man):
    vals = [m["coverage_lines"] for _, m in sorted(man.items()) if m["coverage_lines"] is not None]
    return vals[-1] if vals else None


def _test_names_in(repo, ref, path, kind_guess):
    src = _show(repo, ref, path)
    kind = "gherkin" if path.endswith(".feature") else "vitest"
    return parse_tests(src, kind)[0], src


def tdd_gate(repo, base, head, policy, kpis, ci_checks=None, coverage_summary=None,
             trusted_exceptions=None, trusted_exceptions_file=None):
    from . import test_integrity as _ti
    V = []
    b_inv, b_man, _ = inventory(repo, base, policy)
    h_inv, h_man, h_files = inventory(repo, head, policy)
    metrics = {"suites": {s: {"base": b_inv[s]["count"], "head": h_inv[s]["count"],
                              "skips_base": b_inv[s]["skips"], "skips_head": h_inv[s]["skips"]} for s in h_inv}}
    tb = sum(v["count"] for v in b_inv.values()); th = sum(v["count"] for v in h_inv.values())
    metrics.update(tests_base=tb, tests_head=th)
    if th < tb:
        V.append({"code": "count_drop", "detail": f"tests {tb} -> {th}"})
    for s, h in h_inv.items():
        b = b_inv[s]
        if h["count"] == 0:
            V.append({"code": "suite_missing", "detail": f"{s} suite has no tests at head"})
        if h["count"] < b["count"]:
            V.append({"code": "suite_shrink", "detail": f"{s} {b['count']} -> {h['count']}"})
        if h["skips"] > b["skips"]:
            V.append({"code": "new_skip", "detail": f"{s} skips {b['skips']} -> {h['skips']}"})
        gone = sorted(set(b["tests"]) - set(h["tests"]))
        per_file = lambda tests, f: sum(1 for t in tests if t.split("::")[0] == f)
        hard = [t for t in gone if per_file(h["tests"], t.split("::")[0]) < per_file(b["tests"], t.split("::")[0])]
        soft = [t for t in gone if t not in hard]
        if hard or (soft and policy.get("renamed_tests_block", False)):
            V.append({"code": "test_removed", "detail": f"{s}: {len(hard) + len(soft)} removed e.g. {(hard + soft)[:3]}"})
        if soft:
            metrics.setdefault("rewritten_tests", []).extend(soft[:20])
    # inherited manifest rows (cumulative regression)
    missing = []
    cache = {}
    for mf, m in b_man.items():
        for r in m["rows"]:
            path = r["loc"].split(":")[0]
            if path not in h_files:
                missing.append(r["id"]); continue
            if path not in cache:
                cache[path] = _test_names_in(repo, head, path, None)
            names, src = cache[path]
            nm = r["name"]
            if not (nm in names or any(nm in n or n in nm for n in names) or nm in src):
                missing.append(r["id"])
        if mf not in h_man:
            V.append({"code": "manifest_removed", "detail": mf})
    h_status = {r["id"]: r["status"].upper() for m in h_man.values() for r in m["rows"]}
    weakened = [r["id"] for m in b_man.values() for r in m["rows"]
                if r["status"].upper() == "PASS" and h_status.get(r["id"], "PASS") != "PASS"]
    if weakened:
        V.append({"code": "inherited_weakened", "detail": f"PASS -> not PASS: {weakened[:5]}"})
    metrics["frozen_rows_head"] = sum(m["frozen"] for m in h_man.values())
    metrics["inherited_total"] = sum(len(m["rows"]) for m in b_man.values())
    metrics["inherited_missing"] = len(missing)
    if missing:
        V.append({"code": "inherited_missing", "detail": f"{len(missing)} inherited tests missing: {missing[:5]}"})
    # coverage gaming
    cfg_globs = policy.get("coverage", {}).get("config_files", [])
    changed = git(repo, "diff", "--name-only", f"{base}...{head}").splitlines()
    gaming = []
    for f in changed:
        if any_match(f, cfg_globs):
            d = git(repo, "diff", f"{base}...{head}", "--", f)
            hits = [l for l in d.splitlines() if l[:1] in "+-" and l[:3] not in ("+++", "---") and COV_KEYS.search(l)]
            if hits:
                gaming.append(f"{f}: coverage config changed ({len(hits)} lines)")
    full = git(repo, "diff", f"{base}...{head}")
    pr = added_ignore_pragmas(full)
    if pr:
        gaming.append(f"{pr} coverage-ignore pragma(s) added")
    metrics["ignore_pragmas_added"] = pr
    if gaming:
        V.append({"code": "coverage_gaming", "detail": "; ".join(gaming)})
    # real coverage vs baseline and threshold
    cov_h = (coverage_summary or {}).get("lines") or _latest_cov(h_man)
    cov_b = _latest_cov(b_man)
    thr = policy.get("coverage", {}).get("threshold_lines", 85.0)
    metrics.update(coverage_lines=cov_h, coverage_baseline=cov_b, coverage_threshold=thr)
    if cov_h is None:
        V.append({"code": "coverage_unmeasured", "detail": "no coverage summary or manifest coverage at head"})
    else:
        if cov_h < thr:
            V.append({"code": "coverage_below", "detail": f"{cov_h} < threshold {thr}"})
        if cov_b is not None and cov_h < cov_b:
            V.append({"code": "coverage_below", "detail": f"{cov_h} < baseline {cov_b}"})
    # test-first evidence
    tf_check = (policy.get("ci") or {}).get("test_first_check")
    tf_ci = any(tf_check and tf_check.lower() in (c.get("name", "") + " " + c.get("workflow", "")).lower()
                and c.get("conclusion", "").upper() == "SUCCESS" for c in (ci_checks or []))
    order_ok, seen_test = True, False
    all_test_globs = [g for s in policy.get("suites", {}).values() for g in s["globs"] + s.get("also_files", [])]
    for sha in git(repo, "rev-list", "--reverse", f"{base}..{head}").split():
        fs = git(repo, "show", "--name-only", "--format=", sha).split()
        has_t = any(any_match(f, all_test_globs) for f in fs)
        has_i = any(any_match(f, policy.get("impl_globs", [])) for f in fs)
        seen_test = seen_test or has_t
        if has_i and not seen_test:
            order_ok = False
    metrics["test_first"] = {"commit_order": order_ok, "ci_check": tf_ci}
    if not (order_ok or tf_ci):
        V.append({"code": "test_first", "detail": "implementation landed before tests and no Test-First Evidence check"})
    ti_res = _ti.scan_git_diff(
        repo,
        base,
        head,
        trusted_exceptions=trusted_exceptions,
        trusted_exceptions_file=trusted_exceptions_file,
    )
    metrics["test_integrity"] = ti_res
    if not ti_res["ok"]:
        for h in ti_res.get("unwaived_hits") or []:
            V.append({"code": h["category"], "detail": f"{h['file']}:{h['line']} {h['detail']}"})
        for reason in ti_res.get("reasons") or []:
            if reason not in {v["code"] for v in V}:
                V.append({"code": reason, "detail": reason})
    # KPIs
    pr_ratio = [m["pass_ratio"] for _, m in sorted(h_man.items()) if m["pass_ratio"] is not None]
    measured = {"coverage_lines": cov_h, "inherited_missing": len(missing),
                "cumulative_pass_ratio": pr_ratio[-1] if pr_ratio else None, "tests_head": th}
    kstat, krows = eval_kpis(kpis, measured)
    metrics.update(kpi_status=kstat, kpis=krows)
    if kstat == "undefined":
        V.append({"code": "kpi_undefined", "detail": "card/MVP has no success KPIs"})
    elif kstat != "met":
        V.append({"code": f"kpi_{kstat}", "detail": json.dumps([r for r in krows if not r["met"]])[:400]})
    return {"ok": not V, "violations": V, "metrics": metrics}


def policy_check(repo, base, head, policy, events):
    V = []
    for e in events or []:
        if e.get("event") == "head_ref_force_pushed":
            V.append({"code": "force_push", "detail": f"force-push by {e.get('actor', '?')}"})
    changed = git(repo, "diff", "--name-status", f"{base}...{head}").splitlines() if base != head else []
    tg = [g for s in policy.get("suites", {}).values() for g in s["globs"]]
    for line in changed:
        st, *paths = line.split("\t")
        p = paths[-1] if paths else ""
        if any_match(p, policy.get("paths_deny")):
            V.append({"code": "path_denied", "detail": p})
        if st.startswith("D") and any_match(paths[0], tg):
            V.append({"code": "test_deleted", "detail": paths[0]})
        if is_secret_file(p) and not st.startswith("D"):
            V.append({"code": "secret_file", "detail": p})
    return {"ok": not V, "violations": V, "metrics": {"changed": len(changed)}}


def secret_scan(repo, base, head):
    with tempfile.TemporaryDirectory() as td:
        rp = os.path.join(td, "gl.json")
        r = subprocess.run(["gitleaks", "git", repo, "--log-opts", f"{base}..{head}", "--redact",
                            "--no-banner", "--report-format", "json", "--report-path", rp, "--exit-code", "1"],
                           text=True, capture_output=True)
        if r.returncode not in (0, 1):
            return {"ok": False, "violations": [{"code": "scanner_error", "detail": mask(r.stderr[-300:])}], "metrics": {}}
        findings = json.load(open(rp)) if os.path.exists(rp) and os.path.getsize(rp) else []
    V = [{"code": "secret", "detail": f"{f.get('RuleID')} in {f.get('File')}@{f.get('Commit', '')[:8]}"} for f in findings]
    return {"ok": not V, "violations": V, "metrics": {"gitleaks_findings": len(findings)}}
