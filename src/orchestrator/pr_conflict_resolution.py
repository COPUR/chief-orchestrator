"""PR conflict detection and resolution agent (PLT-209 / UC-PLT-93 / PLT-FS-44 / PLT-F138).

Safely resolves merge conflicts on open orchestrator-managed pull requests:
- Deterministic run IDs derived from `(card_key, pr_number, expected_pr_head, target_base_sha)` and
  durable pair caching so duplicate detections and unchanged `(PR head SHA, target base SHA)` pairs
  make zero repeat agent calls;
- Isolated, temporary git worktree holding zero GitHub credentials (`GH_TOKEN`, `GITHUB_TOKEN`, etc.
  absent), always discarded after execution;
- Four mandatory pre-publish checks:
  (a) zero conflict markers (`<<<<<<<`, `=======`, `>>>>>>>`) in tracked files,
  (b) green build,
  (c) green tests under bounded timeout,
  (d) AST test-integrity verification confirming zero existing tests were deleted, skipped, or weakened;
- Trusted publisher step: re-verifies remote PR head freshness immediately before pushing and performs
  a normal fast-forward push (`git push origin HEAD:refs/heads/<branch>`, never `--force`);
- On any abort (conflict markers, build/test failure, test weakening, or stale head), discards the
  worktree and upserts one secret-masked diagnostic report on both the pull request and Kaneo card;
- Runs deterministically in Temporal (`PrConflictResolutionWorkflow`) with hash-chained audit logging.
"""

from __future__ import annotations

import ast
import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CARD_KEY_RE = re.compile(r"^[A-Z][A-Z0-9-]{1,31}$")
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)
CONFLICT_MARKER_RE = re.compile(r"^(?:<{7}|={7}|>{7})(?:\s|$)")
GENESIS_HASH = "0" * 64

REDACT_PATTERNS = (
    re.compile(r"(?:postgres(?:ql)?|mysql|redis|amqps?|mongodb(?:\+srv)?)://[^\s\"'<>]+", re.I),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"(?i)\b(?:token|api_key|apikey|password|passwd|secret)\s*=\s*[^\s,;\"')]+"),
    re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?::\d+)?\b"),
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mask_secrets_and_internals(text: str) -> str:
    masked = text
    for pat in REDACT_PATTERNS:
        masked = pat.sub("[REDACTED]", masked)
    return masked


def _is_test_path(rel_path: str) -> bool:
    name = pathlib.PurePosixPath(rel_path).name
    if not name.endswith(".py"):
        return False
    return name.startswith("test_") or name.endswith("_test.py") or rel_path.startswith("tests/")


