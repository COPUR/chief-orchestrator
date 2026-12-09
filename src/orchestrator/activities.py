"""Activities: all side effects live here. Phase 0 = read-only / dry-run only.

Writes happen only under var/ (orders, specs, decisions, escalations). No merges, no GUI sends,
no Kaneo writes, no network writes. gh is used read-only.
"""
from __future__ import annotations
import json, os, pathlib, shutil, subprocess, tempfile, time, datetime as dt
import yaml
from temporalio import activity
from . import gates, releasegate, zerosec
from .mask import mask

from . import config as _config
_C = _config.cfg()   # the one config loader
ROOT = pathlib.Path(_C["root"])
VAR = pathlib.Path(_C["paths"]["var_dir"])
GUI_LOCK = pathlib.Path(_C["paths"]["gui_lock"])
PQC = pathlib.Path(_C["paths"]["pqc_probe"])
MIRRORS = {r["repo"]: pathlib.Path(r["mirror"]) for r in _C["repos"]}


def now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _run(cmd, env=None, cwd=None, timeout=600):
    r = subprocess.run(cmd, text=True, capture_output=True, env=env, cwd=cwd, timeout=timeout)
    return r.returncode, r.stdout, mask(r.stderr)


def _append(name, rec):
    VAR.mkdir(exist_ok=True)
    with open(VAR / name, "a") as f:
        f.write(mask(json.dumps(rec)) + "\n")


def load_policy(chief):
    return yaml.safe_load(open(ROOT / f"policy/{chief.lower()}.yaml"))


def load_intention(name):
    p = ROOT / f"intentions/{name}.yaml"
    return yaml.safe_load(open(p)) if p.exists() else {}


# Optional host guard script (paths.mac_guard; null in containers). Any executable printing the mac_guard JSON contract.
GUARD = pathlib.Path(_C["paths"]["mac_guard"]) if _C["paths"].get("mac_guard") else None


def _platform():
    """The host adapter (darwin / linux / container) chosen by config; commands go through this module's _run."""
    from . import platforms
    return platforms.current().with_runner(lambda cmd, **k: _run(cmd, **k))


def _gh_env(chief):
    """Prefer the chief's own fine-grained PAT from the platform's secret source (keychain on darwin, /run/secrets in a
    container); fall back to the existing gh login (read-only use)."""
    env = dict(os.environ)
    svc = yaml.safe_load(open(ROOT / "policy/chiefs.yaml"))["chiefs"][chief]["keychain_service"]
    tok = _platform().secret(svc)
    if tok:
        env["GH_TOKEN"] = tok
        return env, f"keychain:{svc}"
    return env, "gh-login(read-only)"


def _gh(chief, args):
    env, ident = _gh_env(chief)
    rc, out, err = _run(["gh", *args], env=env, timeout=120)
    if rc != 0:
        raise RuntimeError(f"gh {args[:3]} failed: {err[-300:]}")
    return out, ident


@activity.defn
def mac_guard() -> dict:
    """Heavy-work guard (the mac_guard JSON contract): the configured guard script when there is one, otherwise the platform
    adapter's own probe (container: cgroup + /proc, linux: /proc, darwin: sysctl). Fails closed."""
    if GUARD is not None and GUARD.exists():
        rc, out, _ = _run([str(GUARD)], timeout=60)
        try:
            return json.loads(out.strip().splitlines()[-1])
        except Exception:
            return {"ok": rc == 0, "reason": "unparsed"}
    return _platform().guard()


@activity.defn
def kaneo_card(card_key: str) -> dict:
    slug, num = card_key.rsplit("-", 1)
    sql = ("select t.id, t.number, t.title, t.status, coalesce(t.description,''), p.slug from task t "
           f"join project p on p.id=t.project_id where p.slug='{slug.replace(chr(39), '')}' and t.number={int(num)}")
    cmd = ["docker", "exec", "-i", "agent-squads-postgres-1", "sh", "-c",
           'PGOPTIONS="-c default_transaction_read_only=on" psql -U "$POSTGRES_USER" -d kaneo -At -F "\x1f" -c "$0"', sql]
    rc, out, err = _run(cmd, timeout=60)
    if rc != 0 or not out.strip():
        raise RuntimeError(f"kaneo read failed: {err[-200:]}")
    tid, number, title, status, desc, pslug = out.rstrip("\n").split("\x1f")[:6]
    return {"id": tid, "key": f"{pslug}-{number}", "title": title, "status": status, "description": desc[:4000]}


