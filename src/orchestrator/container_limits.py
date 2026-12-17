"""ORCH-19: Static compose memory/CPU limit gate, single-config-loader helpers, and non-LTS Java inventory."""
from __future__ import annotations

import pathlib
import re
import yaml


class _ComposeLoader(yaml.SafeLoader):
    pass


def _compose_tag(loader, suffix, node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    return loader.construct_mapping(node)


_ComposeLoader.add_multi_constructor("!", _compose_tag)


def load_compose(path: str | pathlib.Path) -> dict:
    p = pathlib.Path(path)
    return yaml.load(p.read_text(encoding="utf-8"), Loader=_ComposeLoader) or {}


def _resolve_default(val):
    if isinstance(val, str):
        m = re.match(r"^\$\{[A-Za-z0-9_]+:-([^}]+)\}$", val.strip())
        if m:
            return m.group(1)
    return val


def _service_mem(svc: dict):
    raw = svc.get("mem_limit") or (svc.get("deploy") or {}).get("resources", {}).get("limits", {}).get("memory")
    return _resolve_default(raw)


def _service_cpu(svc: dict):
    val = svc.get("cpus")
    if val is None:
        val = (svc.get("deploy") or {}).get("resources", {}).get("limits", {}).get("cpus")
    return _resolve_default(val)


def check_compose_file(path: str | pathlib.Path) -> dict:
    doc = load_compose(path)
    services = doc.get("services") or {}
    violations: list[str] = []
    checked: list[str] = []
    for name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        checked.append(name)
        if not _service_mem(svc):
            violations.append(f"{name}: missing memory limit (mem_limit)")
        cpu = _service_cpu(svc)
        if cpu is None or float(cpu) <= 0:
            violations.append(f"{name}: missing or non-positive cpu limit (cpus)")
    return {"ok": len(violations) == 0, "checked": checked, "violations": violations}


def check_ci_runners(
    path: str | pathlib.Path,
    *,
    max_cpus: float = 4.0,
    always_on: list[str] | None = None,
) -> dict:
    base = check_compose_file(path)
    doc = load_compose(path)
    services = doc.get("services") or {}
    violations = list(base["violations"])
    names = always_on or [
        k for k, v in services.items()
        if isinstance(v, dict) and str(v.get("restart", "")).lower() != "no" and not v.get("profiles")
    ]
    total_cpus = 0.0
    for name in names:
        svc = services.get(name)
        if not isinstance(svc, dict):
            violations.append(f"{name}: missing runner service")
            continue
        cpu = _service_cpu(svc)
        if cpu is not None:
            total_cpus += float(cpu)
    total_cpus = round(total_cpus, 4)
    if total_cpus > float(max_cpus):
        violations.append(f"always-on runner CPU sum {total_cpus} exceeds cap {max_cpus}")
    return {"ok": len(violations) == 0, "total_cpus": total_cpus, "always_on": list(names), "violations": violations}


def find_non_lts_java_images(paths: list[str | pathlib.Path]) -> list[dict]:
    """Report non-Java-25-LTS eclipse-temurin images without mutating them."""
    findings: list[dict] = []
    pat = re.compile(r"eclipse-temurin:(\d+)")
    for fp in paths:
        p = pathlib.Path(fp)
        if not p.exists():
            continue
        doc = load_compose(p)
        for name, svc in (doc.get("services") or {}).items():
            if not isinstance(svc, dict):
                continue
            img = str(svc.get("image") or "")
            m = pat.search(img)
            if m and m.group(1) != "25":
                findings.append({"file": str(p), "service": name, "image": img, "java_major": int(m.group(1))})
    return findings