def _extract_test_metrics(py_source: str) -> dict[str, dict[str, Any]]:
    """Parse Python test source into `{func_name: {'skipped': bool, 'assertions': int}}`."""
    tree = ast.parse(py_source)
    metrics: dict[str, dict[str, Any]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            skipped = False
            for dec in node.decorator_list:
                dec_src = ast.unparse(dec).lower()
                if "skip" in dec_src or "xfail" in dec_src:
                    skipped = True
            assertions = 0
            for child in ast.walk(node):
                if isinstance(child, ast.Assert):
                    assertions += 1
                elif isinstance(child, ast.Call):
                    fn_src = ast.unparse(child.func).lower()
                    if fn_src.endswith(".skip") or fn_src == "skip":
                        skipped = True
                    if "raises" in fn_src or "assert" in fn_src:
                        assertions += 1
            metrics[node.name] = {"skipped": skipped, "assertions": assertions}
    return metrics


def verify_test_integrity(
    before_files: Mapping[str, str],
    after_files: Mapping[str, str],
) -> list[str]:
    """Verify no existing test file or test function was deleted, skipped, or weakened."""
    violations: list[str] = []
    for rel_path, before_src in sorted(before_files.items()):
        if not _is_test_path(rel_path):
            continue
        if rel_path not in after_files:
            violations.append(f"TEST_INTEGRITY_FILE_DELETED:{rel_path}")
            continue
        try:
            before_m = _extract_test_metrics(before_src)
            after_m = _extract_test_metrics(after_files[rel_path])
        except SyntaxError as exc:
            violations.append(f"TEST_INTEGRITY_SYNTAX_ERROR:{rel_path}:line={exc.lineno}")
            continue

        for fn_name, b_info in sorted(before_m.items()):
            if fn_name not in after_m:
                violations.append(f"TEST_INTEGRITY_TEST_DELETED:{rel_path}::{fn_name}")
                continue
            a_info = after_m[fn_name]
            if not b_info["skipped"] and a_info["skipped"]:
                violations.append(f"TEST_INTEGRITY_TEST_SKIPPED:{rel_path}::{fn_name}")
            if a_info["assertions"] < b_info["assertions"]:
                violations.append(
                    f"TEST_INTEGRITY_TEST_WEAKENED:{rel_path}::{fn_name}:"
                    f"{a_info['assertions']}<{b_info['assertions']}"
                )
    return violations


def scan_conflict_markers(tracked_files: Mapping[str, str]) -> list[str]:
    """Scan tracked file contents for remaining git conflict markers."""
    findings: list[str] = []
    for rel_path, content in sorted(tracked_files.items()):
        for line_no, line in enumerate(content.splitlines(), start=1):
            if CONFLICT_MARKER_RE.match(line):
                findings.append(f"CONFLICT_MARKER_REMAINING:{rel_path}:{line_no}")
    return findings


@dataclasses.dataclass(frozen=True)
class PrConflictPolicy:
    enabled: bool
    card_id: str
    base_branch: str
    max_agent_calls_per_pair: int
    test_timeout_seconds: int
    comment_marker_prefix: str
    workflow_id_pattern: str
    sanitized_git_env: Mapping[str, str]

    @classmethod
    def from_env(cls, env_cfg: Mapping[str, Any]) -> "PrConflictPolicy":
        return cls(
            enabled=bool(env_cfg["enabled"]),
            card_id=str(env_cfg["card_id"]),
            base_branch=str(env_cfg["base_branch"]),
            max_agent_calls_per_pair=int(env_cfg["max_agent_calls_per_pair"]),
            test_timeout_seconds=int(env_cfg["test_timeout_seconds"]),
            comment_marker_prefix=str(env_cfg["comment_marker_prefix"]),
            workflow_id_pattern=str(env_cfg["workflow_id_pattern"]),
            sanitized_git_env=dict(env_cfg.get("sanitized_git_env", {})),
        )


@dataclasses.dataclass(frozen=True)
class ConflictingPrRequest:
    pr_number: int
    card_key: str
    repository: str
    remote_url: str
    pr_branch: str
    base_branch: str
    expected_pr_head: str
    target_base_sha: str
    has_conflict: bool = True
    force_recompute: bool = False

    def deterministic_run_id(self) -> str:
        digest = _sha256_text(
            f"{self.card_key}:{self.pr_number}:{self.expected_pr_head}:{self.target_base_sha}"
        )[:12]
        return f"plt209-{self.card_key.lower()}-pr{self.pr_number}-{digest}"

    def pair_cache_key(self) -> str:
        return f"pr:{self.pr_number}#head:{self.expected_pr_head}#base:{self.target_base_sha}"

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ConflictingPrRequest":
        return cls(
            pr_number=int(raw["pr_number"]),
            card_key=str(raw["card_key"]),
            repository=str(raw["repository"]),
            remote_url=str(raw["remote_url"]),
            pr_branch=str(raw["pr_branch"]),
            base_branch=str(raw["base_branch"]),
            expected_pr_head=str(raw["expected_pr_head"]),
            target_base_sha=str(raw["target_base_sha"]),
            has_conflict=bool(raw.get("has_conflict", True)),
            force_recompute=bool(raw.get("force_recompute", False)),
        )


@dataclasses.dataclass(frozen=True)
class PrConflictResult:
    ok: bool
    pr_number: int
    card_key: str
    run_id: str
    action: str
    agent_calls: int
    new_head_sha: str | None
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class PrConflictStateStore:
    """Durable JSON state store caching resolved `(PR head SHA, target base SHA)` pairs."""

    def __init__(self, path: pathlib.Path) -> None:
        self._path = pathlib.Path(path)

    def _load(self) -> dict[str, Any]:
        if not self._path.is_file():
            return {"resolved_pairs": {}}
        return json.loads(self._path.read_text(encoding="utf-8"))

    def _save(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self._path)

    def get_resolved_pair(self, pair_key: str) -> str | None:
        return self._load()["resolved_pairs"].get(pair_key)

    def mark_pair_resolved(self, pair_key: str, new_head_sha: str) -> None:
        data = self._load()
        data["resolved_pairs"][pair_key] = new_head_sha
        self._save(data)


class InMemoryCommentSink:
    """Upsertable comment sink keyed by target ID (PR number string or Kaneo card key)."""

    def __init__(self) -> None:
        self.items: dict[str, list[dict[str, str]]] = {}
        self._seq = 0

    def upsert(self, target_key: str, *, marker: str, body: str) -> str:
        bucket = self.items.setdefault(str(target_key), [])
        for existing in bucket:
            if marker in existing["body"]:
                existing["body"] = body
                return existing["id"]
        self._seq += 1
        cid = f"comment-{self._seq}"
        bucket.append({"id": cid, "body": body})
        return cid


class PrConflictResolutionEngine:
    """Credential-free worktree conflict resolution engine with 4-check gate & fast-forward publisher."""

    def __init__(
        self,
        *,
        policy: PrConflictPolicy,
        state_store: PrConflictStateStore,
        pr_comments: InMemoryCommentSink,
        kaneo_comments: InMemoryCommentSink,
        worktree_root: pathlib.Path,
        audit_log_path: pathlib.Path,
        default_agent_resolver: Callable[[pathlib.Path, dict[str, str]], None] | None = None,
        default_build_check: Callable[[pathlib.Path], tuple[bool, str]] | None = None,
        default_test_check: Callable[[pathlib.Path], tuple[bool, str]] | None = None,
    ) -> None:
        self.policy = policy
        self._state = state_store
        self._pr_comments = pr_comments
        self._kaneo_comments = kaneo_comments
        self._worktree_root = pathlib.Path(worktree_root)
        self._audit_path = pathlib.Path(audit_log_path)
        self._default_resolver = default_agent_resolver or (lambda wt, env: None)
        self._default_build = default_build_check or (lambda wt: (True, "ok"))
        self._default_test = default_test_check or (lambda wt: (True, "ok"))

    def _append_audit(self, action: str, details: dict[str, Any]) -> None:
        self._audit_path.parent.mkdir(parents=True, exist_ok=True)
        prev_hash = GENESIS_HASH
        if self._audit_path.is_file():
            lines = [ln for ln in self._audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                prev_hash = json.loads(lines[-1]).get("entry_hash", GENESIS_HASH)
        entry: dict[str, Any] = {
            "action": action,
            "card_id": self.policy.card_id,
            "details": json.loads(mask_secrets_and_internals(_canonical_json(details))),
            "prev_hash": prev_hash,
        }
        entry["entry_hash"] = _sha256_text(_canonical_json(entry))
        with self._audit_path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(entry) + "\n")

    def verify_audit_chain(self) -> list[str]:
        if not self._audit_path.is_file():
            return []
        errors: list[str] = []
        expected_prev = GENESIS_HASH
        for idx, raw in enumerate(self._audit_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                errors.append(f"AUDIT_JSON_CORRUPT:line={idx}")
                continue
            if rec.get("prev_hash") != expected_prev:
                errors.append(f"AUDIT_PREV_HASH_MISMATCH:line={idx}")
            recorded = rec.pop("entry_hash", "")
            computed = _sha256_text(_canonical_json(rec))
            if recorded != computed:
                errors.append(f"AUDIT_ENTRY_HASH_MISMATCH:line={idx}")
            expected_prev = recorded
        return errors

    def _marker(self, card_key: str, pr_number: int) -> str:
        return f"<!-- {self.policy.comment_marker_prefix}:{card_key}:pr-{pr_number} -->"

    def _post_abort_report(
        self,
        req: ConflictingPrRequest,
        *,
        action: str,
        violations: list[str],
        detail: str = "",
    ) -> None:
        marker = self._marker(req.card_key, req.pr_number)
        lines = [
            marker,
            f"### PR Conflict Resolution Aborted — `{req.card_key}` (PR #{req.pr_number})",
            f"- **Run ID:** `{req.deterministic_run_id()}`",
            f"- **Action:** `{action}`",
            f"- **Expected PR Head:** `{req.expected_pr_head}`",
            f"- **Target Base SHA:** `{req.target_base_sha}`",
            "- **Reasons:**",
        ]
        for v in violations:
            lines.append(f"  - `{v}`")
        if detail:
            lines.append(f"- **Diagnostic:** {detail}")
        masked = mask_secrets_and_internals("\n".join(lines))
        self._pr_comments.upsert(str(req.pr_number), marker=marker, body=masked)
        self._kaneo_comments.upsert(req.card_key, marker=marker, body=masked)

    def _run_git(
        self,
        cwd: pathlib.Path,
        args: list[str],
        *,
        env: dict[str, str],
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            check=check,
            capture_output=True,
            text=True,
            timeout=self.policy.test_timeout_seconds,
        )

    def _read_tracked_files(self, worktree: pathlib.Path, env: dict[str, str]) -> dict[str, str]:
        ls_out = self._run_git(worktree, ["ls-files"], env=env).stdout
        contents: dict[str, str] = {}
        for rel in ls_out.splitlines():
            rel_s = rel.strip()
            if not rel_s:
                continue
            fpath = worktree / rel_s
            if fpath.is_file():
                contents[rel_s] = fpath.read_text(encoding="utf-8", errors="replace")
        return contents

    def _query_remote_branch_head(
        self,
        cwd: pathlib.Path,
        remote_url: str,
        branch: str,
        env: dict[str, str],
    ) -> str:
        out = self._run_git(cwd, ["ls-remote", remote_url, f"refs/heads/{branch}"], env=env).stdout.strip()
        if not out:
            return ""
        return out.split()[0]

    def resolve_pull_request(
        self,
        req: ConflictingPrRequest,
        *,
        agent_resolver: Callable[[pathlib.Path, dict[str, str]], None] | None = None,
        build_check: Callable[[pathlib.Path], tuple[bool, str]] | None = None,
        test_check: Callable[[pathlib.Path], tuple[bool, str]] | None = None,
    ) -> PrConflictResult:
        run_id = req.deterministic_run_id()
        if not self.policy.enabled:
            self._append_audit("conflict_refused", {"card_key": req.card_key, "reason": "disabled"})
            return PrConflictResult(
                ok=False,
                pr_number=req.pr_number,
                card_key=req.card_key,
                run_id=run_id,
                action="refused_disabled",
                agent_calls=0,
                new_head_sha=None,
                violations=("PR_CONFLICT_DISABLED_FAIL_CLOSED",),
            )

        violations: list[str] = []
        if req.pr_number <= 0:
            violations.append(f"PR_CONFLICT_INVALID_PR:{req.pr_number}")
        if not CARD_KEY_RE.match(req.card_key):
            violations.append(f"PR_CONFLICT_INVALID_CARD_KEY:{req.card_key}")
        if not REPO_RE.match(req.repository):
            violations.append(f"PR_CONFLICT_INVALID_REPO:{req.repository}")
        if not req.remote_url.strip() or not req.pr_branch.strip():
            violations.append("PR_CONFLICT_MISSING_REMOTE_OR_BRANCH")
        if not req.expected_pr_head.strip() or not req.target_base_sha.strip():
            violations.append("PR_CONFLICT_MISSING_SHAS")
        if violations:
            self._append_audit("conflict_refused", {"card_key": req.card_key, "violations": violations})
            return PrConflictResult(
                ok=False,
                pr_number=req.pr_number,
                card_key=req.card_key,
                run_id=run_id,
                action="refused_invalid",
                agent_calls=0,
                new_head_sha=None,
                violations=tuple(violations),
            )

        if not req.has_conflict:
            return PrConflictResult(
                ok=True,
                pr_number=req.pr_number,
                card_key=req.card_key,
                run_id=run_id,
                action="noop_no_conflict",
                agent_calls=0,
                new_head_sha=req.expected_pr_head,
            )

        pair_key = req.pair_cache_key()
        cached_sha = self._state.get_resolved_pair(pair_key)
        if cached_sha is not None and not req.force_recompute:
            return PrConflictResult(
                ok=True,
                pr_number=req.pr_number,
                card_key=req.card_key,
                run_id=run_id,
                action="cached_pair_noop",
                agent_calls=0,
                new_head_sha=cached_sha,
            )

        resolver = agent_resolver or self._default_resolver
        run_build = build_check or self._default_build
        run_tests = test_check or self._default_test
        git_env = dict(self.policy.sanitized_git_env)

        self._worktree_root.mkdir(parents=True, exist_ok=True)
        worktree = self._worktree_root / run_id
        if worktree.exists():
            shutil.rmtree(worktree, ignore_errors=True)

        try:
            self._run_git(
                self._worktree_root,
                ["clone", "-b", req.pr_branch, req.remote_url, str(worktree)],
                env=git_env,
            )
            self._run_git(worktree, ["config", "user.name", "chief-conflict-resolver[bot]"], env=git_env)
            self._run_git(
                worktree,
                ["config", "user.email", "chief-conflict-resolver[bot]@users.noreply.github.com"],
                env=git_env,
            )

            before_files = self._read_tracked_files(worktree, git_env)
            base_ref = f"origin/{req.base_branch or self.policy.base_branch}"
            self._run_git(worktree, ["fetch", "origin", req.base_branch or self.policy.base_branch], env=git_env)
            self._run_git(worktree, ["merge", "--no-commit", "--no-ff", base_ref], env=git_env, check=False)

            # Bounded single agent resolution call in credential-free worktree
            resolver(worktree, dict(git_env))
            after_files = self._read_tracked_files(worktree, git_env)

            # Check (a): zero conflict markers remain in tracked files
            marker_errs = scan_conflict_markers(after_files)
            if marker_errs:
                self._post_abort_report(req, action="aborted_conflict_markers", violations=marker_errs)
                self._append_audit(
                    "aborted_conflict_markers",
                    {"card_key": req.card_key, "pr_number": req.pr_number, "violations": marker_errs},
                )
                return PrConflictResult(
                    ok=False,
                    pr_number=req.pr_number,
                    card_key=req.card_key,
                    run_id=run_id,
                    action="aborted_conflict_markers",
                    agent_calls=1,
                    new_head_sha=None,
                    violations=tuple(marker_errs),
                )

            # Check (d): test-integrity scan confirms no test was deleted, skipped, or weakened
            integrity_errs = verify_test_integrity(before_files, after_files)
            if integrity_errs:
                _, diag_out = run_tests(worktree)
                self._post_abort_report(
                    req,
                    action="aborted_test_integrity",
                    violations=integrity_errs,
                    detail=diag_out,
                )
                self._append_audit(
                    "aborted_test_integrity",
                    {"card_key": req.card_key, "pr_number": req.pr_number, "violations": integrity_errs},
                )
                return PrConflictResult(
                    ok=False,
                    pr_number=req.pr_number,
                    card_key=req.card_key,
                    run_id=run_id,
                    action="aborted_test_integrity",
                    agent_calls=1,
                    new_head_sha=None,
                    violations=tuple(integrity_errs),
                )

            # Check (b) & (c): build and tests pass
            b_ok, b_msg = run_build(worktree)
            t_ok, t_msg = (run_tests(worktree) if b_ok else (False, "skipped after build failure"))
            if not b_ok or not t_ok:
                v_list = []
                if not b_ok:
                    v_list.append("BUILD_CHECK_FAILED")
                if not t_ok:
                    v_list.append("TEST_CHECK_FAILED")
                self._post_abort_report(
                    req,
                    action="aborted_verification_failed",
                    violations=v_list,
                    detail=f"build={b_msg}; tests={t_msg}",
                )
                self._append_audit(
                    "aborted_verification_failed",
                    {"card_key": req.card_key, "pr_number": req.pr_number, "violations": v_list},
                )
                return PrConflictResult(
                    ok=False,
                    pr_number=req.pr_number,
                    card_key=req.card_key,
                    run_id=run_id,
                    action="aborted_verification_failed",
                    agent_calls=1,
                    new_head_sha=None,
                    violations=tuple(v_list),
                )

            self._run_git(worktree, ["add", "-A"], env=git_env)
            self._run_git(
                worktree,
                ["commit", "-m", f"chore({req.card_key.lower()}): resolve conflict with {req.base_branch}"],
                env=git_env,
            )
            new_head_sha = self._run_git(worktree, ["rev-parse", "HEAD"], env=git_env).stdout.strip()

            # Requirement 5: Re-check remote PR head freshness immediately before trusted push
            live_remote_head = self._query_remote_branch_head(
                worktree,
                req.remote_url,
                req.pr_branch,
                git_env,
            )
            if live_remote_head != req.expected_pr_head:
                stale_v = [f"STALE_HEAD:expected={req.expected_pr_head},actual={live_remote_head}"]
                self._post_abort_report(req, action="aborted_stale_head", violations=stale_v)
                self._append_audit(
                    "aborted_stale_head",
                    {"card_key": req.card_key, "pr_number": req.pr_number, "violations": stale_v},
                )
                return PrConflictResult(
                    ok=False,
                    pr_number=req.pr_number,
                    card_key=req.card_key,
                    run_id=run_id,
                    action="aborted_stale_head",
                    agent_calls=1,
                    new_head_sha=None,
                    violations=tuple(stale_v),
                )

            # Requirement 4: Trusted fast-forward push ONLY (never --force)
            self._run_git(
                worktree,
                ["push", "origin", f"HEAD:refs/heads/{req.pr_branch}"],
                env=git_env,
            )
            self._state.mark_pair_resolved(pair_key, new_head_sha)
            self._append_audit(
                "pushed_fast_forward",
                {
                    "card_key": req.card_key,
                    "pr_number": req.pr_number,
                    "old_head": req.expected_pr_head,
                    "new_head": new_head_sha,
                },
            )
            return PrConflictResult(
                ok=True,
                pr_number=req.pr_number,
                card_key=req.card_key,
                run_id=run_id,
                action="pushed_fast_forward",
                agent_calls=1,
                new_head_sha=new_head_sha,
            )
        finally:
            if worktree.exists():
                shutil.rmtree(worktree, ignore_errors=True)


class PrConflictResolutionActivities:
    """Temporal activities wrapping isolated worktree conflict resolution and trusted fast-forward push."""

    def __init__(self, engine: PrConflictResolutionEngine) -> None:
        self._engine = engine

    @activity.defn(name="resolve_conflicting_pr")
    async def resolve_conflicting_pr(self, payload: dict[str, Any]) -> dict[str, Any]:
        req = ConflictingPrRequest.from_dict(payload)
        return self._engine.resolve_pull_request(req).to_dict()


@workflow.defn(name="PrConflictResolutionWorkflow")
class PrConflictResolutionWorkflow:
    """Deterministic Temporal workflow orchestrating PR conflict resolution."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=3,
        )
        return await workflow.execute_activity(
            "resolve_conflicting_pr",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=120),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-209",
    "UC-PLT-93",
    "PLT-FS-44",
    "PLT-F138",
    "PrConflictResolutionWorkflow",
    "pushed_fast_forward",
    "aborted_test_integrity",
    "aborted_conflict_markers",
    "aborted_stale_head",
    "CHIEF_PR_CONFLICT_TEST_TIMEOUT_S",
    "[REDACTED]",
)


def validate_pr_conflict_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-209 adoption dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    for pat in REDACT_PATTERNS[:4]:
        if pat.search(markdown_text):
            errors.append("secret leak violation: token-like pattern detected")
    return errors
