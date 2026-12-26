"""Provider-agnostic automated architect review producer for Gate B (PLT-174 / UC-PLT-68).

Reviews a PR diff against golden principles (RULE-*, BLOCKER/CRITICAL/STANDARD) and
BIAN/Spring transaction rules, enforcing separation of duties from the authoring chief
and posting verdicts through the GitHub App (COMMENT event for App-authored PRs).
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
from typing import Any, Callable

from . import config as _config

_VERDICT_RE = re.compile(r"VERDICT:\s*\**\s*(APPROVE|REQUEST_CHANGES)\b", re.I)
_FINDING_RE = re.compile(r"\[(BLOCKER|CRITICAL|STANDARD)\]\[(RULE-[A-Z0-9]+-[0-9]+)\][^\n]*")
_HEAD_APPROVE_RE = re.compile(
    r"\[(cicd-devsecops|business|data|application|technology)[-\w]*\]\**\s*\**\s*VERDICT:\s*\**\s*APPROVE\b",
    re.I,
)
_HEAD_CHANGES_RE = re.compile(
    r"\[(cicd-devsecops|business|data|application|technology)[-\w]*\]\**\s*\**\s*VERDICT:\s*\**\s*REQUEST_CHANGES\b",
    re.I,
)


def _existing_verdict_on_head(reviews: list[dict[str, Any]], head_sha: str) -> str | None:
    """Return existing architect verdict on exact head_sha ('APPROVE' | 'REQUEST_CHANGES') or None."""
    for rev in reversed(reviews):
        commit = str(rev.get("commit") or rev.get("commit_id") or "")
        if commit != head_sha:
            continue
        body = str(rev.get("body") or "")
        if _HEAD_APPROVE_RE.search(body):
            return "APPROVE"
        if _HEAD_CHANGES_RE.search(body):
            return "REQUEST_CHANGES"
    return None


def _build_review_prompt(repo: str, pr: int, head_sha: str, diff: str, golden_summary: str) -> str:
    return (
        f"Role: architect_reviewer. Review {repo} PR #{pr} at head {head_sha[:7]}.\n"
        "Check against Golden Principles (RULE-* codes, BLOCKER / CRITICAL / STANDARD severity) "
        "and BIAN / Spring @Transactional rules (no sync REST/gRPC inside open transactions, "
        "READ_COMMITTED + optimistic/pessimistic locking, REQUIRES_NEW audit, Outbox + Saga).\n"
        f"{golden_summary}\n"
        "Reply with 'VERDICT: APPROVE' or 'VERDICT: REQUEST_CHANGES' and list any findings as "
        "'[SEVERITY][RULE-ID] message'.\n\n"
        f"DIFF:\n{diff}"
    )


def _load_golden_principles_summary(gate_b_cfg: dict[str, Any]) -> tuple[bool, str]:
    gp_dir = gate_b_cfg.get("golden_principles_dir")
    if gp_dir is None or gp_dir == "":
        return True, "Golden Principles: RULE-GOV-03, RULE-DB-01, RULE-DB-03, RULE-SEC-01, RULE-GATE-01..04."
    p = pathlib.Path(str(gp_dir))
    if not p.is_dir():
        return False, ""
    chunks: list[str] = []
    for f in sorted(p.rglob("*.md")):
        if f.is_file():
            txt = f.read_text(encoding="utf-8").strip()
            if txt:
                chunks.append(txt)
    if not chunks:
        return False, ""
    return True, "Golden Principles:\n" + "\n\n".join(chunks)


def _build_model_runner(gate_b_cfg: dict[str, Any]) -> Callable[[dict[str, Any], str], str]:
    """Build a provider-agnostic subprocess model runner from gate_b.providers config."""
    providers = gate_b_cfg.get("providers") or {}

    def _run_model(role_cfg: dict[str, Any], prompt: str) -> str:
        prov_name = str(role_cfg.get("provider") or "")
        prov = providers.get(prov_name)
        if not isinstance(prov, dict) or not prov.get("command"):
            raise ValueError(f"unknown or unconfigured provider: {prov_name}")
        model = str(role_cfg.get("model") or "")
        effort = str(role_cfg.get("effort") or "high")
        cmd = [str(part).format(model=model, effort=effort) for part in prov["command"]]
        timeout_s = int(prov.get("timeout_s") or 120)
        res = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=timeout_s)
        if res.returncode != 0:
            raise RuntimeError(f"provider {prov_name} failed ({res.returncode}): {res.stderr[:200]}")
        return res.stdout

    return _run_model


class _GitHubAppClient:
    """GitHub App client using the configured token helper (read diff/reviews, post COMMENT review)."""

    def __init__(self, token_helper: str = "/opt/agent-host/bin/gh-app-token.sh") -> None:
        self._token_helper = token_helper

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        if pathlib.Path(self._token_helper).exists():
            res = subprocess.run([self._token_helper], text=True, capture_output=True, timeout=30)
            if res.returncode == 0 and res.stdout.strip():
                env["GH_TOKEN"] = res.stdout.strip()
        return env

    def _gh(self, args: list[str], *, input_text: str | None = None) -> str:
        res = subprocess.run(
            ["gh", *args],
            input=input_text,
            text=True,
            capture_output=True,
            env=self._env(),
            timeout=120,
        )
        if res.returncode != 0:
            raise RuntimeError(f"gh {args[:2]} failed: {res.stderr[:200]}")
        return res.stdout

    def get_pr_head_and_diff(self, repo: str, pr: int) -> tuple[str, str]:
        meta = json.loads(self._gh(["api", f"repos/{repo}/pulls/{pr}"]))
        head_sha = str((meta.get("head") or {}).get("sha") or "")
        diff = self._gh(["pr", "diff", str(pr), "--repo", repo])
        return head_sha, diff

    def list_reviews(self, repo: str, pr: int) -> list[dict[str, Any]]:
        raw = json.loads(self._gh(["api", f"repos/{repo}/pulls/{pr}/reviews"]))
        return [
            {
                "body": str(r.get("body") or ""),
                "commit": str(r.get("commit_id") or ""),
                "state": str(r.get("state") or ""),
                "author": str((r.get("user") or {}).get("login") or ""),
            }
            for r in raw
        ]

    def post_review(self, repo: str, pr: int, head_sha: str, event: str, body: str) -> dict[str, Any]:
        payload = json.dumps({"commit_id": head_sha, "event": event, "body": body})
        out = self._gh(["api", "-X", "POST", f"repos/{repo}/pulls/{pr}/reviews", "--input", "-"], input_text=payload)
        return json.loads(out) if out.strip() else {"ok": True}


def review_pull_request(
    repo: str,
    pr: int,
    *,
    config: dict[str, Any] | None = None,
    model_runner: Callable[[dict[str, Any], str], str] | None = None,
    github: Any = None,
    author_run: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Production entry point: fetch PR head+diff, build provider runner & GitHub App client, run review."""
    cfg = config if config is not None else _config.cfg()
    gate_b = cfg.get("gate_b") or {}
    helper = str((cfg.get("vm_github") or {}).get("token_helper") or "/opt/agent-host/bin/gh-app-token.sh")
    gh = github if github is not None else _GitHubAppClient(token_helper=helper)
    head_sha, diff = gh.get_pr_head_and_diff(repo, pr)
    runner = model_runner if model_runner is not None else _build_model_runner(gate_b)
    eff_author = dict(author_run) if author_run is not None else dict((gate_b.get("roles") or {}).get("author_chief") or {})
    return run_architect_review(
        repo=repo,
        pr=pr,
        head_sha=head_sha,
        diff=diff,
        config=cfg,
        model_runner=runner,
        github=gh,
        author_run=eff_author,
    )


