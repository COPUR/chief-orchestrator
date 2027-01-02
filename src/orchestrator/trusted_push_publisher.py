"""Agents hold no long-lived GitHub credentials; trusted push step (PLT-219 / UC-PLT-103 / PLT-FS-54 / PLT-F148).

Separates credential-free agent sandboxes from a dedicated CI/CD trusted publish step:
1. Sandbox preflight (`strip_sandbox_credentials`, `assert_sandbox_credential_free`): strips and
   rejects any ambient GitHub token, SSH socket/key, or credential store file before agent execution;
2. Trusted pre-push validation (`TrustedPushPublisherEngine`) with zero model calls:
   - Secret scan across candidate diff/files;
   - Scope check (branch naming prefix + card slug, strict fast-forward ancestry, declared path scope);
   - AST test-integrity check (blocks deleted, skipped, or weakened existing tests);
   - Gate B workflow check (blocks `.github/workflows/`, `policy/`, `bin/check-*` edits without
     explicit `GateBAuthorization`);
3. Short-lived single-use GitHub App installation token minting (`InMemoryGitHubAppTokenProvider`):
   minted only after all 4 checks pass, used for one fast-forward push, immediately discarded, and
   excluded from Temporal histories, activity payloads, logs, errors, and card comments;
4. On any validation rejection, mints zero tokens, pushes zero commits, and upserts one `[REDACTED]`-
   masked rejection summary on the Kaneo card.
"""

from __future__ import annotations

import ast
import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
import subprocess
import uuid
from typing import Any, Iterable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

GENESIS_HASH = "0" * 64
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)
GATE_B_ALLOWED_APPROVERS = frozenset({"owner", "engineering-lead", "gate-b-auditor"})

FORBIDDEN_SANDBOX_ENV_KEYS = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "GITHUB_PAT",
        "GIT_ASKPASS",
        "GIT_CREDENTIALS",
        "SSH_AUTH_SOCK",
        "SSH_PRIVATE_KEY",
    }
)

