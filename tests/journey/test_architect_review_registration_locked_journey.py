"""Locked journey (EL-137, PLT-174 round 3): the architect review activity is registered and reachable.

The review activity must be registered on the orchestrator worker, and the live
CardWorkflow merge path must be able to run the review step (the dry flag stays
True there, so a condition requiring "not dry" never runs it).
"""
import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "orchestrator"


def _registered_activity_names() -> set:
    names = set()
    for fname in ("worker.py", "workerboot.py"):
        p = SRC / fname
        if not p.exists():
            continue
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.Name):
                names.add(node.id)
    acts = SRC / "activities.py"
    tree = ast.parse(acts.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "LIVE_ACTIVITIES" for t in node.targets):
            for sub in ast.walk(node.value):
                if isinstance(sub, ast.Name):
                    names.add(sub.id)
    return names


def test_locked_architect_review_activity_is_registered_on_worker():
    assert "architect_review" in _registered_activity_names(), "architect_review activity is not registered on the worker"


def _card_workflow_review_conditions():
    tree = ast.parse((SRC / "workflows.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "CardWorkflow")
    conds = []
    for node in ast.walk(cls):
        if isinstance(node, ast.If):
            calls = [c for c in ast.walk(node) if isinstance(c, ast.Call)]
            hit = False
            for c in calls:
                f = c.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if "architect_review" in name:
                    hit = True
            if hit:
                conds.append(node.test)
    return conds


def test_locked_live_card_workflow_can_reach_architect_review():
    conds = _card_workflow_review_conditions()
    assert conds, "CardWorkflow never calls the architect review step"
    for test in conds:
        for sub in ast.walk(test):
            if isinstance(sub, ast.UnaryOp) and isinstance(sub.op, ast.Not) and getattr(sub.operand, "id", "") == "dry":
                raise AssertionError("CardWorkflow guards the architect review with 'not dry', but dry stays True on the live path")
            if isinstance(sub, ast.Compare) and getattr(sub.left, "id", "") == "dry":
                raise AssertionError("CardWorkflow guards the architect review on dry, but dry stays True on the live path")