def run_architect_review(
    repo: str,
    pr: int,
    head_sha: str,
    diff: str,
    config: dict[str, Any],
    model_runner: Callable[[dict[str, Any], str], str],
    github: Any,
    author_run: dict[str, Any],
) -> dict[str, Any]:
    """Execute automated architect review for Gate B; posts via GitHub App (COMMENT event)."""
    gate_b = config.get("gate_b") or {}
    roles = gate_b.get("roles") or {}
    reviewer_cfg = dict(roles.get("architect_reviewer") or {})
    if not reviewer_cfg.get("provider") or not reviewer_cfg.get("model"):
        return {"gate_ok": False, "verdict": "REQUEST_CHANGES", "reason": "missing_reviewer_role_config"}

    # Separation of duties: reviewer (provider, model) MUST differ from authoring chief run
    if (reviewer_cfg.get("provider"), reviewer_cfg.get("model")) == (
        author_run.get("provider"),
        author_run.get("model"),
    ):
        return {
            "gate_ok": False,
            "verdict": "REQUEST_CHANGES",
            "reason": "separation_of_duties_violation",
        }

    # Idempotency on exact head SHA (older heads do not count)
    existing = _existing_verdict_on_head(github.list_reviews(repo, pr), head_sha)
    if existing == "APPROVE":
        return {"gate_ok": True, "verdict": "APPROVE", "reused": True, "head_sha": head_sha}
    if existing == "REQUEST_CHANGES":
        return {"gate_ok": False, "verdict": "REQUEST_CHANGES", "reused": True, "head_sha": head_sha}

    # Golden principles availability check (fail closed if configured path is missing)
    gp_ok, gp_summary = _load_golden_principles_summary(gate_b)
    if not gp_ok:
        return {
            "gate_ok": False,
            "verdict": "REQUEST_CHANGES",
            "reason": "golden_principles_unavailable",
        }

    prompt = _build_review_prompt(repo, pr, head_sha, diff, gp_summary)
    raw_reply = str(model_runner(reviewer_cfg, prompt) or "")

    verdict_match = _VERDICT_RE.search(raw_reply)
    findings = [m.group(0) for m in _FINDING_RE.finditer(raw_reply)]
    has_blocker = any(f.startswith("[BLOCKER]") for f in findings)

    if verdict_match is None:
        return {
            "gate_ok": False,
            "verdict": "REQUEST_CHANGES",
            "reason": "unparsable_model_reply",
            "findings": findings,
        }

    verdict = verdict_match.group(1).upper()
    if has_blocker:
        verdict = "REQUEST_CHANGES"

    gate_ok = verdict == "APPROVE" and not has_blocker
    role_tag = str(gate_b.get("architect_role_tag") or "technology-architect")
    lines = [f"[{role_tag}] VERDICT: {verdict} on head {head_sha[:7]}"]
    if findings:
        lines.extend(f"- {f}" for f in findings)
    else:
        lines.append("No findings.")
    body = "\n".join(lines) + "\n"

    # Post via GitHub App using COMMENT event (GitHub refuses APPROVE/REQUEST_CHANGES from PR author App)
    github.post_review(repo, pr, head_sha, "COMMENT", body)
    return {
        "gate_ok": gate_ok,
        "verdict": verdict,
        "head_sha": head_sha,
        "findings": findings,
    }
