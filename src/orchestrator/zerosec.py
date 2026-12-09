"""0security toolset + decide-CVE adapter for the chief security gate (all local, no model, free).

Tools (no model call, no cost):
  foxguard   `foxguard diff <base> .`             SAST leads on what the branch ADDED
  0security  `sbom generate` + `sbom check`       OSV advisories per lockfile component (new vs base)
  0security  `sbom agent-config`                  AI-tool rule / MCP / settings file risks
Optional decider (Xpsd-compatible, LLM-backed, OFF by default): decides whether a new advisory is reachable.
A decider verdict can only mark an advisory 'waivable' (reachable=no, confidence=high); it never unblocks the gate.
"""
from __future__ import annotations
import json, os, pathlib, shutil, subprocess, tempfile

from .mask import mask

ROOT = pathlib.Path(__file__).resolve().parents[2]
BIN_DIRS = [pathlib.Path.home() / "grok-handover/var/ext/bin", pathlib.Path.home() / ".0/bin"]
_NAMES = {"foxguard": ["foxguard", "foxguard-darwin-arm64"], "0security": ["0security", "0security-darwin-arm64"]}
NO_LOCKFILE = "No supported lockfile with packages"
STAGES = {
    "pre_merge": ["gitleaks", "trivy_new", "foxguard_diff", "sbom_check_new", "agent_config_new", "dependabot", "pqc"],
    "red_team": ["foxguard_full", "sbom_check_new", "agent_config_full", "planted_cve", "planted_secret", "hooks_deny_suite"],
    "canary": ["sbom_check_vs_stable", "agent_config_new"],
}


def stage_plan(stage: str) -> list:
    return list(STAGES[stage])


def tool_path(name: str):
    for d in BIN_DIRS:
        for n in _NAMES[name]:
            p = pathlib.Path(d) / n
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
    for n in _NAMES[name][:1]:
        w = shutil.which(n)
        if w:
            return w
    return None


# ------------------------------------------------------------------ parsers
def parse_foxguard(text: str) -> list:
    d = json.loads(text)
    out = []
    for f in d["findings"]:
        out.append({"rule": f["rule_id"], "severity": f["severity"].lower(), "file": f["file"].removeprefix("./"),
                    "line": f.get("line"), "cwe": f.get("cwe")})
    return out


def parse_sbom_check(text: str) -> list:
    d = json.loads(text)
    if "advisories" not in d:
        raise ValueError("not an `0security sbom check --format json` document")
    return [{"purl": a["purl"], "id": a["id"], "aliases": a.get("aliases", []), "summary": a.get("summary", ""),
             "severity": (a.get("severity") or "unknown").lower(), "malicious": bool(a.get("malicious")),
             "fixed": a.get("fixed", [])} for a in d["advisories"]]


def parse_agent_config(text: str) -> list:
    d = json.loads(text)
    return [{"rule": f["ruleId"], "severity": f["severity"].lower(), "file": f["file"], "line": f.get("line")}
            for f in d["findings"]]


def advisory_key(a) -> str:
    return f"{a['purl']}|{a['id']}"


def _ac_key(f) -> str:
    return f"{f['rule']}|{f['file']}"


def new_only(base: list, head: list, key) -> list:
    seen = {key(x) for x in base}
    return [x for x in head if key(x) not in seen]