@activity.defn
def render_spec(card: dict, intention: str) -> dict:
    """Kiro-style spec: requirements (EARS) / design / tasks, written under var/specs/<card>/."""
    d = VAR / "specs" / card["key"]; d.mkdir(parents=True, exist_ok=True)
    it = load_intention(intention)
    kpis = "\n".join(f"- WHEN the card is done THE SYSTEM SHALL keep {k['name']} {k['op']} {k['target']}" for k in it.get("kpis", []))
    (d / "requirements.md").write_text(f"# {card['key']}: {card['title']}\n\n{card['description']}\n\n## Success KPIs (EARS)\n{kpis}\n")
    (d / "design.md").write_text(f"# Design for {card['key']}\n\nveri yok: the chief fills this in its PR (design.md) before code.\n")
    (d / "tasks.md").write_text("# Tasks (TDD order)\n1. Failing unit + functional + integration tests\n2. Implementation\n3. Regression manifest + coverage evidence\n")
    return {"dir": str(d), "files": ["requirements.md", "design.md", "tasks.md"], "kpis": it.get("kpis", [])}


@activity.defn
def dispatch(chief: str, card: dict, spec: dict, dry_run: bool) -> dict:
    """Write the orders file and take the GUI lock. Phase 0: dry run, never sends a GUI prompt."""
    od = VAR / "orders" / chief; od.mkdir(parents=True, exist_ok=True)
    f = od / f"{card['key']}.md"
    f.write_text(f"# Orders {card['key']}\nSpec: {spec['dir']}\nRules: TDD first, no test deletion, no force-push, no secrets.\n")
    GUI_LOCK.parent.mkdir(parents=True, exist_ok=True)
    got = False
    try:
        os.mkdir(GUI_LOCK); got = True
        activity.heartbeat("gui-lock held")
        action = "would_send" if dry_run else "send_disabled_phase0"
    except FileExistsError:
        action = "gui_busy"
    finally:
        if got:
            os.rmdir(GUI_LOCK)
    return {"orders": str(f), "action": action, "gui_lock": "acquired+released" if got else "busy"}


def _gh_login_json(args) -> str:
    """Read-only call with the Mac's own gh login (used only to read CI checks the chief PAT cannot see)."""
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    rc, out, err = _run(["gh", *args], env=env, timeout=120)
    if rc != 0:
        raise RuntimeError(f"gh login read failed: {err[-200:]}")
    return out


CORE_FIELDS = "number,state,headRefOid,baseRefOid,mergeStateStatus,mergeable,reviews,mergedAt,labels"


@activity.defn
def pr_snapshot(chief: str, repo: str, pr: int) -> dict:
    checks_source = "chief-pat"
    try:
        out, ident = _gh(chief, ["pr", "view", str(pr), "-R", repo, "--json", CORE_FIELDS + ",statusCheckRollup"])
        d = json.loads(out)
    except RuntimeError as e:
        if "not accessible" not in str(e):
            raise
        out, ident = _gh(chief, ["pr", "view", str(pr), "-R", repo, "--json", CORE_FIELDS])
        d = json.loads(out)
        try:
            d["statusCheckRollup"] = json.loads(_gh_login_json(["pr", "view", str(pr), "-R", repo, "--json", "statusCheckRollup"])).get("statusCheckRollup")
            checks_source = "gh-login(read-only fallback)"
        except Exception:
            d["statusCheckRollup"] = []
            checks_source = "unavailable"   # evaluate_ci treats no checks as not green (fail closed)
    tl, _ = _gh(chief, ["api", f"repos/{repo}/issues/{pr}/timeline", "--paginate", "--jq",
                        '.[] | select(.event=="head_ref_force_pushed") | {event, actor: .actor.login}'])
    events = [json.loads(l) for l in tl.splitlines() if l.strip()]
    checks = [{"name": c.get("name") or c.get("context", ""), "workflow": c.get("workflowName", ""),
               "conclusion": (c.get("conclusion") or c.get("state") or "").upper()} for c in d.get("statusCheckRollup") or []]
    reviews = [{"author": (r.get("author") or {}).get("login", ""), "state": r.get("state"),
                "body": (r.get("body") or "")[:600], "commit": (r.get("commit") or {}).get("oid", "")} for r in d.get("reviews") or []]
    return {"pr": pr, "state": d["state"], "head": d["headRefOid"], "base": d["baseRefOid"], "merged_at": d.get("mergedAt"), "checks_source": checks_source,
            "merge_state": d.get("mergeStateStatus"), "labels": [l.get("name", "") for l in d.get("labels") or []], "checks": checks, "reviews": reviews, "events": events, "gh_identity": ident}


@activity.defn
def evaluate_ci(snap: dict, chief: str) -> dict:
    ok = set(load_policy(chief)["ci"]["ok_conclusions"])
    bad = [c for c in snap["checks"] if c["conclusion"] not in ok]
    return {"ok": bool(snap["checks"]) and not bad, "total": len(snap["checks"]), "failing": bad[:10]}


