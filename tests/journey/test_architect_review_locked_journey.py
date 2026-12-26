"""Locked journey (EL-137): automated architect review step inside the Gate B task.

The owner delegated Gate B to the orchestrator, so the architect verdict on the
exact head must be produced automatically by a reviewing model that is not the
authoring chief's run. The step is provider-agnostic (role-based model config),
reviews against the golden principles and the BIAN/Spring rules, posts a GitHub
review through the GitHub App, and an open BLOCKER finding keeps the gate red.
"""
import importlib
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HEAD = "a" * 40
OLD = "b" * 40

CONFIG = {
    "gate_b": {
        "roles": {
            "author_chief": {"provider": "prov-a", "model": "author-model-1", "effort": "high"},
            "architect_reviewer": {"provider": "prov-a", "model": "review-model-2", "effort": "high"},
        },
        "providers": {
            "prov-a": {"command": ["fake-provider", "--model", "{model}", "--effort", "{effort}"], "timeout_s": 30},
        },
    }
}


def _mod():
    try:
        return importlib.import_module("orchestrator.architect_review")
    except ImportError as exc:  # pragma: no cover
        pytest.fail(f"automated architect review step is missing: {exc}")


class FakeModel:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def __call__(self, role_cfg, prompt):
        self.calls.append({"role_cfg": dict(role_cfg), "prompt": prompt})
        return self.reply


class FakeGitHub:
    def __init__(self, reviews=None):
        self.reviews = list(reviews or [])
        self.posted = []

    def list_reviews(self, repo, pr):
        return list(self.reviews)

    def post_review(self, repo, pr, head_sha, event, body):
        self.posted.append({"repo": repo, "pr": pr, "head_sha": head_sha, "event": event, "body": body})
        self.reviews.append({"body": body, "commit": head_sha, "state": event, "author": "app"})
        return {"id": len(self.posted)}


def _run(mod, model, gh, config=CONFIG, head=HEAD):
    return mod.run_architect_review(
        repo="COPUR/example",
        pr=1,
        head_sha=head,
        diff="diff --git a/x.py b/x.py\n+print('x')\n",
        config=config,
        model_runner=model,
        github=gh,
        author_run={"role": "author_chief", "provider": "prov-a", "model": "author-model-1"},
    )


def test_locked_clean_review_posts_approve_on_exact_head_and_gate_is_green():
    mod = _mod()
    model = FakeModel("VERDICT: APPROVE\nNo findings.\n")
    gh = FakeGitHub()
    res = _run(mod, model, gh)
    assert len(model.calls) == 1
    assert model.calls[0]["role_cfg"].get("model") == "review-model-2", "review must use the architect_reviewer role config"
    assert len(gh.posted) == 1
    p = gh.posted[0]
    assert p["head_sha"] == HEAD
    assert p["event"] in {"APPROVE", "COMMENT"}, p["event"]  # the App authored the PR, so GitHub refuses APPROVE; verdict lives in the body
    assert re.search(r"\[(cicd-devsecops|business|data|application|technology)[-\w]*\]\**\s*\**\s*VERDICT:\s*\**\s*APPROVE", p["body"]), p["body"]
    assert HEAD[:7] in p["body"], "review body must name the reviewed head"
    assert res["gate_ok"] is True


def test_locked_review_prompt_covers_golden_principles_and_bian_spring_rules():
    mod = _mod()
    model = FakeModel("VERDICT: APPROVE\n")
    _run(mod, model, FakeGitHub())
    prompt = model.calls[0]["prompt"]
    assert "RULE-" in prompt, "prompt must carry the golden principles RULE codes"
    assert re.search(r"BLOCKER", prompt)
    assert "BIAN" in prompt
    assert re.search(r"Spring|@Transactional", prompt)


