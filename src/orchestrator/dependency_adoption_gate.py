"""Dependency Upgrade Feature-Adoption Gate (PLT-168 / UC-PLT-64 / PLT-FS-15 / PLT-F97).

Governed across all 8 product-family repositories via VM GitHub App.
WorkflowIdPattern: /plt/dependency-adoption-gate/dependency-adoption-governance/mvp-1/version-diff-adoption-gate/v01/<activity>
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re
from typing import Any, Callable

from temporalio import activity, workflow

from .mask import mask

GOVERNED_REPOS: dict[str, dict[str, str]] = {
    "den": {"family": "DEN", "repo": "COPUR/daily-ev-news-agent", "queue": "chief-den"},
    "con": {"family": "CON", "repo": "COPUR/EV_PnC_Consent_decision", "queue": "chief-con"},
    "opf": {"family": "OPF", "repo": "COPUR/OPF_Agentive_Platform_V4", "queue": "chief-opf"},
    "msf": {"family": "MSF", "repo": "COPUR/MasruFi_Framework", "queue": "chief-msf"},
    "lend": {"family": "LEND", "repo": "COPUR/enhanced-loan-management", "queue": "chief-lend"},
    "cbdc": {"family": "CBDC", "repo": "COPUR/enterprise-loan-management-system", "queue": "chief-cbdc"},
    "plt": {"family": "PLT", "repo": "COPUR/n8n-mcp", "queue": "chief-plt"},
    "chief-orchestrator": {"family": "PLT", "repo": "COPUR/chief-orchestrator", "queue": "chief-plt"},
}

REQUIRED_RN_SECTIONS = ("breaking_changes", "deprecations", "removed_apis", "new_features")
REQUIRED_CARD_MAPPING = ("UseCaseId", "FeatureSetId", "FeatureId", "Gherkin")

_MAVEN_VER = re.compile(r"<version>([^<]+)</version>")
_GRADLE_VER = re.compile(r'([A-Za-z0-9_.-]+)\s*=\s*"([^"]+)"')
_NPM_VER = re.compile(r'"([^"]+)"\s*:\s*"([^"]+)"')
_PIP_VER = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s#]+)")
_DOCKER_FROM = re.compile(r"^FROM\s+([^:\s]+):([^\s]+)", re.IGNORECASE)
_GHA_USES = re.compile(r"uses:\s*([^@\s]+)@([^\s#]+)")


def _ecosystem_for_path(path: str) -> str | None:
    name = pathlib.PurePosixPath(path).name.lower()
    low = path.lower()
    if name == "pom.xml":
        return "maven"
    if name.startswith("build.gradle") or name == "libs.versions.toml":
        return "gradle"
    if name in ("package.json", "package-lock.json"):
        return "npm"
    if (name.startswith("requirements") and name.endswith(".txt")) or name == "pyproject.toml":
        return "pip"
    if name == "dockerfile" or name.startswith("dockerfile."):
        return "docker"
    if ".github/workflows/" in low and (low.endswith(".yml") or low.endswith(".yaml")):
        return "github-actions"
    return None


def _extract_version_pairs(eco: str, patch: str) -> list[tuple[str, str, str]]:
    removed, added = [], []
    for ln in (patch or "").splitlines():
        if ln.startswith("---") or ln.startswith("+++"):
            continue
        if ln.startswith("-"):
            removed.append(ln[1:].strip())
        elif ln.startswith("+"):
            added.append(ln[1:].strip())

    def parse_line(line: str) -> tuple[str, str] | None:
        if eco == "maven":
            m = _MAVEN_VER.search(line)
            return ("maven-version", m.group(1)) if m else None
        if eco == "gradle":
            m = _GRADLE_VER.search(line)
            return (m.group(1), m.group(2)) if m else None
        if eco == "npm":
            m = _NPM_VER.search(line)
            return (m.group(1), m.group(2)) if m else None
        if eco == "pip":
            m = _PIP_VER.match(line)
            return (m.group(1), m.group(2)) if m else None
        if eco == "docker":
            m = _DOCKER_FROM.match(line)
            return (m.group(1), m.group(2)) if m else None
        if eco == "github-actions":
            m = _GHA_USES.search(line)
            return (m.group(1), m.group(2)) if m else None
        return None

    rem_map = {}
    for ln in removed:
        p = parse_line(ln)
        if p:
            rem_map[p[0]] = p[1]
    out: list[tuple[str, str, str]] = []
    for ln in added:
        p = parse_line(ln)
        if p and p[0] in rem_map and rem_map[p[0]] != p[1]:
            out.append((p[0], rem_map[p[0]], p[1]))
    return out


def detect_dependency_changes(diff_files: list[dict[str, str]]) -> list[dict[str, str]]:
    """Detect dependency version changes across Maven, Gradle, npm, pip, Dockerfile, and GitHub Actions."""
    changes: list[dict[str, str]] = []
    for df in diff_files or []:
        path = str(df.get("path") or "")
        eco = _ecosystem_for_path(path)
        if not eco:
            continue
        for pkg, old_v, new_v in _extract_version_pairs(eco, str(df.get("patch") or "")):
            changes.append({
                "ecosystem": eco,
                "manifest": path,
                "package": pkg,
                "old_version": old_v,
                "new_version": new_v,
            })
    return changes


def validate_adoption_evidence(changes: list[dict[str, str]], evidence: dict[str, Any]) -> dict[str, Any]:
    """Validate release-notes diff, repo file-path usage, mapped adoption cards or no-adoption reason, and publications."""
    if not changes:
        return {"status": "NOT_APPLICABLE", "ok": True, "violations": [], "changes_count": 0}

    violations: list[str] = []
    ev = evidence or {}
    rn = ev.get("release_notes_diff")
    if not isinstance(rn, dict):
        violations.append("missing_release_notes_diff")
    else:
        for sec in REQUIRED_RN_SECTIONS:
            if sec not in rn or not isinstance(rn[sec], list):
                violations.append(f"missing_section:{sec}")
                continue
            for item in rn[sec]:
                if not isinstance(item, dict) or "used" not in item or not str(item.get("file_path") or "").strip():
                    violations.append(f"missing_file_path_usage:{sec}")

    cards = ev.get("adoption_cards") or []
    no_adopt = str(ev.get("no_adoption_reason") or "").strip()
    if cards:
        for c in cards:
            if not isinstance(c, dict) or not all(str(c.get(k) or "").strip() for k in REQUIRED_CARD_MAPPING):
                violations.append("unmapped_adoption_card")
    elif not no_adopt:
        violations.append("missing_adoption_cards_or_no_adoption_reason")

    if not ev.get("pr_comment_published"):
        violations.append("missing_pr_comment_publication")
    if not ev.get("kaneo_card_published"):
        violations.append("missing_kaneo_card_publication")

    ok = len(violations) == 0
    return {"status": "GREEN" if ok else "RED", "ok": ok, "violations": violations, "changes_count": len(changes)}


class DependencyGateStore:
    """Idempotent decision store keyed by (repo, pr_number, head_sha)."""

    def __init__(self, path: str | pathlib.Path):
        self.path = pathlib.Path(os.path.expanduser(str(path)))

    @staticmethod
    def key(repo: str, pr_number: int, head_sha: str) -> str:
        return f"{repo}#{int(pr_number)}@{head_sha}"

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def get(self, repo: str, pr_number: int, head_sha: str) -> dict[str, Any] | None:
        return self._load().get(self.key(repo, pr_number, head_sha))

    def put(self, repo: str, pr_number: int, head_sha: str, rec: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = self._load()
        data[self.key(repo, pr_number, head_sha)] = rec
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)


def _queue_for_repo(repo: str) -> str:
    for meta in GOVERNED_REPOS.values():
        if meta["repo"].lower() == repo.lower():
            return meta["queue"]
    return "chief-plt"


def evaluate_dependency_adoption_gate(
    *,
    repo: str,
    pr_number: int,
    head_sha: str,
    card_key: str,
    diffs: list[dict[str, str]],
    evidence: dict[str, Any],
    store: DependencyGateStore | None = None,
    pr_commenter: Callable[[str, int, str], Any] | None = None,
    kaneo_commenter: Callable[[str, str], Any] | None = None,
    chief_router: Callable[[str, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Evaluate dependency adoption gate idempotently, publish masked status, and route RED to owning chief."""
    if store is not None:
        existing = store.get(repo, pr_number, head_sha)
        if existing is not None:
            return {**existing, "action": "idempotent_replay"}

    changes = detect_dependency_changes(diffs)
    verdict = validate_adoption_evidence(changes, evidence)
    record = {
        "action": "evaluated",
        "repo": repo,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "card_key": card_key,
        **verdict,
    }
    msg = mask(f"[DEP-ADOPTION-GATE {verdict['status']}] repo={repo} pr=#{pr_number} sha={head_sha} changes={len(changes)} violations={verdict['violations']}")
    if pr_commenter is not None:
        pr_commenter(repo, pr_number, msg)
    if kaneo_commenter is not None and card_key:
        kaneo_commenter(card_key, msg)
    if verdict["status"] == "RED" and chief_router is not None:
        chief_router(_queue_for_repo(repo), {"card_key": card_key, "repo": repo, "pr_number": pr_number, "head_sha": head_sha, "violations": verdict["violations"]})
    if store is not None:
        store.put(repo, pr_number, head_sha, record)
    return record


@activity.defn
def run_dependency_adoption_gate_activity(inp: dict[str, Any]) -> dict[str, Any]:
    return evaluate_dependency_adoption_gate(
        repo=str(inp.get("repo") or ""),
        pr_number=int(inp.get("pr_number") or 0),
        head_sha=str(inp.get("head_sha") or ""),
        card_key=str(inp.get("card_key") or ""),
        diffs=list(inp.get("diffs") or []),
        evidence=dict(inp.get("evidence") or {}),
    )


@workflow.defn
class DependencyAdoptionGateWorkflow:
    @workflow.run
    async def run(self, inp: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            run_dependency_adoption_gate_activity,
            inp,
            start_to_close_timeout=dt.timedelta(minutes=5),
        )