SECRET_SIGNATURES = (
    re.compile(r"(?:postgres(?:ql)?|mysql|redis|amqps?|mongodb(?:\+srv)?)://[^/\s:@]+:[^@\s]+@[^\s\"'<>]+", re.I),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mask_secrets(text: str) -> str:
    masked = text
    for pat in SECRET_SIGNATURES:
        masked = pat.sub("[REDACTED]", masked)
    return masked


def strip_sandbox_credentials(env_map: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of env_map stripped of all GitHub, git-credential, SSH, and CHIEF_SECRET_* vars."""
    cleaned: dict[str, str] = {}
    for k, v in env_map.items():
        ku = k.upper()
        if ku in FORBIDDEN_SANDBOX_ENV_KEYS or ku.startswith("CHIEF_SECRET_"):
            continue
        if any(pat.search(str(v)) for pat in SECRET_SIGNATURES):
            continue
        cleaned[k] = v
    return cleaned


@dataclasses.dataclass(frozen=True)
class SandboxPreflightResult:
    ok: bool
    card_key: str
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "card_key": self.card_key, "violations": list(self.violations)}


def assert_sandbox_credential_free(
    *,
    card_key: str,
    env_map: Mapping[str, str],
    credential_files: Iterable[pathlib.Path] = (),
) -> SandboxPreflightResult:
    """Assert zero GitHub/SSH credentials or credential stores exist inside the agent sandbox."""
    violations: list[str] = []
    for k, v in sorted(env_map.items()):
        ku = k.upper()
        if ku in FORBIDDEN_SANDBOX_ENV_KEYS or ku.startswith("CHIEF_SECRET_"):
            if str(v).strip():
                violations.append(f"SANDBOX_CREDENTIAL_LEAK_DETECTED:{k}=[REDACTED]")
        elif any(pat.search(str(v)) for pat in SECRET_SIGNATURES):
            violations.append(f"SANDBOX_CREDENTIAL_PATTERN_DETECTED:{k}=[REDACTED]")

    for cf in credential_files:
        p = pathlib.Path(cf)
        if p.is_file() and p.stat().st_size > 0:
            violations.append(f"SANDBOX_CREDENTIAL_STORE_PRESENT:{p.name}")

    return SandboxPreflightResult(ok=(len(violations) == 0), card_key=card_key, violations=tuple(violations))


def _is_test_path(rel_path: str) -> bool:
    name = pathlib.PurePosixPath(rel_path).name
    if not name.endswith(".py"):
        return False
    return name.startswith("test_") or name.endswith("_test.py") or rel_path.startswith("tests/")


def _extract_test_metrics(py_source: str) -> dict[str, dict[str, Any]]:
    tree = ast.parse(py_source)
    metrics: dict[str, dict[str, Any]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            skipped = any(
                "skip" in ast.unparse(dec).lower() or "xfail" in ast.unparse(dec).lower()
                for dec in node.decorator_list
            )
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


def _verify_test_integrity(before_files: Mapping[str, str], after_files: Mapping[str, str]) -> list[str]:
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
                violations.append(f"TEST_INTEGRITY_TEST_WEAKENED:{rel_path}::{fn_name}")
    return violations


@dataclasses.dataclass(frozen=True)
class TrustedPushPolicy:
    enabled: bool
    card_id: str
    allowed_branch_prefixes: tuple[str, ...]
    protected_ci_paths: tuple[str, ...]
    token_ttl_max_seconds: int
    comment_marker_prefix: str
    workflow_id_pattern: str
    sanitized_git_env: Mapping[str, str]

    @classmethod
    def from_env(cls, env_cfg: Mapping[str, Any]) -> "TrustedPushPolicy":
        return cls(
            enabled=bool(env_cfg["enabled"]),
            card_id=str(env_cfg["card_id"]),
            allowed_branch_prefixes=tuple(str(p) for p in env_cfg["allowed_branch_prefixes"]),
            protected_ci_paths=tuple(str(p) for p in env_cfg["protected_ci_paths"]),
            token_ttl_max_seconds=int(env_cfg["token_ttl_max_seconds"]),
            comment_marker_prefix=str(env_cfg["comment_marker_prefix"]),
            workflow_id_pattern=str(env_cfg["workflow_id_pattern"]),
            sanitized_git_env=dict(env_cfg.get("sanitized_git_env", {})),
        )


@dataclasses.dataclass(frozen=True)
class GateBAuthorization:
    approval_id: str
    approver_role: str
    approved: bool

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "GateBAuthorization":
        return cls(
            approval_id=str(raw["approval_id"]),
            approver_role=str(raw["approver_role"]),
            approved=bool(raw["approved"]),
        )


@dataclasses.dataclass(frozen=True)
class TrustedPublishRequest:
    card_key: str
    repository: str
    remote_url: str
    workspace_path: str
    branch: str
    base_sha: str
    allowed_path_prefixes: tuple[str, ...] = ()
    gate_b_authorization: GateBAuthorization | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_key": self.card_key,
            "repository": self.repository,
            "remote_url": self.remote_url,
            "workspace_path": self.workspace_path,
            "branch": self.branch,
            "base_sha": self.base_sha,
            "allowed_path_prefixes": list(self.allowed_path_prefixes),
            "gate_b_authorization": None
            if self.gate_b_authorization is None
            else self.gate_b_authorization.to_dict(),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TrustedPublishRequest":
        gb = raw.get("gate_b_authorization")
        return cls(
            card_key=str(raw["card_key"]),
            repository=str(raw["repository"]),
            remote_url=str(raw["remote_url"]),
            workspace_path=str(raw["workspace_path"]),
            branch=str(raw["branch"]),
            base_sha=str(raw["base_sha"]),
            allowed_path_prefixes=tuple(str(p) for p in raw.get("allowed_path_prefixes", ())),
            gate_b_authorization=None if gb is None else GateBAuthorization.from_dict(gb),
        )


@dataclasses.dataclass(frozen=True)
class TrustedPublishResult:
    ok: bool
    card_key: str
    action: str
    pushed_sha: str | None
    pr_number: int | None
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "card_key": self.card_key,
            "action": self.action,
            "pushed_sha": self.pushed_sha,
            "pr_number": self.pr_number,
            "violations": list(self.violations),
        }


@dataclasses.dataclass(frozen=True)
class EphemeralInstallToken:
    token_id: str
    secret_value: str
    ttl_seconds: int


class InMemoryGitHubAppTokenProvider:
    """Short-lived single-use GitHub App installation token provider (never logs secret_value)."""

    def __init__(self, secret_value: str, ttl_seconds: int = 180) -> None:
        self._secret_value = secret_value
        self._ttl_seconds = int(ttl_seconds)
        self.active_tokens: dict[str, int] = {}
        self.mint_count = 0
        self.discard_count = 0

    def mint_short_lived_token(self, *, max_ttl_seconds: int) -> EphemeralInstallToken:
        ttl = min(self._ttl_seconds, max_ttl_seconds)
        tid = f"inst-tok-{uuid.uuid4().hex[:10]}"
        self.active_tokens[tid] = ttl
        self.mint_count += 1
        return EphemeralInstallToken(token_id=tid, secret_value=self._secret_value, ttl_seconds=ttl)

    def discard_token(self, token_id: str) -> None:
        if token_id in self.active_tokens:
            self.active_tokens.pop(token_id, None)
            self.discard_count += 1


class InMemoryTrustedPrAdapter:
    """Idempotent PR creation/update adapter used exclusively by the trusted publish step."""

    def __init__(self) -> None:
        self.prs: dict[int, dict[str, Any]] = {}
        self._next_pr = 300

    def ensure_pr(self, *, repository: str, branch: str, head_sha: str, card_key: str) -> int:
        for pr in self.prs.values():
            if pr["repository"] == repository and pr["branch"] == branch:
                pr["head_sha"] = head_sha
                return int(pr["pr_number"])
        num = self._next_pr
        self._next_pr += 1
        self.prs[num] = {
            "pr_number": num,
            "repository": repository,
            "branch": branch,
            "head_sha": head_sha,
            "card_key": card_key,
        }
        return num


class InMemoryTrustedCardCommentAdapter:
    """Upsertable Kaneo card rejection comment sink."""

    def __init__(self) -> None:
        self.comments: dict[str, list[dict[str, str]]] = {}
        self._seq = 0

    def upsert_comment(self, card_key: str, *, marker: str, body: str) -> str:
        bucket = self.comments.setdefault(card_key, [])
        for existing in bucket:
            if marker in existing["body"]:
                existing["body"] = body
                return existing["id"]
        self._seq += 1
        cid = f"kaneo-tp-{self._seq}"
        bucket.append({"id": cid, "body": body})
        return cid


class TrustedPushPublisherEngine:
    """Dedicated CI/CD trusted publisher validating sandbox commits before single-use token push."""

    def __init__(
        self,
        *,
        policy: TrustedPushPolicy,
        token_provider: InMemoryGitHubAppTokenProvider,
        pr_adapter: InMemoryTrustedPrAdapter,
        kaneo: InMemoryTrustedCardCommentAdapter,
        audit_log_path: pathlib.Path,
    ) -> None:
        self.policy = policy
        self._tokens = token_provider
        self._prs = pr_adapter
        self._kaneo = kaneo
        self._audit_path = pathlib.Path(audit_log_path)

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
            "details": json.loads(mask_secrets(_canonical_json(details))),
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
            timeout=60,
        )

    def _files_at_rev(self, workspace: pathlib.Path, rev: str, paths: Iterable[str], env: dict[str, str]) -> dict[str, str]:
        tree_list = set(
            self._run_git(workspace, ["ls-tree", "-r", "--name-only", rev], env=env).stdout.splitlines()
        )
        out: dict[str, str] = {}
        for rel in paths:
            if rel in tree_list:
                out[rel] = self._run_git(workspace, ["show", f"{rev}:{rel}"], env=env).stdout
        return out

    def _marker(self, card_key: str) -> str:
        return f"<!-- {self.policy.comment_marker_prefix}:{card_key} -->"

    def _post_rejection(self, card_key: str, branch: str, violations: list[str]) -> None:
        marker = self._marker(card_key)
        body = mask_secrets(
            "\n".join(
                [
                    marker,
                    f"### Trusted Publish Rejected — `{card_key}`",
                    f"- **Branch:** `{branch}`",
                    "- **Blocked Violations:**",
                    *[f"  - `{v}`" for v in violations],
                ]
            )
        )
        self._kaneo.upsert_comment(card_key, marker=marker, body=body)

    def validate_and_push(self, req: TrustedPublishRequest) -> TrustedPublishResult:
        if not self.policy.enabled:
            self._append_audit("publish_refused", {"card_key": req.card_key, "reason": "disabled"})
            return TrustedPublishResult(
                ok=False,
                card_key=req.card_key,
                action="refused_disabled",
                pushed_sha=None,
                pr_number=None,
                violations=("TRUSTED_PUSH_DISABLED_FAIL_CLOSED",),
            )

        ws = pathlib.Path(req.workspace_path)
        git_env = dict(self.policy.sanitized_git_env)
        head_sha = self._run_git(ws, ["rev-parse", "HEAD"], env=git_env).stdout.strip()

        violations: list[str] = []

        # 1. Scope check: branch naming, fast-forward ancestry, and declared path prefixes
        slug_underscore = req.card_key.lower().replace("-", "_")
        slug_hyphen = req.card_key.lower()
        if (
            req.branch in ("main", "master")
            or not any(req.branch.startswith(pref) for pref in self.policy.allowed_branch_prefixes)
            or (slug_underscore not in req.branch.lower() and slug_hyphen not in req.branch.lower())
        ):
            violations.append(f"BRANCH_NAMING_VIOLATION:{req.branch}")

        anc_base = self._run_git(
            ws,
            ["merge-base", "--is-ancestor", req.base_sha, head_sha],
            env=git_env,
            check=False,
        )
        if anc_base.returncode != 0:
            violations.append("NON_FAST_FORWARD_VIOLATION:base_not_ancestor")

        ls_rem = self._run_git(
            ws,
            ["ls-remote", req.remote_url, f"refs/heads/{req.branch}"],
            env=git_env,
        ).stdout.strip()
        if ls_rem:
            remote_sha = ls_rem.split()[0]
            anc_rem = self._run_git(
                ws,
                ["merge-base", "--is-ancestor", remote_sha, head_sha],
                env=git_env,
                check=False,
            )
            if anc_rem.returncode != 0:
                violations.append("NON_FAST_FORWARD_VIOLATION:remote_head_diverged")

        changed_paths = [
            ln.strip()
            for ln in self._run_git(ws, ["diff", "--name-only", f"{req.base_sha}..{head_sha}"], env=git_env).stdout.splitlines()
            if ln.strip()
        ]
        if req.allowed_path_prefixes:
            for rel in changed_paths:
                if not any(rel.startswith(pref) for pref in req.allowed_path_prefixes):
                    violations.append(f"OUT_OF_SCOPE_PATH_VIOLATION:{rel}")

        # 2. Secret scan across candidate diff
        diff_patch = self._run_git(ws, ["diff", f"{req.base_sha}..{head_sha}"], env=git_env).stdout
        for line in diff_patch.splitlines():
            if not line.startswith("+") or line.startswith("+++"):
                continue
            for pat in SECRET_SIGNATURES:
                if pat.search(line):
                    violations.append("SECRET_SCAN_VIOLATION:[REDACTED]")
                    break

        # 3. Test-integrity check across all touched or existing test files
        all_test_paths = set(
            p
            for p in self._run_git(ws, ["ls-tree", "-r", "--name-only", req.base_sha], env=git_env).stdout.splitlines()
            if _is_test_path(p)
        ) | {p for p in changed_paths if _is_test_path(p)}
        before_tests = self._files_at_rev(ws, req.base_sha, all_test_paths, git_env)
        after_tests = self._files_at_rev(ws, head_sha, all_test_paths, git_env)
        violations.extend(_verify_test_integrity(before_tests, after_tests))

        # 4. Gate B workflow / gate protection check
        gate_b_ok = (
            req.gate_b_authorization is not None
            and req.gate_b_authorization.approved is True
            and bool(req.gate_b_authorization.approval_id.strip())
            and req.gate_b_authorization.approver_role in GATE_B_ALLOWED_APPROVERS
        )
        for rel in changed_paths:
            if any(rel.startswith(prot) for prot in self.policy.protected_ci_paths) and not gate_b_ok:
                violations.append(f"GATE_B_AUTHORIZATION_REQUIRED:{rel}")

        if violations:
            self._post_rejection(req.card_key, req.branch, violations)
            self._append_audit(
                "publish_blocked",
                {"card_key": req.card_key, "branch": req.branch, "violations": violations},
            )
            return TrustedPublishResult(
                ok=False,
                card_key=req.card_key,
                action="blocked_validation",
                pushed_sha=None,
                pr_number=None,
                violations=tuple(violations),
            )

        # Mint short-lived GitHub App installation token ONLY inside trusted publish step and discard immediately
        tok = self._tokens.mint_short_lived_token(max_ttl_seconds=self.policy.token_ttl_max_seconds)
        try:
            push_env = dict(git_env)
            # Token stays strictly local to the ephemeral push execution and is never logged or returned
            push_env["GH_APP_EPHEMERAL_TOKEN_ID"] = tok.token_id
            self._run_git(
                ws,
                ["push", req.remote_url, f"{head_sha}:refs/heads/{req.branch}"],
                env=push_env,
            )
        finally:
            self._tokens.discard_token(tok.token_id)

        pr_num = self._prs.ensure_pr(
            repository=req.repository,
            branch=req.branch,
            head_sha=head_sha,
            card_key=req.card_key,
        )
        self._append_audit(
            "pushed_fast_forward",
            {
                "card_key": req.card_key,
                "branch": req.branch,
                "pushed_sha": head_sha,
                "pr_number": pr_num,
                "token_id": tok.token_id,
                "token_discarded": True,
            },
        )
        return TrustedPublishResult(
            ok=True,
            card_key=req.card_key,
            action="pushed_fast_forward",
            pushed_sha=head_sha,
            pr_number=pr_num,
        )


class TrustedPushActivities:
    """Trusted Temporal activity boundary executing pre-push checks and ephemeral-token push."""

    def __init__(self, engine: TrustedPushPublisherEngine) -> None:
        self._engine = engine

    @activity.defn(name="validate_and_push_commits")
    async def validate_and_push_commits(self, payload: dict[str, Any]) -> dict[str, Any]:
        req = TrustedPublishRequest.from_dict(payload)
        return self._engine.validate_and_push(req).to_dict()


@workflow.defn(name="TrustedPushPublisherWorkflow", sandboxed=False)
class TrustedPushPublisherWorkflow:
    """Deterministic Temporal workflow delegating publishing to the trusted CI/CD activity."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=3,
        )
        return await workflow.execute_activity(
            "validate_and_push_commits",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=60),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-219",
    "UC-PLT-103",
    "PLT-FS-54",
    "PLT-F148",
    "TrustedPushPublisherWorkflow",
    "SANDBOX_CREDENTIAL_LEAK_DETECTED",
    "SECRET_SCAN_VIOLATION",
    "GATE_B_AUTHORIZATION_REQUIRED",
    "CHIEF_TRUSTED_PUSH_TOKEN_TTL_MAX_S",
    "[REDACTED]",
)


def validate_trusted_push_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-219 adoption dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    for pat in SECRET_SIGNATURES:
        if pat.search(markdown_text):
            errors.append("secret leak violation: token-like pattern detected")
    return errors
