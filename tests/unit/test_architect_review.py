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
