"""PLT-751 (UC-PLT-751): Temporal workflow versioning inventory and AST determinism diff guard.

Scans Python source trees for `@workflow.defn` classes, builds a deterministic versioning inventory,
and compares base vs head workflow ASTs to flag unversioned signature breaks, unpatched command
sequence changes, and nondeterministic calls inside workflow methods.
"""
from __future__ import annotations

import ast
import pathlib
from typing import Any

_NONDETERMINISTIC_CALLS = frozenset(
    {
        "time.time",
        "time.sleep",
        "time.monotonic",
        "datetime.now",
        "datetime.utcnow",
        "random.random",
        "random.randint",
        "uuid.uuid4",
    }
)


def _attr_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _attr_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _has_decorator(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef, suffix: str) -> bool:
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = _attr_name(target)
        if name == suffix or name.endswith("." + suffix):
            return True
    return False


def _extract_workflows(source: str) -> dict[str, dict[str, Any]]:
    tree = ast.parse(source)
    out: dict[str, dict[str, Any]] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or not _has_decorator(node, "workflow.defn"):
            continue
        methods: dict[str, dict[str, Any]] = {}
        patches: set[str] = set()
        nondet: list[tuple[str, str]] = []
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            kind = "method"
            if _has_decorator(item, "workflow.run"):
                kind = "run"
            elif _has_decorator(item, "workflow.signal"):
                kind = "signal"
            elif _has_decorator(item, "workflow.query"):
                kind = "query"
            elif _has_decorator(item, "workflow.update"):
                kind = "update"
            arg_names = [a.arg for a in item.args.args]
            kwonly = [a.arg for a in item.args.kwonlyargs]
            body_dump = ast.dump(ast.Module(body=item.body, type_ignores=[]), include_attributes=False)
            method_patches: list[str] = []
            for sub in ast.walk(item):
                if isinstance(sub, ast.Call):
                    cname = _attr_name(sub.func)
                    if cname in ("workflow.patched", "workflow.deprecate_patch"):
                        if sub.args and isinstance(sub.args[0], ast.Constant) and isinstance(sub.args[0].value, str):
                            method_patches.append(sub.args[0].value)
                            patches.add(sub.args[0].value)
                    elif any(cname == bad or cname.endswith("." + bad) for bad in _NONDETERMINISTIC_CALLS):
                        nondet.append((item.name, cname))
            methods[item.name] = {
                "kind": kind,
                "args": arg_names,
                "kwonly": kwonly,
                "body_dump": body_dump,
                "patches": sorted(set(method_patches)),
            }
        out[node.name] = {
            "workflow": node.name,
            "methods": methods,
            "patches": sorted(patches),
            "nondet": nondet,
        }
    return out


def build_workflow_inventory(src_root: str | pathlib.Path) -> dict[str, Any]:
    """Scan all Python files under src_root and return the Temporal workflow versioning inventory."""
    root = pathlib.Path(src_root)
    entries: list[dict[str, Any]] = []
    for py in sorted(root.rglob("*.py")):
        try:
            wfs = _extract_workflows(py.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        rel = str(py.relative_to(root))
        for name, info in sorted(wfs.items()):
            run_methods = [m for m, meta in info["methods"].items() if meta["kind"] == "run"]
            entries.append(
                {
                    "workflow": name,
                    "file": rel,
                    "run_methods": run_methods,
                    "patches": info["patches"],
                }
            )
    return {"count": len(entries), "workflows": entries}


def check_workflow_diff(file_path: str, base_source: str, head_source: str) -> dict[str, Any]:
    """Compare base vs head Python source and flag unversioned workflow replay breaks and nondeterminism."""
    base_wfs = _extract_workflows(base_source) if base_source.strip() else {}
    head_wfs = _extract_workflows(head_source) if head_source.strip() else {}
    violations: list[dict[str, str]] = []

    for wf_name, h_info in sorted(head_wfs.items()):
        for m_name, call_name in h_info["nondet"]:
            violations.append(
                {
                    "file": file_path,
                    "symbol": f"{wf_name}.{m_name}",
                    "code": "nondeterministic_workflow_call",
                    "detail": f"nondeterministic call {call_name} inside workflow method",
                }
            )
        b_info = base_wfs.get(wf_name)
        if b_info is None:
            continue
        for m_name, h_meta in sorted(h_info["methods"].items()):
            b_meta = b_info["methods"].get(m_name)
            if b_meta is None:
                continue
            if h_meta["kind"] in ("run", "signal", "update"):
                if h_meta["args"] != b_meta["args"] or h_meta["kwonly"] != b_meta["kwonly"]:
                    violations.append(
                        {
                            "file": file_path,
                            "symbol": f"{wf_name}.{m_name}",
                            "code": "unversioned_signature_change",
                            "detail": f"signature changed from {b_meta['args']} to {h_meta['args']} without versioning",
                        }
                    )
                    continue
                if h_meta["body_dump"] != b_meta["body_dump"]:
                    new_patches = set(h_meta["patches"]) - set(b_meta["patches"])
                    if not new_patches:
                        violations.append(
                            {
                                "file": file_path,
                                "symbol": f"{wf_name}.{m_name}",
                                "code": "unpatched_workflow_change",
                                "detail": "workflow command sequence modified without a new workflow.patched(...) guard",
                            }
                        )

    return {"ok": len(violations) == 0, "file": file_path, "violations": violations}
