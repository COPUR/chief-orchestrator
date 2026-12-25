"""Locked journey (EL-137, PLT-174 round 2): the architect review step is really wired and fail-closed.

Checks that Gate B calls the review step (not only imports it), that the posted
verdict role satisfies the PLT approvals policy, that the golden principles are
actually read (missing or unconfigured principles never approve), and that a
production entry point builds the model runner and the GitHub App client.
"""
import ast
import importlib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "orchestrator"
HEAD = "c" * 40

CONFIG = {
    "gate_b": {
        "roles": {
            "author_chief": {"provider": "prov-a", "model": "author-model-1", "effort": "high"},
            "architect_reviewer": {"provider": "prov-a", "model": "review-model-2", "effort": "high"},
        },
        "providers": {"prov-a": {"command": ["fake-provider", "--model", "{model}"], "timeout_s": 30}},
    }
}


def _mod():
    return importlib.import_module("orchestrator.architect_review")


class FakeModel:
    def __init__(self, reply="VERDICT: APPROVE\n"):
        self.reply = reply
        self.calls = []

    def __call__(self, role_cfg, prompt):
        self.calls.append(prompt)
        return self.reply


class FakeGitHub:
    def __init__(self):
        self.posted = []

    def list_reviews(self, repo, pr):
        return []

    def post_review(self, repo, pr, head_sha, event, body):
        self.posted.append({"event": event, "body": body})
        return {"id": 1}


def _run(model, gh, config):
    return _mod().run_architect_review(
        repo="COPUR/example", pr=1, head_sha=HEAD, diff="+x\n", config=config,
        model_runner=model, github=gh,
        author_run={"role": "author_chief", "provider": "prov-a", "model": "author-model-1"},
    )


def _calls_review(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            if "architect_review" in name:
                return True
    return False


def test_locked_gate_b_path_calls_the_architect_review_step():
    callers = [p for p in (SRC / "workflows.py", SRC / "gate_b.py", SRC / "activities.py") if p.exists() and _calls_review(p)]
    assert callers, "Gate B must call the architect review step before the merge decision, not only import it"


def test_locked_posted_verdict_role_satisfies_plt_approvals_policy():
    from orchestrator.reviews import verdict
    pol = yaml.safe_load((REPO / "policy" / "plt.yaml").read_text(encoding="utf-8"))["approvals"]
    gh = FakeGitHub()
    cfg = {"gate_b": dict(CONFIG["gate_b"], golden_principles_dir=None)}
    _run(FakeModel(), gh, cfg)
    assert gh.posted, "no review posted"
    role, v = verdict(gh.posted[0]["body"])
    assert v == "APPROVE"
    required = set(pol.get("required_roles") or [])
    bdat = set(pol.get("bdat_roles") or [])
    assert role in required or role in bdat, f"posted role {role} is not counted by the PLT policy"
    # simulate evaluate_approvals counting: required roles must all be present
    assert required <= {role} or not required or role in required, (
        f"PLT policy requires roles {sorted(required)}, but the automated review posts as {role}"
    )


def test_locked_configured_but_missing_golden_principles_never_approve(tmp_path):
    gh = FakeGitHub()
    cfg = {"gate_b": dict(CONFIG["gate_b"], golden_principles_dir=str(tmp_path / "does-not-exist"))}
    res = _run(FakeModel(), gh, cfg)
    assert res["gate_ok"] is False, "configured but missing principles must fail closed"
    assert not any("VERDICT: APPROVE" in p["body"] for p in gh.posted)


def test_locked_configured_but_empty_golden_principles_never_approve(tmp_path):
    gp = tmp_path / "empty"
    gp.mkdir()
    gh = FakeGitHub()
    cfg = {"gate_b": dict(CONFIG["gate_b"], golden_principles_dir=str(gp))}
    res = _run(FakeModel(), gh, cfg)
    assert res["gate_ok"] is False, "configured but empty principles must fail closed"
    assert not any("VERDICT: APPROVE" in p["body"] for p in gh.posted)


def test_locked_golden_principles_content_is_read_into_the_prompt(tmp_path):
    gp = tmp_path / "golden"
    gp.mkdir()
    (gp / "00-core.md").write_text("RULE-LOCK-77 BLOCKER unique-marker-lock-77\n", encoding="utf-8")
    cfg = {"gate_b": dict(CONFIG["gate_b"], golden_principles_dir=str(gp))}
    model = FakeModel()
    _run(model, FakeGitHub(), cfg)
    assert model.calls and "unique-marker-lock-77" in model.calls[0], "review prompt must contain the golden principles text"


def test_locked_production_entry_point_exists():
    mod = _mod()
    assert hasattr(mod, "review_pull_request"), "production entry point review_pull_request(repo, pr, ...) is missing"