def test_locked_blocker_finding_requests_changes_and_keeps_gate_red():
    mod = _mod()
    model = FakeModel("VERDICT: APPROVE\n- [BLOCKER][RULE-TX-01] synchronous call inside an open transaction\n")
    gh = FakeGitHub()
    res = _run(mod, model, gh)
    assert len(gh.posted) == 1
    p = gh.posted[0]
    assert p["event"] in {"REQUEST_CHANGES", "COMMENT"}, "an open BLOCKER finding must not be approved"
    assert re.search(r"VERDICT:\s*\**\s*REQUEST_CHANGES", p["body"]), p["body"]
    assert "[BLOCKER][RULE-TX-01]" in p["body"]
    assert res["gate_ok"] is False


def test_locked_request_changes_verdict_keeps_gate_red():
    mod = _mod()
    model = FakeModel("VERDICT: REQUEST_CHANGES\n- [CRITICAL][RULE-SEC-02] secret in log\n")
    gh = FakeGitHub()
    res = _run(mod, model, gh)
    assert gh.posted[0]["event"] in {"REQUEST_CHANGES", "COMMENT"}
    assert re.search(r"VERDICT:\s*\**\s*REQUEST_CHANGES", gh.posted[0]["body"])
    assert res["gate_ok"] is False


def test_locked_reviewer_model_must_differ_from_authoring_chief_run():
    mod = _mod()
    same = {"gate_b": {"roles": {
        "author_chief": {"provider": "prov-a", "model": "author-model-1", "effort": "high"},
        "architect_reviewer": {"provider": "prov-a", "model": "author-model-1", "effort": "high"},
    }, "providers": CONFIG["gate_b"]["providers"]}}
    model = FakeModel("VERDICT: APPROVE\n")
    gh = FakeGitHub()
    res = _run(mod, model, gh, config=same)
    assert model.calls == [], "reviewer must not run on the authoring chief's model"
    assert not any(re.search(r"VERDICT:\s*\**\s*APPROVE", p["body"]) for p in gh.posted)
    assert res["gate_ok"] is False


def test_locked_existing_verdict_on_same_head_is_not_posted_twice():
    mod = _mod()
    gh = FakeGitHub(reviews=[{"body": "[technology-architect] VERDICT: APPROVE on head " + HEAD[:7], "commit": HEAD, "state": "COMMENTED", "author": "app"}])
    model = FakeModel("VERDICT: APPROVE\n")
    res = _run(mod, model, gh)
    assert gh.posted == []
    assert res["gate_ok"] is True


def test_locked_verdict_on_older_head_does_not_count():
    mod = _mod()
    gh = FakeGitHub(reviews=[{"body": "[technology-architect] VERDICT: APPROVE on head " + OLD[:7], "commit": OLD, "state": "COMMENTED", "author": "app"}])
    model = FakeModel("VERDICT: APPROVE\n")
    _run(mod, model, gh)
    assert len(gh.posted) == 1 and gh.posted[0]["head_sha"] == HEAD


def test_locked_unparsable_model_reply_never_approves():
    mod = _mod()
    model = FakeModel("looks fine to me")
    gh = FakeGitHub()
    res = _run(mod, model, gh)
    assert not any(re.search(r"VERDICT:\s*\**\s*APPROVE", p["body"]) for p in gh.posted)
    assert res["gate_ok"] is False


def test_locked_review_step_is_provider_agnostic_and_wired_into_gate_b():
    mod = _mod()
    src = Path(mod.__file__).read_text(encoding="utf-8")
    assert not re.search(r"gemini|claude|gpt-|agy\b", src, re.I), "no hard-coded provider or model names"
    gate_b = REPO / "src" / "orchestrator" / "gate_b.py"
    workflows = REPO / "src" / "orchestrator" / "workflows.py"
    wired = any(p.exists() and "architect_review" in p.read_text(encoding="utf-8") for p in (gate_b, workflows))
    assert wired, "the architect review step must run inside the Gate B task"
    assert "gh-app" in src or "token_helper" in src or "app" in src.lower(), "reviews are posted through the GitHub App"
