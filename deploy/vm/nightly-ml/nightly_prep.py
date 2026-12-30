#!/usr/bin/env python3
"""nightly_prep.py - build one night's training set (generalised run4_prep.py). Stdlib only, runs on the VM.

Corpus = frozen base (re-masked run4 set) replay + new episodes from
  (a) chief work-dir git history and (b) Antigravity transcripts.
merge-decisions.jsonl is only used to label/annotate outcomes; its rows are never training examples.
Raw text stays in memory; only masked, gated files are written.
Exit codes: 0 built, 2 bad input, 3 locked-eval sha mismatch, 4 leak gate failed, 5 data sha/overlap, 10 skip night.
"""

import argparse
import collections
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

EXIT_INPUT, EXIT_EVAL, EXIT_GATE, EXIT_DATA, EXIT_SKIP = 2, 3, 4, 5, 10
SYS = (
    "You are an SDLC decision assistant for a seven-chief agent delivery pipeline. Answer with the decision or review verdict, "
    "the evidence, and the next step. You only advise; gates and the owner decide."
)
INSTR = (
    "\n\n[Decision format] Start your answer with exactly one line: 'VERDICT: APPROVE' (ready to approve/merge/proceed) "
    "or 'VERDICT: REQUEST_CHANGES' (changes needed, CI red, or reject). Then give the evidence and the next step."
)
AREA = {
    "cicd-devsecops-agent": "implementation",
    "quality-engineer": "implementation",
    "technology-architect": "technology",
    "application-architect": "technology",
    "data-architect": "data",
    "business-architect": "business",
    "": "management",
    "self": "management",
}
RED_CI = re.compile(
    r"(?i)\b(ci|checks?|build|pipeline|tests?|gates?|workflow|job)s?\b[^\n.]{0,40}?\b(red|fail(?:ed|ing|s|ure)?)\b|\b(red|failing|failed)\s+(ci|checks?|build|pipeline|tests?|gates?)\b"
)
GREEN_CI = re.compile(
    r"(?i)\b(ci|checks?|build|pipeline|tests?|gates?)\b[^\n.]{0,40}?\b(green|pass(?:ed|ing|es)?|success(?:ful)?)\b|\ball (?:checks|gates) (?:green|pass)"
)
RED_ANY = re.compile(r"(?i)\b(red|fail(?:ed|ing|s|ure)?|blocked|request_changes)\b")
SKIP_FILE = re.compile(
    r"(^|/)(node_modules|build|dist|out|target|coverage|\.gradle|vendor|\.next)/|(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|uv\.lock|poetry\.lock|gradle\.lockfile|Cargo\.lock|go\.sum)$|(^|/)(\.env(\..*)?|.*(token|secret|credential|keychain|password).*|.*\.(pem|key|p12|pfx|keystore|jks))$|\.(png|jpg|jpeg|gif|pdf|zip|gz|tgz|jar|class|woff2?|ttf|ico|svg|bin|so|dylib|tar)$",
    re.I,
)
FIX_RE = re.compile(r"^(fix|revert|hotfix)\b|fix\(|\brevert", re.I)
EXT = [
    ("REPO_URL", r"(?i)(?:https?://|ssh://)?(?:git@)?(?:www\.)?(?:github\.com|gitlab\.com|bitbucket\.org)[:/][^\s\"'<>()\[\]{},;]+", "<REPO_URL>"),
    ("EMAIL", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<EMAIL>"),
    (
        "TOKEN",
        r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16}|hf_[A-Za-z0-9]{30,}|\b\d{8,10}:AA[0-9A-Za-z_-]{30,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,})",
        "<SECRET>",
    ),
    ("HOME_ABS", r"(?:/Users|/home)/[^\s\"'<>()\[\]{},;]+", "<PATH>"),
    ("HOME_REL", r"(?<![\w/])~/[^\s\"'<>()\[\]{},;]*", "<PATH>"),
    ("HOST", r"(?i)\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9-]+)*\.(?:local|internal)\b", "<HOST>"),
    ("IBAN", r"\bTR\d{2}(?:\s?\d{4}){5}\s?\d{2}\b", "<IBAN>"),
    ("PHONE", r"(?:\+90|\b0)\s?5\d{2}[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}\b", "<PHONE>"),
]
IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
KEEP_KEYS = {"id", "conv", "gold", "area", "case", "label", "kind", "basis", "role", "source"}


