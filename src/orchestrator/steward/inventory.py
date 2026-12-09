"""Unknown-artifact detection: a periodic inventory diffs disk usage against config/artifact-lifecycle.yaml. Paths and producers
without a rule are flagged (GUI, report, alert when new); nothing here deletes anything."""
from __future__ import annotations
import json, pathlib
from . import audit as AU, core as K

MIB = 1024 ** 2


def _covers(lc):
    cov = {}
    for name, m in lc["modules"].items():
        for k in ("roots", "paths", "protect_paths"):
            for p in m.get(k, []):
                cov[p] = name
        for k in ("global_caches", "bundle"):
            for v in (m.get(k) or {}).values():
                if isinstance(v, str) and v.startswith("/"):
                    cov[v] = name
        for grp in m.get("generations", []):
            for p in grp:
                cov[p] = name
        for a in m.get("aged", []):
            cov[a["path"]] = name
    for p in lc["safety"]["denylist_paths"]:
        cov[p] = "denylist"
    return {pathlib.Path(k): v for k, v in cov.items()}


def _known(lc):
    return {pathlib.Path(p): f"known: {why}" for p, why in (lc.get("inventory", {}).get("known") or {}).items()}


def classify(path, cov, known=None):
    """Rules, report-only areas and the denylist cover a path and everything below it; `known` entries match exactly, so a known
    parent (e.g. ~/.local) never hides an unknown child inside a watched dir."""
    p = pathlib.Path(path)
    if known and p in known:
        return known[p]
    for root, owner in cov.items():
        if p == root or root in p.parents:
            return owner
    return None


def scan(c, ctx, sizer=K.du):
    lc = c["lifecycle"]
    inv = lc.get("inventory", {})
    cov, known = _covers(lc), _known(lc)
    min_b = int(inv.get("min_mib", c.get("steward", {}).get("inventory_min_mib", 100))) * MIB
    dirs = [pathlib.Path(d) for d in inv.get("watch", [])]
    home = pathlib.Path(ctx.platform.var("home"))
    kids = set()
    for d in dirs:
        if d.is_dir() and not d.is_symlink():
            kids.update(k for k in d.iterdir() if not k.is_symlink())
    if inv.get("watch_hidden_home") and home.is_dir():
        kids.update(k for k in home.iterdir() if k.name.startswith(".") and k.is_dir() and not k.is_symlink() and k not in dirs)
    rows, unknown = [], []
    for k in sorted(kids):
        owner = classify(k, cov, known)
        if owner is None and any(r != k and k in r.parents for r in cov):   # a parent of covered roots (e.g. ~/.gradle): look inside
            continue
        size = sizer(k)
        row = {"path": str(k), "bytes": size, "rule": owner}
        rows.append(row)
        if owner is None and size >= min_b:
            unknown.append({**row, "type": "path"})
    unknown += docker_unknowns(ctx, inv)
    return {"ts": AU.now(), "platform": lc["platform"], "rows": rows, "unknown": unknown,
            "report_only": report_only_sizes(lc, sizer), "lifecycle_schema": lc.get("schema_version")}


def docker_unknowns(ctx, inv):
    try:
        images = ctx.docker.images()
    except Exception as e:   # Docker down must not stop the filesystem inventory
        return [{"type": "docker", "path": "docker", "bytes": 0, "rule": None, "error": type(e).__name__}]
    thr = int(inv.get("unlabelled_image_min_mb", 500)) * 1000 ** 2
    out = []
    for im in images:
        lab = im.get("Labels") or {}
        if "org.copur.repo" in lab or "com.docker.compose.project" in lab:
            continue
        if int(im.get("Size") or 0) >= thr:
            out.append({"type": "image", "path": ((im.get("RepoTags") or ["<none>:<none>"])[0]), "id": im["Id"][:19],
                        "bytes": int(im.get("Size") or 0), "rule": None})
    return out


def report_only_sizes(lc, sizer):
    out = {}
    for name, m in lc["modules"].items():
        if m["action"] == "report_only":
            out[name] = {p: sizer(p) for p in m.get("paths", [])}
    return out


def diff_new(prev, cur):
    seen = {(u["type"], u["path"]) for u in (prev or {}).get("unknown", [])}
    return [u for u in cur["unknown"] if (u["type"], u["path"]) not in seen]


def run(c, ctx, audit, sizer=K.du):
    var = pathlib.Path(c["steward"]["var_dir"]); var.mkdir(parents=True, exist_ok=True)
    f = var / "inventory.json"
    prev = json.loads(f.read_text()) if f.exists() else None
    cur = scan(c, ctx, sizer)
    new = diff_new(prev, cur)
    cur["new_unknown"] = new
    f.write_text(json.dumps(cur))
    for u in new:
        audit.append(AU.build("flag_unknown", kind=u["type"], artifact=u["path"], size=u["bytes"], event="inventory_tick",
                              rule=None, outcome="flagged", detail={"never_deleted": True}))
    return cur
