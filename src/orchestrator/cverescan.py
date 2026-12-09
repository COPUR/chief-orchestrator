"""Nightly cve-rescan activities (step 5 of the shift-left CVE plan). Regenerates each repo's SBOM from its default
branch and every running local image's SBOM, rescans them with a fresh trivy DB and finds NEW HIGH/CRITICAL findings
(not seen in the previous run, not listed in the repo's .security/cve-baseline.json). A fix order goes to the owning chief
through the existing dispatch path (activities.dispatch, dry run) plus an escalation record. No external messages."""
from __future__ import annotations
import datetime as dt, json, os, pathlib, re, subprocess
import yaml
from temporalio import activity
from .mask import mask
from . import shiftleft as S

ROOT = pathlib.Path(__file__).resolve().parents[2]
POLICY = ROOT / "policy/cve-rescan.yaml"


def var_dir(v) -> str:
    return v or str(ROOT / "var")


def _run(cmd, cwd=None, timeout=1800):
    r = subprocess.run(cmd, text=True, capture_output=True, cwd=cwd, timeout=timeout)
    return r.returncode, r.stdout, mask(r.stderr)


def slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name.split("/")[-1]).strip("-")


def load_targets(path=POLICY) -> dict:
    t = yaml.safe_load(pathlib.Path(path).read_text()) or {}
    repos = t.get("repos") or []
    if not repos:
        raise ValueError("cve-rescan policy lists no repos")
    for r in repos:
        if not (r.get("repo") and r.get("chief") and r.get("branch")):
            raise ValueError(f"repo entry needs repo, chief and branch: {r}")
    t.setdefault("block", ["CRITICAL", "HIGH"])
    if any(b not in S.VALID_BLOCK for b in t["block"]):
        raise ValueError(f"invalid block severities {t['block']}")
    t.setdefault("images", {"running": False})
    return t


@activity.defn
def rescan_targets() -> dict:
    return load_targets()


def image_owner(image: str, owners: dict, default: str) -> str:
    return next((c for p, c in owners.items() if image.startswith(p)), default)