# ------------------------------------------------------------------ policy
def evaluate(zs: dict, fox_new: list, adv_new: list, ac_new: list) -> dict:
    if not zs.get("enabled", False):
        return {"ok": False, "violations": [{"code": "zerosec_disabled", "detail": "zerosec gate is disabled in policy"}], "review": []}
    V = []
    fb = {s.lower() for s in zs["foxguard"]["block_severities"]}
    fr = {s.lower() for s in zs["foxguard"].get("review_severities", [])}
    crit = [f for f in fox_new if f["severity"] in fb]
    if crit:
        V.append({"code": "foxguard_critical", "detail": f"{len(crit)} new {sorted(fb)} SAST finding(s), e.g. {crit[0]['rule']} {crit[0]['file']}:{crit[0]['line']}"})
    sb = {s.lower() for s in zs["sbom"]["block_severities"]}
    bad = [a for a in adv_new if a["severity"] in sb and not a["malicious"]]
    if bad:
        V.append({"code": "new_advisory", "detail": f"{len(bad)} new {sorted(sb)} advisory(ies), e.g. {bad[0]['id']} on {bad[0]['purl']}"})
    mal = [a for a in adv_new if a["malicious"]]
    if mal and zs["sbom"].get("block_malicious", True):
        V.append({"code": "malicious_package", "detail": f"{len(mal)} malicious package(s), e.g. {mal[0]['purl']}"})
    ab = {s.lower() for s in zs["agent_config"]["block_severities"]}
    acb = [f for f in ac_new if f["severity"] in ab]
    if acb:
        V.append({"code": "agent_config", "detail": f"{len(acb)} new agent-config finding(s), e.g. {acb[0]['rule']} in {acb[0]['file']}"})
    review = [{**f, "kind": "foxguard"} for f in fox_new if f["severity"] in fr]
    sr = {s.lower() for s in zs["sbom"].get("review_severities", [])}
    review += [{"kind": "advisory", "id": a["id"], "purl": a["purl"], "severity": a["severity"]}
               for a in adv_new if a["severity"] in sr and not a["malicious"]]
    ar = {s.lower() for s in zs["agent_config"].get("review_severities", [])}
    review += [{**f, "kind": "agent_config"} for f in ac_new if f["severity"] in ar]
    return {"ok": not V, "violations": V, "review": review}


# ------------------------------------------------------------------ decide-CVE (Xpsd-compatible adapter)
def parse_xpsd_verdicts(text: str) -> dict:
    d = json.loads(text)
    items = d.get("verdicts", []) if isinstance(d, dict) else d
    out = {}
    for it in items:
        fid = (it.get("finding") or {}).get("id")
        if not fid:
            continue
        v = it.get("verdict") or {}
        out[fid] = {"reachable": (v.get("reachable") or "uncertain").lower(), "confidence": (v.get("confidence") or "low").lower()}
    return out


def apply_decisions(advisories: list, verdicts: dict) -> dict:
    waivable, blocking = [], []
    for a in advisories:
        v = next((verdicts[i] for i in [a["id"], *a.get("aliases", [])] if i in verdicts), None)
        (waivable if v and v["reachable"] == "no" and v["confidence"] == "high" else blocking).append(a)
    return {"waivable": waivable, "still_blocking": blocking}


def decide_cve(advisories: list, decider, workdir: str, source: str | None = None, timeout: int = 1800) -> dict:
    if not decider:
        return {"status": "undecided", "verdicts": {}, "error": "no decider configured"}
    wd = pathlib.Path(workdir)
    scan = {"Results": [{"Target": "chief-orchestrator", "Vulnerabilities": [
        {"VulnerabilityID": (next((i for i in [a["id"], *a.get("aliases", [])] if i.startswith("CVE-")), a["id"])),
         "PkgName": a["purl"].split("/")[-1].split("@")[0], "InstalledVersion": a["purl"].rsplit("@", 1)[-1],
         "Severity": a["severity"].upper()} for a in advisories]}]}
    (wd / "scan.json").write_text(json.dumps(scan))
    r = subprocess.run([decider, "-source", source or str(wd), "-scan", str(wd / "scan.json")], cwd=wd,
                       text=True, capture_output=True, timeout=timeout)
    if r.returncode != 0:
        return {"status": "undecided", "verdicts": {}, "error": mask(f"exit {r.returncode}: {r.stderr[-200:]}")}
    vf = wd / "out/xpsd/verdicts.json"
    if not vf.exists():
        return {"status": "undecided", "verdicts": {}, "error": "no verdicts.json produced"}
    return {"status": "decided", "verdicts": parse_xpsd_verdicts(vf.read_text()), "error": None}


# ------------------------------------------------------------------ real scan
def _run(cmd, cwd=None, timeout=900):
    r = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, timeout=timeout)
    return r.returncode, r.stdout, mask(r.stderr)