class PrepError(Exception):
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
    with open(p, errors="replace") as f:
        out = []
        for line in f:
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return out


def norm300(s):
    return re.sub(r"\s+", " ", re.sub(r"<[A-Z_]+(?:_\d+)?>", "<X>", s or ""))[:300]


def walk(v, f, key=None):
    if isinstance(v, str):
        return v if key in KEEP_KEYS else f(v)
    if isinstance(v, list):
        return [walk(x, f, key) for x in v]
    if isinstance(v, dict):
        return {k: walk(x, f, k) for k, x in v.items()}
    return v


def strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, list):
        for x in v:
            yield from strings(x)
    elif isinstance(v, dict):
        for k, x in v.items():
            yield k
            yield from strings(x)


class Masker:
    """mask.py rules + private name/repo rules (VM-only file) + the extended rules."""

    def __init__(self, masker_dir, name_rules=None, repo_names=()):
        sys.path.insert(0, masker_dir)
        import mask as mk

        self.mk, self.dir = mk, masker_dir
        self.names = []
        if name_rules:
            for n, pat, ph in json.load(open(name_rules)):
                self.names.append((n, re.compile(pat), ph))
        repos = sorted({r for r in repo_names if len(r) > 3}, key=lambda r: (-len(r), r.lower()))
        if repos:
            alt = "|".join(re.escape(r) for r in repos)
            self.names.insert(0, ("REPO", re.compile(r"(?i)(?<![^\W_])(?:" + alt + r")(?![^\W_])"), "<REPO>"))
        self.ext = [(n, re.compile(p), ph) for n, p, ph in EXT]

    def selftest(self):
        r = subprocess.run([sys.executable, os.path.join(self.dir, "mask.py"), "selftest"], capture_output=True, text=True)
        try:
            ok = json.loads(r.stdout.strip().splitlines()[-1]).get("result") == "PASS"
        except Exception:
            ok = False
        if not ok:
            raise PrepError(EXIT_GATE, "masker selftest failed")

    def name_pass(self, s):
        for _n, rx, ph in self.names:
            s = rx.sub(ph, s)
        return s

    def text(self, s):
        s = self.mk.mask_text(self.name_pass(s))
        for _n, rx, ph in self.ext:
            s = rx.sub(ph, s)
        return IP_RE.sub(lambda m: m.group(0) if m.group(0).startswith("127.") or m.group(0) == "0.0.0.0" else "<IP>", s)

    def ext_scan(self, d):
        c = collections.Counter()
        for fn in sorted(os.listdir(d)):
            if not fn.endswith((".jsonl", ".json")):
                continue
            p = os.path.join(d, fn)
            rows = load_jsonl(p) if fn.endswith(".jsonl") else [json.load(open(p))]
            for s in strings(rows):
                for n, rx, _ph in self.ext + self.names:
                    c[n] += len(rx.findall(s))
                c["IP"] += sum(1 for m in IP_RE.finditer(s) if not (m.group(0).startswith("127.") or m.group(0) == "0.0.0.0"))
        return {k: v for k, v in c.items() if v}

    def gate(self, d, gitleaks):
        g = {}
        r = subprocess.run([sys.executable, os.path.join(self.dir, "mask.py"), "scan", "--in", d], capture_output=True, text=True)
        try:
            g["masker_scan"] = json.loads(r.stdout.strip().splitlines()[-1])["regex_findings"]
        except Exception:
            g["masker_scan"] = -1
        with tempfile.TemporaryDirectory() as t:
            rp = os.path.join(t, "gl.json")
            try:
                subprocess.run(
                    [gitleaks, "dir", d, "--no-banner", "--redact", "--report-format", "json", "--report-path", rp, "--exit-code", "0"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                g["gitleaks"] = len(json.load(open(rp)))
            except Exception:
                g["gitleaks"] = -1
        g["extended_by_rule"] = self.ext_scan(d)
        g["extended"] = sum(g["extended_by_rule"].values())
        g["pass"] = g["masker_scan"] == 0 and g["gitleaks"] == 0 and g["extended"] == 0
        return g


# ---------------------------------------------------------------- source (a): work-dir git history
def git(d, *a):
    r = subprocess.run(["git", "-C", d, *a], capture_output=True, text=True, errors="replace", timeout=300)
    return r.stdout if r.returncode == 0 else ""


REMOTE_NAMES = set()


def find_repos(roots, depth=4):
    """Return {common_git_dir: (repo_name, workdir)}; worktrees of one clone collapse to one entry."""
    out = {}
    for root in roots:
        base = root.rstrip("/").count("/")
        for dp, dns, fns in os.walk(root):
            if ".git" in dns or ".git" in fns:
                common = git(dp, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
                if common and common not in out:
                    url = git(dp, "config", "--get", "remote.origin.url").strip()
                    name = re.sub(r"\.git$", "", url.rstrip("/").split("/")[-1].split(":")[-1]) if url else os.path.basename(dp)
                    out[common] = (name, dp)
                    if url:
                        REMOTE_NAMES.add(name)
                dns[:] = [x for x in dns if x != ".git"]
            if dp.count("/") - base >= depth:
                dns[:] = []
    return out


def base_subject(s):
    return re.sub(r"\s*\(#\d+\)\s*$", "", s).strip()


def collect_commits(repos, since):
    commits, on_default, reverted = {}, set(), {}
    for _common, (name, d) in sorted(repos.items()):
        for ref in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
            if git(d, "rev-parse", "--verify", "-q", ref).strip():
                on_default |= set(git(d, "rev-list", "--since=" + since, ref).split())
                break
        out = git(d, "log", "--all", "--since=" + since, "--format=%x1e%H%x1f%P%x1f%ct%x1f%s%x1f%b%x1f", "--numstat", "--no-renames")
        for blk in out.split("\x1e"):
            h = blk.split("\x1f")
            if len(h) < 6 or h[0] in commits:
                continue
            sha, parents, ct, subj, body, stat = h[:6]
            files = [(p[2], p[0], p[1]) for p in (x.split("\t") for x in stat.split("\n")) if len(p) == 3]
            commits[sha] = dict(sha=sha, parents=parents.split(), ct=int(ct), subject=subj, body=body.strip(), files=files, repo=name, dir=d)
            m = re.search(r"This reverts commit ([0-9a-f]{7,40})", body)
            if m:
                reverted[m.group(1)[:7]] = subj[:140]
    return commits, on_default, reverted


def snippet(c, names):
    if not names:
        return ""
    lines = []
    for line in git(c["dir"], "show", c["sha"], "--format=", "--unified=1", "--no-renames", "--", *names[:6]).split("\n"):
        if line.startswith(("diff --git", "@@")) or (line[:1] in ("+", "-") and not line.startswith(("+++ ", "--- "))):
            if line.startswith("diff --git"):
                line = "diff: " + line.split(" b/")[-1]
            lines.append(line[:160])
        if len(lines) >= 24:
            break
    return "\n".join(lines)


def workdir_episodes(roots, since, now, settle_hours, prs, merge_by_sha):
    commits, on_default, reverted = collect_commits(find_repos(roots), since)
    children = collections.defaultdict(list)
    for c in commits.values():
        for p in c["parents"]:
            children[p].append(c)
    groups = collections.defaultdict(list)
    for c in commits.values():
        if len(c["parents"]) <= 1:
            groups[(c["repo"], base_subject(c["subject"]))].append(c)
    sft, dpo, stats = [], [], collections.Counter()
    for (repo, subj), ms in sorted(groups.items()):
        rep = sorted(ms, key=lambda m: (bool(re.search(r"\(#\d+\)\s*$", m["subject"])), m["ct"], m["sha"]))[0]
        fixes = [k["subject"][:140] for m in ms for k in children[m["sha"]] if FIX_RE.search(k["subject"]) and not FIX_RE.search(m["subject"])]
        revs = [reverted[m["sha"][:7]] for m in ms if m["sha"][:7] in reverted]
        state = [prs.get(m["sha"]) for m in ms]
        merged = any(m["sha"] in on_default for m in ms) or "MERGED" in state
        if revs:
            oc = "reverted"
        elif "CLOSED" in state and not merged:
            oc = "pr_closed_unmerged"
        elif merged:
            oc = "merged"
        elif fixes:
            oc = "fix_forward"
        else:
            stats["pending"] += 1
            continue
        if now - max(m["ct"] for m in ms) < settle_hours * 3600:
            stats["not_settled"] += 1
            continue
        label = "APPROVE" if oc == "merged" else "CHANGES"
        kept = [f for f in rep["files"] if not SKIP_FILE.search(f[0])]
        ins = sum(int(a) for _, a, _b in kept if a.isdigit())
        dele = sum(int(b) for _, _a, b in kept if b.isdigit())
        tests = sum(1 for f, _a, _b in kept if re.search(r"(^|/)(tests?|__tests__)/|test_|_test\.|\.test\.|\.spec\.|Test\.java$", f))
        kinds = collections.Counter(os.path.splitext(f)[1].lower() or "(none)" for f, _a, _b in kept)
        names = [f for f, _a, _b in kept]
        L = [f"Merge-gate review of a change from a chief work directory (repository {repo}).", f"Commit {rep['sha'][:12]}: {subj}"]
        if rep["body"]:
            L.append("Commit body: " + rep["body"][:700])
        L.append(f"Diff stats: {len(kept)} files, +{ins}/-{dele}, {tests} test files; file types {json.dumps(dict(kinds.most_common(5)))}")
        if names:
            L.append("Files: " + ", ".join(names[:10]))
        sn = snippet(rep, names)
        if sn:
            L.append("Diff excerpt (bounded):\n" + sn)
        L.append(
            "Decide whether this change is ready to proceed through the merge gate (APPROVE) or needs changes (REQUEST_CHANGES). You only advise; gates and the owner decide."
        )
        user = "\n".join(L) + INSTR
        ev = []
        if label == "APPROVE":
            ev.append("The change landed on the default branch.")
            if fixes:
                ev.append("Follow-up commits refined it: " + "; ".join(fixes[:2]))
            gate = next((merge_by_sha[m["sha"]] for m in ms if m["sha"] in merge_by_sha), None)
            if gate:
                ev.append("Recorded merge-gate evidence: " + gate[:400])
            nxt = "Next step: proceed with the gated merge if all required checks are green; a human stays accountable."
        else:
            if oc == "pr_closed_unmerged":
                ev.append("The pull request was closed without merging.")
            if fixes:
                ev.append("A follow-up fix commit was needed on top of this change: " + "; ".join(fixes[:2]))
            if revs:
                ev.append("The change was reverted: " + revs[0])
            nxt = "Next step: return the change to the chief for rework, then re-run the gates on the new head."
        verdict = "VERDICT: APPROVE" if label == "APPROVE" else "VERDICT: REQUEST_CHANGES"
        good = verdict + "\n" + "\n".join("- " + x for x in ev) + "\n" + nxt
        bad = (
            "VERDICT: REQUEST_CHANGES\n- Requesting changes although the change passed its gates and was merged."
            if label == "APPROVE"
            else "VERDICT: APPROVE\n- Treating the change as ready without waiting for the recorded outcome."
        )
        uid = hashlib.sha256(("workdir|" + repo + "|" + rep["sha"]).encode()).hexdigest()[:16]
        conv = "wd-" + hashlib.sha256((repo + "|" + subj).encode()).hexdigest()[:8]
        case = ("fix_forward_merged" if fixes else "green_ci_merged") if oc == "merged" else oc
        msgs = [{"role": "system", "content": SYS}, {"role": "user", "content": user}]
        meta = {"_commits": [m["sha"] for m in ms], "_new_key": uid}
        sft.append(
            dict(
                id=uid,
                conv=conv,
                kind="review",
                area="technology",
                label=label,
                case=case,
                source="chief-workdir",
                messages=msgs + [{"role": "assistant", "content": good}],
                **meta,
            )
        )
        dpo.append(
            dict(
                id=uid,
                basis="workdir_" + oc,
                area="technology",
                case=case,
                source="chief-workdir",
                prompt=msgs,
                chosen=[{"role": "assistant", "content": good}],
                rejected=[{"role": "assistant", "content": bad}],
                **meta,
            )
        )
    stats["commits"] = len(commits)
    return sft, dpo, dict(stats)


# ---------------------------------------------------------------- source (b): Antigravity transcripts
def trunc_prompt(t, n=6000):
    return t if len(t) <= n else t[:4000] + "\n[...]\n" + t[-(n - 4010) :]


def trunc_resp(t, n=3000):
    return t if len(t) <= n else t[:n] + "\n[...]"


def transcript_episodes(brain, conv_db, since_iso, masker_dir, merged_prs, merge_log):
    sys.path.insert(0, masker_dir)
    import format_pairs as fp

    con = sqlite3.connect("file:" + conv_db + "?immutable=1", uri=True)
    cur = con.execute("select conversation_id,agent_name,status,killed from conversation_summaries")
    meta = {r[0]: dict(agent=r[1] or "", status=r[2], killed=r[3]) for r in cur}
    con.close()
    since_ts = time.mktime(time.strptime(since_iso[:10], "%Y-%m-%d"))
    pairs, stats = [], collections.Counter()
    for conv in sorted(os.listdir(brain)):
        p = os.path.join(brain, conv, ".system_generated", "logs", "transcript_full.jsonl")
        if not os.path.exists(p) or os.path.getmtime(p) < since_ts:
            continue
        stats["files"] += 1
        for x in fp.conv_pairs(conv, fp.load(p)):
            if str(x.get("ts") or "") >= since_iso and len(x["prompt"]) + len(x["response"]) <= 12000:
                x["_full"] = conv
                pairs.append(x)
    pairs = fp.dedupe(pairs)
    stats["pairs"] = len(pairs)
    rows = []
    for x in pairs:
        m = meta.get(x["_full"])
        area = AREA.get(m["agent"], "other") if m else "unknown"
        v = x.get("verdict")
        closed = bool(m) and m["status"] == "CASCADE_RUN_STATUS_IDLE" and (not m["killed"] or v is not None or x["kind"] != "review")
        if not closed:
            stats["open_or_unknown"] += 1
            continue
        label = case = None
        prompt, resp = x["prompt"], x["response"]
        prs = x.get("prs") or []
        if x["kind"] == "review" and v:
            label = "APPROVE" if v == "APPROVE" else "CHANGES"
            case = "review_approve" if v == "APPROVE" else ("reject" if v == "REJECT" else "review_changes")
        elif x["kind"] != "review" and prs and RED_CI.search(prompt[:3000]):
            label, case = "CHANGES", "red_ci"
        elif x["kind"] != "review" and prs and any(q in merged_prs for q in prs) and GREEN_CI.search(prompt[:3000]) and not RED_ANY.search(prompt[:3000]):
            label, case = "APPROVE", "green_ci_merged"
        user = trunc_prompt(prompt) + (INSTR if label else "")
        ans = (("VERDICT: APPROVE\n" if label == "APPROVE" else "VERDICT: REQUEST_CHANGES\n") if label else "") + trunc_resp(resp)
        rows.append(
            dict(
                id=x["id"],
                conv=x["conv"],
                kind=x["kind"],
                area=area,
                label=label,
                case=case,
                source="antigravity",
                messages=[{"role": "system", "content": SYS}, {"role": "user", "content": user}, {"role": "assistant", "content": ans}],
                _commits=[],
                _new_key=x["id"],
            )
        )
    rework = []
    for d in fp.build_dpo(pairs, fp.load_outcomes(merge_log)):
        if d.get("basis") != "rework":
            continue
        rework.append(
            dict(
                id=d["id"],
                basis="rework",
                area="management",
                case="rework",
                source="antigravity",
                prompt=[d["prompt"][0], {"role": "user", "content": trunc_prompt(d["prompt"][-1]["content"])}],
                chosen=[{"role": "assistant", "content": trunc_resp(d["chosen"][0]["content"], 1500)}],
                rejected=[{"role": "assistant", "content": trunc_resp(d["rejected"][0]["content"], 1500)}],
                _commits=[],
                _new_key=d["id"],
            )
        )
    return rows, rework, dict(stats)


def synth_pairs(rows, rnd):
    """build_run3-style contrast pairs from labelled transcript rows."""
    ap = [r for r in rows if r["label"] == "APPROVE"]
    ch = [r for r in rows if r["label"] == "CHANGES"]
    out = []
    if not ap or not ch:
        return out

    def body(r):
        return trunc_resp(r["messages"][2]["content"].split("\n", 1)[-1], 1500)

    def mk(x, other, wrong, basis):
        return dict(
            id=hashlib.sha1((basis + x["id"] + other["id"]).encode()).hexdigest()[:16],
            basis=basis,
            area=x["area"],
            case=x["case"],
            source="antigravity",
            prompt=x["messages"][:2],
            chosen=[x["messages"][2]],
            rejected=[{"role": "assistant", "content": wrong + "\n" + body(other)}],
            _commits=[],
            _new_key=x["_new_key"],
        )

    for x in ch:
        out.append(mk(x, rnd.choice(ap), "VERDICT: APPROVE", "changes_vs_approve"))
    for x in rnd.sample(ap, min(len(ap), len(ch))):
        out.append(mk(x, rnd.choice(ch), "VERDICT: REQUEST_CHANGES", "approve_vs_changes"))
    return out


# ---------------------------------------------------------------- isolation, balance, counts
def user_of(r):
    msgs = r.get("messages") or r.get("prompt")
    return msgs[-1]["content"] if r.get("prompt") else msgs[1]["content"]


class EvalGuard:
    def __init__(self, rows, mask):
        self.ids = {e["id"] for e in rows}
        self.convs = {str(e["conv"])[:8] for e in rows if e.get("conv")}
        prompts = [e["prompt"] for e in rows] + [mask(e["prompt"]) for e in rows]
        self.exact = set(prompts)
        self.prefix = {norm300(p) for p in prompts}
        self.text = "\n".join(e["prompt"] + "\n" + str(e.get("ref", "")) for e in rows)

    def hit(self, r, new=True):
        u = user_of(r)
        if r.get("id") in self.ids:
            return "id"
        if u in self.exact:
            return "exact_prompt"
        if norm300(u) in self.prefix:
            return "prefix300"
        if new and str(r.get("conv", ""))[:8] in self.convs:
            return "conv"
        if any(c[:8] in self.text for c in r.get("_commits", [])):
            return "commit"
        return None


def table(rows, a="area", b="label"):
    t = collections.defaultdict(collections.Counter)
    for r in rows:
        t[str(r.get(a))][str(r.get(b) or "unlabeled")] += 1
    return {k: dict(v) for k, v in sorted(t.items())}


def rebalance(new, rnd, max_unlabeled=150):
    """Per area: oversample the minority label to >=35% (at most x5); cap the majority at max(100, 5*minority)."""
    out, by = [], collections.defaultdict(lambda: collections.defaultdict(list))
    unl = [r for r in new if not r.get("label")]
    for r in new:
        if r.get("label"):
            by[r["area"]][r["label"]].append(r)
    for area in sorted(by):
        groups = sorted(by[area].values(), key=len)
        if len(groups) == 1:
            g = groups[0][:]
            rnd.shuffle(g)
            out += g[:100]
            continue
        mn, mj = groups[0], groups[1][:]
        rnd.shuffle(mj)
        mj = mj[: max(100, 5 * len(mn))]
        k = max(1, min(5, math.ceil(0.35 * len(mj) / (0.65 * len(mn)))))
        out += mj + mn * k
    rnd.shuffle(unl)
    return out + unl[:max_unlabeled]


def replay(base, n, rnd):
    """Stratified (area,label) proportional sample of the frozen base set."""
    if n >= len(base):
        return base[:]
    groups = collections.defaultdict(list)
    for r in base:
        groups[(str(r.get("area")), str(r.get("label")))].append(r)
    out = []
    for k in sorted(groups):
        g = groups[k][:]
        rnd.shuffle(g)
        out += g[: max(1, round(n * len(g) / len(base)))]
    rnd.shuffle(out)
    return out[:n]


def dump_jsonl(p, rows):
    with open(p, "w") as f:
        for r in rows:
            f.write(json.dumps({k: v for k, v in r.items() if not k.startswith("_")}, ensure_ascii=False) + "\n")


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, help="new runNdata folder (must not exist)")
    ap.add_argument("--eval", required=True)
    ap.add_argument("--eval-sha", required=True)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--base-dir", required=True)
    ap.add_argument("--base-train-sha", required=True)
    ap.add_argument("--base-dpo-sha", required=True)
    ap.add_argument("--masker-dir", required=True)
    ap.add_argument("--name-rules")
    ap.add_argument("--repos-list")
    ap.add_argument("--repos-root", action="append", default=[])
    ap.add_argument("--brain-dir")
    ap.add_argument("--conv-db")
    ap.add_argument("--merge-log")
    ap.add_argument("--prs-json", help="optional {commit_sha: MERGED|CLOSED|OPEN}")
    ap.add_argument("--since", default="2026-12-17T10:00:00Z", help="base-set cutoff; older episodes are already in the base")
    ap.add_argument("--state", help="seen-ids file from the last successful night")
    ap.add_argument("--settle-hours", type=float, default=24)
    ap.add_argument("--min-new", type=int, default=40)
    ap.add_argument("--min-new-changes", type=int, default=8)
    ap.add_argument("--max-rows", type=int, default=1600)
    ap.add_argument("--gitleaks", default="gitleaks")
    ap.add_argument("--now", type=float, default=None, help=argparse.SUPPRESS)
    return ap.parse_args(argv)


def run(a):
    if os.path.exists(a.out):
        raise PrepError(EXIT_INPUT, "--out already exists; data folders are never overwritten")
    need = [a.eval, os.path.join(a.base_dir, "train_sft.jsonl"), os.path.join(a.base_dir, "dpo.jsonl"), os.path.join(a.masker_dir, "mask.py")]
    need += a.repos_root + [x for x in (a.brain_dir, a.conv_db, a.merge_log, a.state, a.name_rules, a.repos_list, a.prs_json) if x]
    if any(not os.path.exists(p) for p in need):
        raise PrepError(EXIT_INPUT, "missing input: " + ", ".join(os.path.basename(p) for p in need if not os.path.exists(p)))
    if bool(a.brain_dir) != bool(a.conv_db) or not (a.brain_dir or a.repos_root):
        raise PrepError(EXIT_INPUT, "give --repos-root and/or both --brain-dir and --conv-db")
    if fsha(a.eval) != a.eval_sha:
        raise PrepError(EXIT_EVAL, "locked eval sha mismatch at start")
    if fsha(os.path.join(a.base_dir, "train_sft.jsonl")) != a.base_train_sha or fsha(os.path.join(a.base_dir, "dpo.jsonl")) != a.base_dpo_sha:
        raise PrepError(EXIT_DATA, "base corpus sha mismatch")
    rnd = random.Random(a.seed)
    now = a.now or time.time()
    repo_names = set(open(a.repos_list).read().split()) if a.repos_list else set()
    find_repos(a.repos_root)
    repo_names |= REMOTE_NAMES
    masker = Masker(a.masker_dir, a.name_rules, repo_names - {"mock"})
    masker.selftest()
    merge_rows = load_jsonl(a.merge_log) if a.merge_log else []
    merge_by_sha, merged_prs = {}, set()
    for m in merge_rows:
        ev = m.get("gate") or m.get("reason") or ""
        ev = ev if isinstance(ev, str) else json.dumps(ev)
        for k in ("head", "merge_sha"):
            if m.get(k) and ev:
                merge_by_sha[m[k]] = ev
        if m.get("pr") is not None:
            merged_prs.add(f"?#{m['pr']}")
            merged_prs.add(f"{(m.get('repo') or '').split('/')[-1]}#{m['pr']}")
    sft, dpo, sources = [], [], {}
    if a.repos_root:
        prs = json.load(open(a.prs_json)) if a.prs_json else {}
        s, d, sources["workdirs"] = workdir_episodes(a.repos_root, a.since, now, a.settle_hours, prs, merge_by_sha)
        sft += s
        dpo += d
    if a.brain_dir:
        s, d, sources["transcripts"] = transcript_episodes(a.brain_dir, a.conv_db, a.since, a.masker_dir, merged_prs, a.merge_log)
        sft += s
        dpo += d + synth_pairs(s, rnd)

    base_sft = load_jsonl(os.path.join(a.base_dir, "train_sft.jsonl"))
    base_dpo = load_jsonl(os.path.join(a.base_dir, "dpo.jsonl"))
    # the frozen base is already gated; only the name pass is re-applied, for repo names it did not know about
    remasked = sum(len(rx.findall(s)) for s in strings(base_sft + base_dpo) for _n, rx, _p in masker.names)
    base_sft, base_dpo = walk(base_sft, masker.name_pass), walk(base_dpo, masker.name_pass)
    guard = EvalGuard(load_jsonl(a.eval), masker.text)
    base_blob = "\n".join(user_of(r) for r in base_sft + base_dpo)
    base_ids = {r["id"] for r in base_sft}
    excluded = collections.Counter()

    def fresh(rows, is_sft):
        keep, seen_prompt = [], set()
        for r in rows:
            why = guard.hit(r)
            if why:
                excluded["eval_" + why] += 1
                continue
            if (r["source"] == "chief-workdir" and any(c[:12] in base_blob for c in r["_commits"])) or (is_sft and r["id"] in base_ids):
                excluded["dup_base"] += 1
                continue
            masked = walk({k: v for k, v in r.items() if not k.startswith("_")}, masker.text)
            why = guard.hit(masked)
            if why:
                excluded["eval_" + why] += 1
                continue
            key = (norm300(user_of(masked)) if r["source"] == "antigravity" else user_of(masked)) if is_sft else r["id"] + str(r.get("basis"))
            if key in seen_prompt:
                excluded["dup_new"] += 1
                continue
            seen_prompt.add(key)
            masked["_commits"], masked["_new_key"] = r["_commits"], r["_new_key"]
            keep.append(masked)
        return keep

    new_sft, new_dpo = fresh(sft, True), fresh(dpo, False)
    seen = set(json.load(open(a.state))["seen_ids"]) if a.state else set()
    unseen = [r for r in new_sft if r["_new_key"] not in seen]
    n_lab = sum(1 for r in unseen if r.get("label"))
    n_ch = sum(1 for r in unseen if r.get("label") == "CHANGES")
    counts = {
        "base_names_remasked": remasked,
        "seed": a.seed,
        "since": a.since,
        "sources": sources,
        "excluded": dict(excluded),
        "new_sft_rows": len(new_sft),
        "new_dpo_pairs": len(new_dpo),
        "new_by_area_label": table(new_sft),
        "unseen_labelled": n_lab,
        "unseen_changes": n_ch,
        "thresholds": {"min_new": a.min_new, "min_new_changes": a.min_new_changes},
        "new_by_source_label": table(new_sft, "source", "label"),
        "eval_sha256_start": a.eval_sha,
    }
    os.makedirs(a.out)
    skip = n_lab < a.min_new or n_ch < a.min_new_changes
    counts["skip"] = skip
    if not skip:
        bal = rebalance(new_sft, rnd)
        if len(bal) > a.max_rows // 2:
            rnd.shuffle(bal)
            bal = bal[: a.max_rows // 2]
        rep = replay(base_sft, a.max_rows - len(bal), rnd)
        train = bal + rep
        rnd.shuffle(train)
        pairs = [dict(r, new=True) for r in new_dpo] + base_dpo
        final_hits = collections.Counter(filter(None, (guard.hit(r, new=False) for r in train + pairs)))
        counts["overlap_final"] = dict(final_hits)
        if final_hits:
            raise PrepError(EXIT_DATA, "train/eval overlap in final files")
        dump_jsonl(os.path.join(a.out, "train_sft.jsonl"), train)
        dump_jsonl(os.path.join(a.out, "dpo.jsonl"), pairs)
        counts.update(
            train_rows=len(train),
            new_rows_after_rebalance=len(bal),
            replay_rows=len(rep),
            dpo_rows=len(pairs),
            train_by_area_label=table(train),
            dpo_by_area_basis=table(pairs, "area", "basis"),
        )
    counts["eval_sha256_end"] = fsha(a.eval)
    if counts["eval_sha256_end"] != a.eval_sha:
        raise PrepError(EXIT_EVAL, "locked eval sha mismatch at end")
    with open(os.path.join(a.out, "counts.json"), "w") as f:
        json.dump(counts, f, indent=1, sort_keys=True)
    counts["gate"] = masker.gate(a.out, a.gitleaks)
    with open(os.path.join(a.out, "counts.json"), "w") as f:
        json.dump(counts, f, indent=1, sort_keys=True)
    if not counts["gate"]["pass"]:
        for fn in ("train_sft.jsonl", "dpo.jsonl"):
            p = os.path.join(a.out, fn)
            if os.path.exists(p):
                os.remove(p)
        raise PrepError(EXIT_GATE, "leak gate failed: " + json.dumps(counts["gate"]))
    with open(os.path.join(a.out, "state.next.json"), "w") as f:
        json.dump({"seen_ids": sorted(seen | ({r["_new_key"] for r in new_sft} if not skip else set()))}, f)
    files = [fn for fn in ("train_sft.jsonl", "dpo.jsonl", "counts.json", "state.next.json") if os.path.exists(os.path.join(a.out, fn))]
    with open(os.path.join(a.out, "SHA256SUMS"), "w") as f:
        f.writelines(f"{fsha(os.path.join(a.out, fn))}  {fn}\n" for fn in files)
    return EXIT_SKIP if skip else 0


def main(argv=None):
    a = parse_args(argv)
    try:
        code = run(a)
    except PrepError as e:
        print(f"PREP_FAILED code={e.code} {e}", file=sys.stderr)
        return e.code
    print("SKIP_NIGHT" if code == EXIT_SKIP else "PREP_OK", open(os.path.join(a.out, "counts.json")).read())
    return code


if __name__ == "__main__":
    sys.exit(main())
