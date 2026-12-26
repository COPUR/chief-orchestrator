"""Temporal workflow versioning inventory, AST command-sequence diff guard, and patch retirement check.

Trace: UC-PLT-96 / PLT-FS-47 / PLT-F141 (PLT-212, epic PLT-204).
"""

from __future__ import annotations

import ast
import hashlib
import json
import pathlib
from typing import Any, Callable, Mapping

COMMAND_CALL_NAMES = frozenset(
    {
        "execute_activity",
        "execute_child_workflow",
        "sleep",
        "wait_condition",
        "continue_as_new",
        "start_child_workflow",
        "act",
    }
)


def _is_workflow_defn(node: ast.ClassDef) -> bool:
    for dec in node.decorator_list:
        if isinstance(dec, ast.Attribute) and dec.attr == "defn":
            return True
        if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == "defn":
            return True
    return False


def _extract_workflow_info(node: ast.ClassDef, module: str) -> dict[str, Any]:
    active_patches: list[str] = []
    deprecated_patches: list[str] = []
    commands: list[str] = []

    for sub in ast.walk(node):
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in sub.decorator_list:
                if isinstance(dec, ast.Attribute) and dec.attr in ("signal", "update", "query"):
                    commands.append(f"handler:{dec.attr}:{sub.name}")
        elif isinstance(sub, ast.Call):
            fn = sub.func
            attr = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
            if attr == "patched" and sub.args and isinstance(sub.args[0], ast.Constant) and isinstance(sub.args[0].value, str):
                if sub.args[0].value not in active_patches:
                    active_patches.append(sub.args[0].value)
            elif attr == "deprecate_patch" and sub.args and isinstance(sub.args[0], ast.Constant) and isinstance(sub.args[0].value, str):
                if sub.args[0].value not in deprecated_patches:
                    deprecated_patches.append(sub.args[0].value)
            elif attr in COMMAND_CALL_NAMES:
                first_arg = ""
                if sub.args and isinstance(sub.args[0], ast.Constant):
                    first_arg = str(sub.args[0].value)
                elif sub.args and isinstance(sub.args[0], ast.Attribute):
                    first_arg = sub.args[0].attr
                elif sub.args and isinstance(sub.args[0], ast.Name):
                    first_arg = sub.args[0].id
                commands.append(f"cmd:{attr}:{first_arg}")

    fp = hashlib.sha256("\n".join(commands).encode("utf-8")).hexdigest()[:16]
    return {
        "name": node.name,
        "module": module,
        "task_queue": "per-family-registry",
        "active_patches": sorted(active_patches),
        "deprecated_patches": sorted(deprecated_patches),
        "command_fingerprint": fp,
    }


def scan_workflows_in_source(source: str, module: str = "<memory>") -> list[dict[str, Any]]:
    """Extract all @workflow.defn classes, patch IDs, and normalized command fingerprints from Python source."""
    tree = ast.parse(source)
    out: list[dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and _is_workflow_defn(node):
            out.append(_extract_workflow_info(node, module))
    return out


def build_repository_inventory(src_dir: str | pathlib.Path) -> list[dict[str, Any]]:
    """Scan all Python files under src_dir and return sorted workflow inventory entries."""
    root = pathlib.Path(src_dir)
    entries: list[dict[str, Any]] = []
    for py_file in sorted(root.rglob("*.py")):
        rel = py_file.relative_to(root).as_posix()
        entries.extend(scan_workflows_in_source(py_file.read_text(encoding="utf-8"), module=rel))
    entries.sort(key=lambda e: (e["module"], e["name"]))
    return entries


def verify_repository_inventory(
    src_dir: str | pathlib.Path,
    inventory_path: str | pathlib.Path,
) -> dict[str, Any]:
    """Verify the committed workflow-versioning-inventory.json matches the live codebase."""
    inv_file = pathlib.Path(inventory_path)
    if not inv_file.is_file():
        return {"ok": False, "workflows": [], "errors": ["missing inventory file"]}
    committed = json.loads(inv_file.read_text(encoding="utf-8"))
    actual = build_repository_inventory(src_dir)
    committed_by_name = {w["name"]: w for w in committed.get("workflows", [])}
    errors: list[str] = []
    for w in actual:
        c = committed_by_name.get(w["name"])
        if c is None:
            errors.append(f"workflow {w['name']} missing from inventory")
            continue
        if c.get("active_patches") != w["active_patches"]:
            errors.append(f"workflow {w['name']} active_patches mismatch")
        if c.get("command_fingerprint") != w["command_fingerprint"]:
            errors.append(f"workflow {w['name']} command_fingerprint mismatch")
    return {"ok": not errors, "workflows": actual, "errors": errors}


def check_workflow_diff(
    base_src: str,
    head_src: str,
    *,
    inventory_patches: Mapping[str, list[str]],
) -> dict[str, Any]:
    """Fail closed if a workflow's command fingerprint changed without a new workflow.patched ID in code and inventory."""
    base_map = {w["name"]: w for w in scan_workflows_in_source(base_src)}
    head_map = {w["name"]: w for w in scan_workflows_in_source(head_src)}
    violations: list[str] = []

    for name, head_wf in head_map.items():
        base_wf = base_map.get(name)
        if base_wf is None:
            continue
        if head_wf["command_fingerprint"] == base_wf["command_fingerprint"]:
            continue
        new_patches = set(head_wf["active_patches"]) - set(base_wf["active_patches"])
        inv_set = set(inventory_patches.get(name, []))
        if not new_patches or not (new_patches & inv_set):
            violations.append(
                f"{name}: command sequence changed without a new workflow.patched ID recorded in inventory"
            )
    return {"ok": not violations, "violations": violations}


def evaluate_patch_retirement(
    *,
    patch_id: str,
    stage: str,
    namespace: str,
    open_execution_count_fn: Callable[[str, str], int],
) -> dict[str, Any]:
    """Gate patch deprecation or branch deletion on zero open pre-deprecation executions."""
    if stage not in ("deprecate", "delete"):
        return {"ok": False, "patch_id": patch_id, "reason": f"invalid retirement stage: {stage}"}
    open_count = int(open_execution_count_fn(namespace, patch_id))
    if open_count > 0:
        return {
            "ok": False,
            "patch_id": patch_id,
            "namespace": namespace,
            "open_executions": open_count,
            "reason": f"{open_count} open execution(s) remain in {namespace} for patch {patch_id}",
        }
    return {
        "ok": True,
        "patch_id": patch_id,
        "namespace": namespace,
        "open_executions": 0,
        "reason": "zero_open_executions",
    }
