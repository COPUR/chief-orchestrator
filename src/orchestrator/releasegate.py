"""Release-declaration gate (the owner, 9 Dec 2026): a chief PR must carry a `.release/feature.yaml` declaration (and a current
`.release/events.jsonl` export). A `feature:<ID>:<change>` label without a declaration fails with a clear message.
Runs inside the existing policy gate activity; policy: `release:` section of policy/<chief>.yaml."""
from __future__ import annotations
import subprocess
from . import export as X, ingest as I
from .gates import any_match


def _git(m, *a):
    p = subprocess.run(["git", "-C", m, *a], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"git {a[0]} failed: {p.stderr.strip()[-160:]}")
    return p.stdout


def check(mirror, base, head, policy, labels) -> dict:
    cfg = policy.get("release")
    if not cfg:
        return {"ok": True, "violations": [], "metrics": {"applies": False, "policy": "no release section"}}
    V, decl_path, exp_path = [], cfg.get("declaration", ".release/feature.yaml"), cfg.get("export", ".release/events.jsonl")
    try:
        changed = _git(mirror, "diff", "--name-only", f"{base}...{head}").splitlines() if base != head else []
        try:
            lab = I.parse_labels(labels)
            lab_keys = [f"{d['id']}:{d['change']}" for d in lab]
        except I.IngestError as e:
            lab, lab_keys = [], []
            V.append({"code": "feature_declaration_invalid", "detail": str(e)})
        impl = [p for p in changed if any_match(p, policy.get("impl_globs"))]
        if not (lab or impl):
            return {"ok": not V, "violations": V, "metrics": {"applies": False}}
        declared, decl_ok = [], False
        if cfg.get("require_declaration", True):
            if decl_path not in changed:
                why = (f"PR is labelled {', '.join('feature:' + k for k in lab_keys)}" if lab_keys else
                       f"PR changes implementation files (e.g. {impl[0]})")
                V.append({"code": "feature_declaration_missing",
                          "detail": f"{why} but has no {decl_path} declaration in this PR. Add {decl_path} with "
                                    f"`features: [{{id, change: added|changed|removed, tests, paths}}]` and a current {exp_path}."})
            else:
                try:
                    decls = I.parse_feature_yaml(_git(mirror, "show", f"{head}:{decl_path}"))
                    if not decls:
                        raise I.IngestError(f"{decl_path} declares no features")
                    declared, decl_ok = sorted(d["id"] for d in decls), True
                    have = {f"{d['id']}:{d['change']}" for d in decls}
                    for k in lab_keys:
                        if k not in have:
                            V.append({"code": "feature_declaration_mismatch",
                                      "detail": f"label feature:{k} has no matching entry in {decl_path} (declared: {sorted(have)})"})
                except Exception as e:  # yaml error, IngestError
                    V.append({"code": "feature_declaration_invalid", "detail": f"{decl_path}: {str(e)[:200]}"})
        export_events = None
        if cfg.get("require_export", False):
            try:
                text = _git(mirror, "show", f"{head}:{exp_path}")
            except RuntimeError:
                V.append({"code": "release_export_missing", "detail": f"{exp_path} (deterministic export of the release event log) is not at head; run `bin/release export <repo> --to <worktree>` and commit it"})
            else:
                v = X.verify_text(text); export_events = v["count"]
                if v["secrets"]:
                    V.append({"code": "release_export_secret", "detail": f"{exp_path} contains secret-like content: {v['secrets']}"})
                elif not v["ok"]:
                    V.append({"code": "release_export_broken", "detail": f"{exp_path} hash chain is broken or unreadable (broken at {v['broken_at']})"})
        return {"ok": not V, "violations": V, "metrics": {"applies": True, "declared": declared, "labels": lab_keys, "export_events": export_events}}
    except Exception as e:
        return {"ok": False, "violations": [{"code": "release_check_error", "detail": str(e)[:200]}], "metrics": {}}