@activity.defn
def evaluate_approvals(snap: dict, chief: str) -> dict:
    """Latest verdict per architect role on the exact head SHA (Lead rule)."""
    from .reviews import verdict
    ap = load_policy(chief)["approvals"]
    latest = {}
    for r in snap["reviews"]:
        if r["commit"] != snap["head"]:
            continue
        role, v = verdict(r["body"])
        if role:
            latest[role] = v
    roles = sorted(k for k, v in latest.items() if v == "APPROVE")
    req_ok = all(x in roles for x in ap["required_roles"])
    bdat = [x for x in ap["bdat_roles"] if x in roles]
    return {"ok": req_ok and len(bdat) >= ap["min_bdat"], "approved_roles": roles, "bdat": bdat,
            "not_approving": sorted(k for k, v in latest.items() if v != "APPROVE")}


def _mirror(repo, snap):
    m = MIRRORS[repo]
    if snap.get("local"):  # local fixture / dry-run replays: no remote fetch
        return str(m), snap["base"]
    rc, _, err = _run(["git", "-C", str(m), "fetch", "-q", "origin", f"+refs/pull/{snap['pr']}/head:refs/pr/{snap['pr']}"], timeout=300)
    if rc != 0:
        raise RuntimeError(f"mirror fetch failed: {err[-200:]}")
    _run(["git", "-C", str(m), "fetch", "-q", "origin"], timeout=300)
    rc, base, _ = _run(["git", "-C", str(m), "merge-base", snap["base"], snap["head"]])
    return str(m), (base.strip() if rc == 0 else snap["base"])


@activity.defn
def tdd_gate(chief: str, repo: str, snap: dict, intention: str) -> dict:
    m, base = _mirror(repo, snap)
    kpis = load_intention(intention).get("kpis", [])
    res = gates.tdd_gate(m, base, snap["head"], load_policy(chief), kpis, ci_checks=snap["checks"])
    res["base"] = base
    return res


@activity.defn
def policy_gate(chief: str, repo: str, snap: dict) -> dict:
    m, base = _mirror(repo, snap)
    pol = load_policy(chief)
    res = gates.policy_check(m, base, snap["head"], pol, snap["events"])
    if snap.get("replay"):
        rel = {"ok": True, "violations": [], "metrics": {"applies": False, "skipped": "replay of a PR that predates the release rules"}}
    else:
        rel = releasegate.check(m, base, snap["head"], pol, snap.get("labels") or [])
    return {**res, "ok": res["ok"] and rel["ok"], "violations": res["violations"] + rel["violations"],
            "metrics": {**res.get("metrics", {}), "release": rel["metrics"]}}


@activity.defn
def security_scan(chief: str, repo: str, snap: dict) -> dict:
    """gitleaks (PR range) + trivy HIGH/CRITICAL new-vs-base + Dependabot (info) + PQC inventory if present."""
    m, base = _mirror(repo, snap)
    out = {"secrets": gates.secret_scan(m, base, snap["head"])}
    sec = load_policy(chief)["security"]
    block = [x.upper() for x in sec["block_severities"]]
    review = [x.upper() for x in sec.get("review_severities", []) if x.upper() not in block]
    sev = ",".join(block + review)

    def trivy(ref):
        wt = tempfile.mkdtemp(prefix="co-wt-")
        try:
            _run(["git", "-C", m, "worktree", "add", "-q", "--detach", wt, ref])
            activity.heartbeat(f"trivy {ref[:8]}")
            rc, o, e = _run(["trivy", "fs", "--quiet", "--skip-db-update", "--scanners", "vuln", "--severity", sev,
                             "--format", "json", wt], timeout=900)
            if rc != 0:
                raise RuntimeError(f"trivy failed: {e[-200:]}")
            ids = set()
            for r in json.loads(o).get("Results") or []:
                for v in r.get("Vulnerabilities") or []:
                    ids.add(f"{v['VulnerabilityID']}|{v['PkgName']}|{v['Severity']}")
            return ids
        finally:
            _run(["git", "-C", m, "worktree", "remove", "--force", wt])
            shutil.rmtree(wt, ignore_errors=True)

    hb, hh = trivy(base), trivy(snap["head"])
    fresh = sorted(hh - hb)
    new = [i for i in fresh if i.rsplit("|", 1)[1] in block]          # only these block (Ali, 9 Dec 2026: critical)
    rec = [i for i in fresh if i.rsplit("|", 1)[1] in review]          # recorded and shown, never blocking
    out["cve"] = {"base": len(hb), "head": len(hh), "new": new[:50], "new_count": len(new),
                  "new_review": rec[:50], "new_review_count": len(rec)}
    try:
        o, _ = _gh(chief, ["api", f"repos/{repo}/dependabot/alerts?state=open&per_page=100", "--jq",
                           '[.[] | select(.security_advisory.severity=="high" or .security_advisory.severity=="critical")] | length'])
        out["dependabot_open_high_critical"] = int(o.strip() or 0)
    except Exception as e:
        out["dependabot_open_high_critical"] = f"veri yok ({str(e)[:80]})"
    inv = pathlib.Path(m) / ".security/crypto-inventory.yaml"
    rc, _, _ = _run(["git", "-C", m, "cat-file", "-e", f"{snap['head']}:.security/crypto-inventory.yaml"])
    out["pqc"] = "no inventory at head (n/a)" if rc != 0 else "inventory present: run in Phase 1"
    V = list(out["secrets"]["violations"])
    if new:
        V.append({"code": "new_cve", "detail": f"{len(new)} new {','.join(block)} findings e.g. {new[:3]}"})
    return {"ok": not V, "violations": V, "metrics": out}