def _sbom_scan(src_cmd: list, out_dir: pathlib.Path, tag: str) -> tuple:
    """src_cmd = trivy fs|image ... <target>; writes <tag>.cdx.json then rescans that SBOM (fresh DB)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    sb, rep = out_dir / f"{tag}.cdx.json", out_dir / f"{tag}.trivy.json"
    rc, _, err = _run(["trivy", *src_cmd[:1], "--quiet", "--format", "cyclonedx", "--output", str(sb), *src_cmd[1:]])
    if rc != 0:
        raise RuntimeError(mask(f"trivy sbom generation failed rc={rc}: {err[-300:]}"))
    rc, _, err = _run(["trivy", "sbom", "--quiet", "--scanners", "vuln", "--format", "json", "--output", str(rep), str(sb)])
    if rc != 0:
        raise RuntimeError(mask(f"trivy sbom scan failed rc={rc}: {err[-300:]}"))
    return str(sb), S.parse_trivy(rep.read_text())


@activity.defn
def rescan_repo(t: dict, var: str | None = None) -> dict:
    v = pathlib.Path(var_dir(var))
    name = slug(t["repo"])
    mirror = v / "rescan/mirrors" / name
    url = t.get("url") or f"https://github.com/{t['repo']}.git"
    if (mirror / ".git").exists():
        cmds = [["git", "-C", str(mirror), "fetch", "-q", "--depth", "1", "origin", t["branch"]],
                ["git", "-C", str(mirror), "checkout", "-q", "--force", "FETCH_HEAD"]]
    else:
        mirror.parent.mkdir(parents=True, exist_ok=True)
        cmds = [["git", "clone", "-q", "--depth", "1", "--branch", t["branch"], url, str(mirror)]]
    for c in cmds:
        rc, _, err = _run(c, timeout=600)
        if rc != 0:
            raise RuntimeError(mask(f"mirror {t['repo']} failed: {err[-300:]}"))
    day = dt.date.today().strftime("%Y%m%d")
    sb, fs = _sbom_scan(["fs", str(mirror)], v / "sbom" / name, day)
    return {"name": name, "repo": t["repo"], "chief": t["chief"], "sbom": sb, "findings": fs,
            "baseline": sorted(S.load_baseline(mirror / ".security/cve-baseline.json"))}


@activity.defn
def rescan_images(spec: dict, var: str | None = None) -> list:
    imgs = list(spec.get("list") or [])
    if spec.get("running"):
        rc, out, err = _run(["docker", "ps", "--format", "{{.Image}}"], timeout=60)
        if rc != 0:
            raise RuntimeError(mask(f"docker ps failed: {err[-200:]}"))
        imgs += [i for i in out.split() if i]
    seen, res = set(), []
    day = dt.date.today().strftime("%Y%m%d")
    for im in imgs:
        if im in seen:
            continue
        seen.add(im)
        activity.heartbeat(im) if activity.in_activity() else None
        try:
            sb, fs = _sbom_scan(["image", im], pathlib.Path(var_dir(var)) / "sbom/images" / slug(im), day)
            res.append({"image": im, "name": slug(im), "sbom": sb, "findings": fs})
        except RuntimeError as e:
            res.append({"image": im, "name": slug(im), "error": str(e)[:300], "findings": []})
    return res


@activity.defn
def rescan_diff(name: str, findings: list, baseline: list, var: str | None, block: list) -> dict:
    sd = pathlib.Path(var_dir(var)) / "cve-rescan/state"; sd.mkdir(parents=True, exist_ok=True)
    sf = sd / f"{name}.json"
    first = not sf.exists()
    prev = set(json.loads(sf.read_text())["keys"]) if not first else set()
    hc = [f for f in findings if f["severity"] in block]
    known = set(baseline)
    new = [f for f in hc if f["key"] not in prev and f["key"] not in known]
    sf.write_text(json.dumps({"keys": sorted({f["key"] for f in hc}), "updated": dt.datetime.now().astimezone().isoformat()}))
    counts = {s: sum(f["severity"] == s for f in findings) for s in ("CRITICAL", "HIGH")}
    return {"new": new, "first_run": first, "counts": counts, "baselined": sum(f["key"] in known for f in hc)}


@activity.defn
def write_fix_spec(chief: str, name: str, new: list, var: str | None, day: str) -> dict:
    key = f"CVE-{name}-{day}"
    d = pathlib.Path(var_dir(var)) / "specs" / key; d.mkdir(parents=True, exist_ok=True)
    rows = "\n".join(f"- {f['severity']} {f['key']}" for f in new)
    (d / "requirements.md").write_text(
        f"# {key}: new HIGH/CRITICAL findings from the nightly cve-rescan ({chief})\n\n{rows}\n\n"
        "## Orders\n- Test first: add a failing test or check that pins the fixed version, then upgrade.\n"
        "- Check every candidate version with bin/dep-precheck before adding it.\n"
        "- Never delete, skip or weaken a test; the cumulative regression suite must stay green.\n"
        "- If no fix exists yet, list it in .security/cve-baseline.json with a reason, in a reviewed PR.\n"
        "- No force-push, no secrets in git, gitleaks clean before push.\n")
    return {"card": {"key": key, "title": f"Fix {len(new)} new HIGH/CRITICAL in {name}", "id": None, "status": "todo"},
            "spec": {"dir": str(d), "files": ["requirements.md"], "kpis": []}}


@activity.defn
def record_rescan(report: dict, var: str | None = None) -> dict:
    d = pathlib.Path(var_dir(var)) / "cve-rescan"; d.mkdir(parents=True, exist_ok=True)
    with open(d / "runs.jsonl", "a") as f:
        f.write(mask(json.dumps(report, default=str)) + "\n")
    return {"recorded": True}