def _worktree(repo, ref):
    wt = tempfile.mkdtemp(prefix="co-zs-")
    rc, _, err = _run(["git", "-C", repo, "worktree", "add", "-q", "--detach", wt, ref])
    if rc != 0:
        shutil.rmtree(wt, ignore_errors=True)
        raise RuntimeError(f"worktree {ref[:8]}: {err[-200:]}")
    return wt


def _drop(repo, wt):
    _run(["git", "-C", repo, "worktree", "remove", "--force", wt])
    shutil.rmtree(wt, ignore_errors=True)


def _sbom(zbin, wt, out_dir, tag):
    sb, ck = os.path.join(out_dir, f"{tag}.cdx.json"), os.path.join(out_dir, f"{tag}.check.json")
    rc, so, err = _run([zbin, "sbom", "generate", wt, "-o", sb])
    if rc == 2 and NO_LOCKFILE in (so + err):
        return []  # nothing to audit at this ref (documented 0security message), not an error
    if rc != 0:
        raise RuntimeError(f"sbom generate failed: {err[-200:]}")
    rc, _, err = _run([zbin, "sbom", "check", sb, "--format", "json", "-o", ck])
    if rc not in (0, 1) or not os.path.exists(ck):  # rc 1 = advisories found (a result, not a failure)
        raise RuntimeError(f"sbom check failed: {err[-200:]}")
    return parse_sbom_check(open(ck).read())


def _agent_config(zbin, wt, out_dir, tag):
    ck = os.path.join(out_dir, f"{tag}.ac.json")
    rc, _, err = _run([zbin, "sbom", "agent-config", wt, "--format", "json", "-o", ck])
    if rc not in (0, 1):
        raise RuntimeError(f"agent-config failed: {err[-200:]}")
    return parse_agent_config(open(ck).read())


def scan(repo: str, base: str, head: str, zs: dict) -> dict:
    fox, zbin = tool_path("foxguard"), tool_path("0security")
    missing = [n for n, p in (("foxguard", fox), ("0security", zbin)) if not p]
    if missing:
        return {"ok": False, "violations": [{"code": "tool_missing", "detail": f"not installed: {missing}"}], "metrics": {}}
    out_dir = tempfile.mkdtemp(prefix="co-zsout-")
    hwt = bwt = None
    try:
        hwt, bwt = _worktree(repo, head), _worktree(repo, base)
        rc, out, err = _run([fox, "diff", base, ".", "--format", "json"], cwd=hwt)
        if rc not in (0, 1):
            raise RuntimeError(f"foxguard failed rc={rc}: {err[-200:]}")
        fox_new = parse_foxguard(out)
        adv_h, adv_b = _sbom(zbin, hwt, out_dir, "head"), _sbom(zbin, bwt, out_dir, "base")
        adv_new = new_only(adv_b, adv_h, advisory_key)
        ac_h, ac_b = _agent_config(zbin, hwt, out_dir, "head"), _agent_config(zbin, bwt, out_dir, "base")
        ac_new = new_only(ac_b, ac_h, _ac_key)
    except Exception as e:
        return {"ok": False, "violations": [{"code": "scanner_error", "detail": mask(str(e))[:300]}], "metrics": {}}
    finally:
        for wt in (hwt, bwt):
            if wt:
                _drop(repo, wt)
        shutil.rmtree(out_dir, ignore_errors=True)
    ev = evaluate(zs, fox_new, adv_new, ac_new)
    hc = {"high", "critical"}
    metrics = {"foxguard": {"new_total": len(fox_new), "new_critical": sum(f["severity"] == "critical" for f in fox_new),
                            "new_high": sum(f["severity"] == "high" for f in fox_new), "review": ev["review"][:20]},
               "sbom": {"base_total": len(adv_b), "head_total": len(adv_h), "new_total": len(adv_new),
                        "new_high_critical": sum(a["severity"] in hc for a in adv_new),
                        "new_high": sum(a["severity"] == "high" for a in adv_new),
                        "new_critical": sum(a["severity"] == "critical" for a in adv_new),
                        "new": [advisory_key(a) for a in adv_new][:30]},
               "agent_config": {"new_total": len(ac_new), "new_high": sum(f["severity"] == "high" for f in ac_new)}}
    return {"ok": ev["ok"], "violations": ev["violations"], "metrics": metrics, "new_advisories": adv_new}