@activity.defn
def zerosec_scan(chief: str, repo: str, snap: dict) -> dict:
    """0security toolset (foxguard diff, sbom check new-vs-base, agent-config new-vs-base) + optional decide-CVE."""
    zs = load_policy(chief)["security"]["zerosec"]
    m, base = _mirror(repo, snap)
    activity.heartbeat("zerosec scan")
    res = zerosec.scan(m, base, snap["head"], zs)
    adv = res.pop("new_advisories", [])
    hc = [a for a in adv if a["severity"] in ("high", "critical") and not a["malicious"]]
    if hc:
        wd = tempfile.mkdtemp(prefix="co-decide-")
        try:
            dec = zerosec.decide_cve(hc, (zs.get("decide_cve") or {}).get("decider"), wd)
            res["metrics"]["decide_cve"] = {"status": dec["status"], "error": dec["error"],
                                            "waivable": [a["id"] for a in zerosec.apply_decisions(hc, dec["verdicts"])["waivable"]]}
        finally:
            shutil.rmtree(wd, ignore_errors=True)
    return res


@activity.defn
def list_open_prs(chief: str, repo: str) -> dict:
    """Open PRs of the chief's repo, read-only, with the chief's own PAT when it is in the keychain."""
    from .sweep import card_key
    out, ident = _gh(chief, ["pr", "list", "-R", repo, "--state", "open", "--limit", "50", "--json",
                             "number,title,body,isDraft,headRefOid,updatedAt"])
    prs = [{"number": p["number"], "title": p["title"], "isDraft": p.get("isDraft", False), "head": p.get("headRefOid"),
            "updated": p.get("updatedAt"), "card": card_key(p.get("title"), p.get("body"))} for p in json.loads(out)]
    return {"prs": prs, "gh_identity": ident,
            "report_only": list((load_policy(chief).get("sweep") or {}).get("report_only_prs", []))}


@activity.defn
def record_sweep(report: dict) -> dict:
    _append("sweep.dryrun.jsonl", report)
    return {"recorded": True}


@activity.defn
def merge_decision(chief: str, repo: str, snap: dict, verdicts: dict, dry_run: bool) -> dict:
    blocking = {k: v for k, v in verdicts.items() if not v}
    rec = {"ts": now(), "chief": chief, "repo": repo, "pr": snap["pr"], "head": snap["head"],
           "action": "would_merge" if not blocking else "blocked", "blocking": sorted(blocking),
           "command": f"gh pr merge {snap['pr']} -R {repo} --squash --match-head-commit {snap['head']}",
           "dry_run": True}
    _append("merge-decisions.dryrun.jsonl", rec)
    return rec


@activity.defn
def kaneo_done(card: dict, dry_run: bool) -> dict:
    rec = {"ts": now(), "card": card["key"], "task_id": card["id"], "from": card["status"], "to": "done",
           "action": "would_move", "dry_run": True}
    _append("kaneo-transitions.dryrun.jsonl", rec)
    return rec


@activity.defn
def nudge(chief: str, card_key: str, n: int) -> dict:
    rec = {"ts": now(), "chief": chief, "card": card_key, "nudge": n, "action": "would_nudge", "dry_run": True}
    _append("nudges.dryrun.jsonl", rec)
    return rec


@activity.defn
def escalate(chief: str, card_key: str, reason: str) -> dict:
    rec = {"ts": now(), "chief": chief, "card": card_key, "reason": reason, "to": "Engineering Lead"}
    _append("escalations.jsonl", rec)
    return rec
