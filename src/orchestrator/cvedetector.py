"""Read-only client for huseyinbabal/cvedetector (runtime CVE view of images running in Kubernetes).

cvedetector matches running images against a hosted CVE feed (CISA KEV, EPSS, CVSS) without scanning. It cannot see
npm packages or a PR, so it is NOT a pre-merge gate. Its place here is the canary / blue-green stage: compare the CVEs
of the canary workloads with the stable ones and roll back on a NEW known-exploited or critical CVE.
Only GET requests are issued. No credentials are needed for the read API (ingest needs the agent token; never used here)."""
from __future__ import annotations
import json, urllib.error, urllib.parse, urllib.request

from .mask import mask


def parse_cves(text: str) -> list:
    d = json.loads(text)
    if not isinstance(d, dict) or "items" not in d:
        raise ValueError("not a cvedetector /api/v1/cves page")
    return [{"id": i["id"], "product": i.get("product", ""), "severity": (i.get("severity") or "unknown").lower(),
             "kev": bool(i.get("kev", False)), "epss": float(i.get("epss", 0.0)), "fixable": bool(i.get("fixable", False)),
             "images": int(i.get("images", 0))} for i in d["items"]]


def new_items(stable: list, canary: list) -> list:
    seen = {(i["id"], i["product"]) for i in stable}
    return [i for i in canary if (i["id"], i["product"]) not in seen]


def evaluate(cfg: dict, new: list) -> dict:
    if not cfg.get("enabled", False):
        return {"ok": True, "status": "not_configured", "violations": [], "review": []}
    V = []
    kev = [i for i in new if i["kev"]]
    if kev and cfg.get("block_kev", True):
        V.append({"code": "new_kev", "detail": f"{len(kev)} new known-exploited CVE(s), e.g. {kev[0]['id']} ({kev[0]['product']})"})
    bs = {s.lower() for s in cfg.get("block_severities", ["critical"])}
    crit = [i for i in new if i["severity"] in bs]
    if crit:
        V.append({"code": "new_critical", "detail": f"{len(crit)} new {sorted(bs)} CVE(s), e.g. {crit[0]['id']} ({crit[0]['product']})"})
    rs = {s.lower() for s in cfg.get("review_severities", [])}
    return {"ok": not V, "status": "evaluated", "violations": V, "review": [i for i in new if i["severity"] in rs and not i["kev"]]}


def fetch_cves(base_url: str, namespace: str | None = None, cluster: str | None = None, timeout: int = 10) -> dict:
    q = {"minSeverity": "high", "limit": "500"}
    if namespace:
        q["namespace"] = namespace
    if cluster:
        q["cluster"] = cluster
    url = f"{base_url.rstrip('/')}/api/v1/cves?{urllib.parse.urlencode(q)}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=timeout) as r:
            body = r.read().decode()
    except (urllib.error.URLError, OSError) as e:
        return {"status": "unreachable", "items": [], "error": mask(str(e))[:200]}
    try:
        return {"status": "ok", "items": parse_cves(body), "error": None}
    except (ValueError, KeyError) as e:
        return {"status": "error", "items": [], "error": mask(str(e))[:200]}


def canary_gate(cfg: dict, stable_ns: str, canary_ns: str) -> dict:
    if not cfg.get("enabled", False):
        return {"ok": True, "status": "not_configured", "violations": [], "metrics": {}}
    s = fetch_cves(cfg["base_url"], namespace=stable_ns, cluster=cfg.get("cluster"))
    c = fetch_cves(cfg["base_url"], namespace=canary_ns, cluster=cfg.get("cluster"))
    bad = next((x for x in (s, c) if x["status"] != "ok"), None)
    if bad:
        if cfg.get("require", False):
            return {"ok": False, "status": bad["status"], "metrics": {},
                    "violations": [{"code": f"cvedetector_{bad['status']}", "detail": bad["error"] or bad["status"]}]}
        return {"ok": True, "status": bad["status"], "violations": [], "metrics": {}}
    new = new_items(s["items"], c["items"])
    ev = evaluate(cfg, new)
    return {"ok": ev["ok"], "status": "evaluated", "violations": ev["violations"],
            "metrics": {"stable_total": len(s["items"]), "canary_total": len(c["items"]), "new_total": len(new),
                        "new_kev": sum(i["kev"] for i in new), "new_critical": sum(i["severity"] == "critical" for i in new),
                        "review": [i["id"] for i in ev["review"]]}}
