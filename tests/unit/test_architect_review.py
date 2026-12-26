"""Unit tests for PLT-174 / UC-PLT-68: Automated Gate B Architect Review."""

from __future__ import annotations

from pathlib import Path
from unittest import TestCase

from orchestrator.architect_review import run_architect_review

HEAD = "a" * 40


class _FakeGH:
    def __init__(self, reviews=None) -> None:
        self.reviews = list(reviews or [])
        self.posted = []

    def list_reviews(self, repo: str, pr: int):
        return list(self.reviews)

    def post_review(self, repo: str, pr: int, head_sha: str, event: str, body: str):
        self.posted.append({"head_sha": head_sha, "event": event, "body": body})
        return {"id": 1}


class TestArchitectReviewEdgeCases(TestCase):
    def test_missing_golden_principles_fails_closed(self) -> None:
        cfg = {
            "gate_b": {
                "golden_principles_dir": "/nonexistent/golden-principles-dir",
                "roles": {
                    "architect_reviewer": {"provider": "prov-a", "model": "rev-2", "effort": "high"},
                },
            }
        }
        called = []
        res = run_architect_review(
            repo="COPUR/chief-orchestrator",
            pr=54,
            head_sha=HEAD,
            diff="+x",
            config=cfg,
            model_runner=lambda r, p: (called.append(1) or "VERDICT: APPROVE"),
            github=_FakeGH(),
            author_run={"provider": "prov-a", "model": "auth-1"},
        )
        self.assertFalse(res["gate_ok"])
        self.assertEqual(res["reason"], "golden_principles_unavailable")
        self.assertEqual(called, [])

    def test_missing_reviewer_role_config_and_existing_request_changes_reused(self) -> None:
        res_missing = run_architect_review(
            repo="COPUR/chief-orchestrator",
            pr=54,
            head_sha=HEAD,
            diff="+x",
            config={"gate_b": {"roles": {}}},
            model_runner=lambda r, p: "VERDICT: APPROVE",
            github=_FakeGH(),
            author_run={"provider": "p", "model": "m"},
        )
        self.assertFalse(res_missing["gate_ok"])
        self.assertEqual(res_missing["reason"], "missing_reviewer_role_config")

        gh = _FakeGH(reviews=[{"commit": HEAD, "body": "[technology-architect] VERDICT: REQUEST_CHANGES on head " + HEAD[:7]}])
        res_reused = run_architect_review(
            repo="COPUR/chief-orchestrator",
            pr=54,
            head_sha=HEAD,
            diff="+x",
            config={"gate_b": {"roles": {"architect_reviewer": {"provider": "p", "model": "rev-2", "effort": "high"}}}},
            model_runner=lambda r, p: "VERDICT: APPROVE",
            github=gh,
            author_run={"provider": "p", "model": "auth-1"},
        )
        self.assertFalse(res_reused["gate_ok"])
        self.assertTrue(res_reused["reused"])
        self.assertEqual(gh.posted, [])

    def test_plt_policy_yaml_exists(self) -> None:
        p = Path(__file__).resolve().parents[2] / "policy" / "plt.yaml"
        self.assertTrue(p.is_file())
        self.assertIn("85.0", p.read_text(encoding="utf-8"))


def test_review_pull_request_uses_github_and_provider_runner(tmp_path, monkeypatch):
    import json
    import subprocess
    from orchestrator import architect_review as ar

    gp = tmp_path / "golden"
    gp.mkdir()
    (gp / "01-rules.md").write_text("RULE-TEST-01 BLOCKER test-rule-content\n", encoding="utf-8")

    cfg = {
        "gate_b": {
            "golden_principles_dir": str(gp),
            "roles": {
                "author_chief": {"provider": "prov-a", "model": "author-m1"},
                "architect_reviewer": {"provider": "prov-a", "model": "review-m2", "effort": "high"},
            },
            "providers": {
                "prov-a": {"command": ["echo-prov", "--model", "{model}", "--effort", "{effort}"], "timeout_s": 10},
            },
        },
        "vm_github": {"token_helper": str(tmp_path / "no-helper")},
    }

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("input")))
        if cmd[0] == "echo-prov":
            return subprocess.CompletedProcess(cmd, 0, stdout="VERDICT: APPROVE\nNo findings.\n", stderr="")
        if cmd[:2] == ["gh", "api"] and "reviews" not in cmd[-1] and "-X" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"head": {"sha": "d" * 40}}), stderr="")
        if cmd[:2] == ["gh", "pr"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="+hello\n", stderr="")
        if cmd[:2] == ["gh", "api"] and "-X" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if cmd[:3] == ["gh", "api", "-X"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"id": 99}', stderr="")
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = ar.review_pull_request("COPUR/example", 7, config=cfg)
    assert res["gate_ok"] is True
    assert res["verdict"] == "APPROVE"
    assert any("test-rule-content" in (inp or "") for _, inp in calls)


def test_build_model_runner_errors_on_unknown_provider_or_nonzero(monkeypatch):
    import pytest
    import subprocess
    from orchestrator import architect_review as ar

    runner = ar._build_model_runner({"providers": {"p1": {"command": ["bad-cmd"], "timeout_s": 5}}})
    with pytest.raises(ValueError):
        runner({"provider": "missing", "model": "m"}, "hi")

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="boom"))
    with pytest.raises(RuntimeError):
        runner({"provider": "p1", "model": "m"}, "hi")


def test_architect_review_activity_registered_and_callable(monkeypatch):
    from orchestrator import activities as A, worker as W

    assert A.architect_review in W.ACTS
    assert A.architect_review in A.LIVE_ACTIVITIES
    called = []

    def fake_review(repo, pr, *, config=None, author_run=None):
        called.append((repo, pr, author_run))
        return {"gate_ok": True, "verdict": "APPROVE"}

    monkeypatch.setattr(A._architect_review, "review_pull_request", fake_review)
    res = A.architect_review("PLT", "COPUR/chief-orchestrator", 58, {"provider": "prov-a", "model": "author-m1"})
    assert res["gate_ok"] is True
    assert called == [("COPUR/chief-orchestrator", 58, {"provider": "prov-a", "model": "author-m1"})]
