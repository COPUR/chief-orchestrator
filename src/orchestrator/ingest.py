"""Ingest feature events from merged PRs (label `feature:<ID>:<added|changed|removed>` or a `.release/feature.yaml`
change declaration) and from backfill files that use the same contract. Idempotent per (PR/commit, feature)."""
from __future__ import annotations
import pathlib, re
import yaml
from . import events as E

CHANGES = {"added": "FeatureAdded", "changed": "FeatureChanged", "removed": "FeatureRemoved"}
LABEL = re.compile(r"^feature:([A-Za-z0-9._-]+):([a-z]+)$")


class IngestError(ValueError):
    pass


def _decl(d):
    if not d.get("id"):
        raise IngestError("feature declaration needs an id")
    if d.get("change") not in CHANGES:
        raise IngestError(f"feature {d['id']}: change must be one of {sorted(CHANGES)}")
    return d


def parse_feature_yaml(text):
    doc = yaml.safe_load(text or "") or {}
    return [_decl(dict(d)) for d in doc.get("features", [])]


def parse_labels(labels):
    out = []
    for l in labels or []:
        if not l.startswith("feature:"):
            continue
        m = LABEL.match(l)
        if not m or m.group(2) not in CHANGES:
            raise IngestError(f"bad feature label {l}")
        out.append({"id": m.group(1), "change": m.group(2)})
    return out


def _events_for(repo, decls, evs, actor, commit, pr, ts, mvp):
    proj = E.project(evs)
    seen = {(e["type"], e.get("feature"), e.get("commit")) for e in evs}
    out = []
    for d in decls:
        t = CHANGES[d["change"]]
        cur = proj.get(d["id"])
        if t == "FeatureAdded":
            version = (max(h["version"] for h in cur["history"]) + 1) if cur and cur["history"] else 1
        else:
            if not cur:
                raise IngestError(f"feature {d['id']} was not added before it was {d['change']}")
            version = max(h["version"] for h in cur["history"]) + (1 if t == "FeatureChanged" else 0)
        if (t, d["id"], commit) in seen:
            continue
        data = {k: d[k] for k in ("expected_diff", "migrations") if d.get(k) is not None}
        out.append(E.make_event(t, repo, feature=d["id"], version=version, actor=actor, commit=commit, pr=pr,
                                mvp=d.get("mvp") or mvp, tests=d.get("tests", cur["tests"] if cur else []),
                                paths=d.get("paths", cur["paths"] if cur else []), data=data, ts=ts))
    return out


def ingest_pr(store, repo, pr):
    decls = parse_feature_yaml(pr.get("feature_yaml")) + parse_labels(pr.get("labels"))
    if not decls:
        return []
    evs = [r["event"] for r in store.read(repo)]
    new = _events_for(repo, decls, evs, pr.get("author") or "unknown", pr["merge_commit"], pr["number"],
                      pr.get("merged_at"), pr.get("mvp"))
    for e in new:
        store.append(e)
    return new


def backfill(store, path):
    doc = yaml.safe_load(pathlib.Path(path).read_text())
    repo, out = doc["repo"], []
    for ent in doc["entries"]:
        evs = [r["event"] for r in store.read(repo)]
        new = _events_for(repo, [_decl(dict(d)) for d in ent["features"]], evs, ent.get("actor", "backfill"),
                          ent["commit"], ent.get("pr"), ent.get("ts"), ent.get("mvp"))
        for e in new:
            store.append(e)
        out += new
    return out
