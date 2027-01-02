"""Function-level targeted fix workflow (PLT-217 / UC-PLT-101 / PLT-FS-52 / PLT-F146).

Restricts localized single-symbol bug fixes to the declared target function/method and explicit
helper allowlist:
- Enforces red-first TDD staging: requires pre-fix failing test proof (`RedTestProof`) against the
  unmodified base symbol and verifies via Python AST comparison that zero existing test functions
  were edited, skipped, or deleted;
- Deterministically compares base and head Python ASTs of production files (zero model calls):
  permits edits ONLY inside `target_symbol` and `allowed_helpers`, rejecting changes to any other
  module, top-level import, global assignment, class header/decorator, or unlisted sibling symbol;
- On out-of-scope production edits, halts immediately before pushing (`halted_out_of_scope`),
  records `out_of_scope_symbols`, and upserts one comment on the Kaneo card asking for a normal card;
- On missing red-first proof, existing-test tampering, or red regression checks, fails closed,
  opens or converts the PR to draft (`red_verification_draft_pr`), and upserts one `[REDACTED]`-masked
  failure comment on both the PR and Kaneo card;
- On green scope + green regression, opens one verified ready PR (`opened_verified_pr`) idempotently;
- Runs deterministically in Temporal (`FunctionTargetedFixWorkflow`) with hash-chained audit logging.
"""

from __future__ import annotations

import ast
import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
from typing import Any, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

GENESIS_HASH = "0" * 64
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)

REDACT_PATTERNS = (
    re.compile(r"(?:postgres(?:ql)?|mysql|redis|amqps?|mongodb(?:\+srv)?)://[^\s\"'<>]+", re.I),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"(?i)\b(?:token|api_key|apikey|password|passwd|secret)\s*=\s*[^\s,;\"')]+"),
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mask_secrets(text: str) -> str:
    masked = text
    for pat in REDACT_PATTERNS:
        masked = pat.sub("[REDACTED]", masked)
    return masked


def _node_dump(node: ast.AST) -> str:
    return ast.dump(node, include_attributes=False)


def _assign_target_name(stmt: ast.stmt, idx: int) -> str:
    if isinstance(stmt, ast.Assign) and stmt.targets:
        return ast.unparse(stmt.targets[0])
    if isinstance(stmt, ast.AnnAssign):
        return ast.unparse(stmt.target)
    if isinstance(stmt, ast.AugAssign):
        return ast.unparse(stmt.target)
    return f"<top_stmt_{idx}>"


def _extract_module_symbol_map(py_source: str) -> dict[str, str]:
    """Extract normalized AST dumps keyed by symbol / global / import / class header identifier."""
    tree = ast.parse(py_source)
    symbols: dict[str, str] = {}
    imports: list[str] = []

    for idx, stmt in enumerate(tree.body):
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            imports.append(_node_dump(stmt))
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols[stmt.name] = _node_dump(stmt)
        elif isinstance(stmt, ast.ClassDef):
            non_method_body = [
                b for b in stmt.body if not isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            header = ast.ClassDef(
                name=stmt.name,
                bases=stmt.bases,
                keywords=stmt.keywords,
                body=non_method_body,
                decorator_list=stmt.decorator_list,
                type_params=getattr(stmt, "type_params", []),
            )
            symbols[f"{stmt.name}.<class_header>"] = _node_dump(header)
            for item in stmt.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols[f"{stmt.name}.{item.name}"] = _node_dump(item)
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            # Module docstring
            symbols["<module_docstring>"] = _node_dump(stmt)
        else:
            tname = _assign_target_name(stmt, idx)
            symbols[tname] = _node_dump(stmt)

    symbols["<imports>"] = "|".join(imports)
    return symbols


def verify_python_ast_symbol_scope(
    *,
    target_module: str,
    target_symbol: str,
    allowed_helpers: tuple[str, ...],
    base_files: Mapping[str, str],
    head_files: Mapping[str, str],
) -> list[str]:
    """Return list of out-of-scope symbols or modules modified between base_files and head_files."""
    allowed = {target_symbol} | set(allowed_helpers)
    out_of_scope: list[str] = []

    all_paths = sorted(set(base_files.keys()) | set(head_files.keys()))
    for rel_path in all_paths:
        b_src = base_files.get(rel_path)
        h_src = head_files.get(rel_path)
        if b_src == h_src:
            continue
        if rel_path != target_module:
            out_of_scope.append(rel_path)
            continue
        if b_src is None or h_src is None:
            out_of_scope.append(rel_path)
            continue
        try:
            b_map = _extract_module_symbol_map(b_src)
            h_map = _extract_module_symbol_map(h_src)
        except SyntaxError:
            out_of_scope.append(f"{rel_path}:<syntax_error>")
            continue

        for sym in sorted(set(b_map.keys()) | set(h_map.keys())):
            if b_map.get(sym) != h_map.get(sym) and sym not in allowed:
                out_of_scope.append(sym)

    return out_of_scope


def verify_existing_tests_unmodified(
    *,
    base_test_files: Mapping[str, str],
    head_test_files: Mapping[str, str],
) -> list[str]:
    """Ensure every pre-existing `test_*` function in base_test_files is unchanged in head_test_files."""
    violations: list[str] = []
    for rel_path, b_src in sorted(base_test_files.items()):
        if not b_src.strip():
            continue
        if rel_path not in head_test_files:
            violations.append(f"EXISTING_TEST_MODIFIED_FORBIDDEN:{rel_path}:deleted_file")
            continue
        b_tree = ast.parse(b_src)
        h_tree = ast.parse(head_test_files[rel_path])
        b_funcs = {
            n.name: _node_dump(n)
            for n in b_tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")
        }
        h_funcs = {
            n.name: _node_dump(n)
            for n in h_tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")
        }
        for fn_name, b_dump in sorted(b_funcs.items()):
            if fn_name not in h_funcs or h_funcs[fn_name] != b_dump:
                violations.append(f"EXISTING_TEST_MODIFIED_FORBIDDEN:{rel_path}::{fn_name}")
    return violations


@dataclasses.dataclass(frozen=True)
class TargetedFixPolicy:
    enabled: bool
    card_id: str
    max_helpers: int
    max_model_calls: int
    max_tokens: int
    comment_marker_prefix: str
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, env_cfg: Mapping[str, Any]) -> "TargetedFixPolicy":
        return cls(
            enabled=bool(env_cfg["enabled"]),
            card_id=str(env_cfg["card_id"]),
            max_helpers=int(env_cfg["max_helpers"]),
            max_model_calls=int(env_cfg["max_model_calls"]),
            max_tokens=int(env_cfg["max_tokens"]),
            comment_marker_prefix=str(env_cfg["comment_marker_prefix"]),
            workflow_id_pattern=str(env_cfg["workflow_id_pattern"]),
        )


@dataclasses.dataclass(frozen=True)
class RedTestProof:
    new_test_name: str
    failed_against_base: bool
    red_commit_sha: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "RedTestProof":
        return cls(
            new_test_name=str(raw["new_test_name"]),
            failed_against_base=bool(raw["failed_against_base"]),
            red_commit_sha=str(raw["red_commit_sha"]),
        )


@dataclasses.dataclass(frozen=True)
class TargetedFixAttempt:
    card_key: str
    repository: str
    branch: str
    target_module: str
    target_symbol: str
    allowed_helpers: tuple[str, ...]
    base_production_files: Mapping[str, str]
    head_production_files: Mapping[str, str]
    base_test_files: Mapping[str, str]
    head_test_files: Mapping[str, str]
    red_test_proof: RedTestProof | None
    green_commit_sha: str | None
    regression_passed: bool
    failing_checks: tuple[str, ...] = ()
    model_calls_used: int = 1
    tokens_used: int = 10000

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_key": self.card_key,
            "repository": self.repository,
            "branch": self.branch,
            "target_module": self.target_module,
            "target_symbol": self.target_symbol,
            "allowed_helpers": list(self.allowed_helpers),
            "base_production_files": dict(self.base_production_files),
            "head_production_files": dict(self.head_production_files),
            "base_test_files": dict(self.base_test_files),
            "head_test_files": dict(self.head_test_files),
            "red_test_proof": None if self.red_test_proof is None else self.red_test_proof.to_dict(),
            "green_commit_sha": self.green_commit_sha,
            "regression_passed": self.regression_passed,
            "failing_checks": list(self.failing_checks),
            "model_calls_used": self.model_calls_used,
            "tokens_used": self.tokens_used,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TargetedFixAttempt":
        proof_raw = raw.get("red_test_proof")
        return cls(
            card_key=str(raw["card_key"]),
            repository=str(raw["repository"]),
            branch=str(raw["branch"]),
            target_module=str(raw["target_module"]),
            target_symbol=str(raw["target_symbol"]),
            allowed_helpers=tuple(str(h) for h in raw.get("allowed_helpers", ())),
            base_production_files=dict(raw.get("base_production_files", {})),
            head_production_files=dict(raw.get("head_production_files", {})),
            base_test_files=dict(raw.get("base_test_files", {})),
            head_test_files=dict(raw.get("head_test_files", {})),
            red_test_proof=None if proof_raw is None else RedTestProof.from_dict(proof_raw),
            green_commit_sha=None if raw.get("green_commit_sha") is None else str(raw["green_commit_sha"]),
            regression_passed=bool(raw["regression_passed"]),
            failing_checks=tuple(str(c) for c in raw.get("failing_checks", ())),
            model_calls_used=int(raw.get("model_calls_used", 1)),
            tokens_used=int(raw.get("tokens_used", 10000)),
        )


@dataclasses.dataclass(frozen=True)
class TargetedFixResult:
    ok: bool
    card_key: str
    action: str
    pr_number: int | None
    out_of_scope_symbols: tuple[str, ...] = ()
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "card_key": self.card_key,
            "action": self.action,
            "pr_number": self.pr_number,
            "out_of_scope_symbols": list(self.out_of_scope_symbols),
            "violations": list(self.violations),
        }


class InMemoryTargetedFixPrAdapter:
    """In-memory PR boundary supporting idempotent ready/draft PR creation and marker comments."""

    def __init__(self) -> None:
        self.prs: dict[int, dict[str, Any]] = {}
        self._next_pr = 200
        self._next_comment = 1

    def find_pr(self, repository: str, branch: str) -> dict[str, Any] | None:
        for pr in self.prs.values():
            if pr["repository"] == repository and pr["branch"] == branch:
                return pr
        return None

    def ensure_pr(self, *, repository: str, branch: str, title: str, draft: bool) -> int:
        existing = self.find_pr(repository, branch)
        if existing is not None:
            existing["draft"] = bool(draft)
            return int(existing["pr_number"])
        num = self._next_pr
        self._next_pr += 1
        self.prs[num] = {
            "pr_number": num,
            "repository": repository,
            "branch": branch,
            "title": title,
            "draft": bool(draft),
            "comments": [],
        }
        return num

    def upsert_comment(self, pr_number: int, *, marker: str, body: str) -> str:
        bucket = self.prs[pr_number]["comments"]
        for existing in bucket:
            if marker in existing["body"]:
                existing["body"] = body
                return existing["id"]
        cid = f"pr-c-{self._next_comment}"
        self._next_comment += 1
        bucket.append({"id": cid, "body": body})
        return cid


class InMemoryTargetedFixCardAdapter:
    """In-memory Kaneo card comment boundary supporting deterministic marker upserts."""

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
        cid = f"card-c-{self._seq}"
        bucket.append({"id": cid, "body": body})
        return cid


class FunctionTargetedFixEngine:
    """Deterministic engine enforcing red-first TDD, AST symbol scope, and draft-PR failure visibility."""

    def __init__(
        self,
        *,
        policy: TargetedFixPolicy,
        github: InMemoryTargetedFixPrAdapter,
        kaneo: InMemoryTargetedFixCardAdapter,
        audit_log_path: pathlib.Path,
    ) -> None:
        self.policy = policy
        self._gh = github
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

    def _marker(self, card_key: str) -> str:
        return f"<!-- {self.policy.comment_marker_prefix}:{card_key} -->"

    def execute_targeted_fix(self, attempt: TargetedFixAttempt) -> TargetedFixResult:
        if not self.policy.enabled:
            self._append_audit("targeted_fix_refused", {"card_key": attempt.card_key, "reason": "disabled"})
            return TargetedFixResult(
                ok=False,
                card_key=attempt.card_key,
                action="refused_disabled",
                pr_number=None,
                violations=("TARGETED_FIX_DISABLED_FAIL_CLOSED",),
            )

        budget_violations: list[str] = []
        if len(attempt.allowed_helpers) > self.policy.max_helpers:
            budget_violations.append(
                f"HELPER_ALLOWLIST_CAP_EXCEEDED:{len(attempt.allowed_helpers)}>{self.policy.max_helpers}"
            )
        if attempt.model_calls_used > self.policy.max_model_calls or attempt.tokens_used > self.policy.max_tokens:
            budget_violations.append(
                f"MODEL_BUDGET_EXCEEDED:calls={attempt.model_calls_used},tokens={attempt.tokens_used}"
            )
        if budget_violations:
            self._append_audit(
                "targeted_fix_refused_budget",
                {"card_key": attempt.card_key, "violations": budget_violations},
            )
            return TargetedFixResult(
                ok=False,
                card_key=attempt.card_key,
                action="refused_budget",
                pr_number=None,
                violations=tuple(budget_violations),
            )

        marker = self._marker(attempt.card_key)

        # 1. Deterministic Python AST scope check first (blocks push immediately if out of scope)
        out_of_scope = verify_python_ast_symbol_scope(
            target_module=attempt.target_module,
            target_symbol=attempt.target_symbol,
            allowed_helpers=attempt.allowed_helpers,
            base_files=attempt.base_production_files,
            head_files=attempt.head_production_files,
        )
        if out_of_scope:
            scope_body = mask_secrets(
                "\n".join(
                    [
                        marker,
                        f"### Targeted Fix Halted — `{attempt.card_key}`",
                        f"- **Target Symbol:** `{attempt.target_symbol}` (`{attempt.target_module}`)",
                        f"- **Out-of-Scope Symbols:** {', '.join(f'`{s}`' for s in out_of_scope)}",
                        "- **Action Required:** Fix exceeds single-function scope; please open a normal card.",
                    ]
                )
            )
            self._kaneo.upsert_comment(attempt.card_key, marker=marker, body=scope_body)
            self._append_audit(
                "halted_out_of_scope",
                {"card_key": attempt.card_key, "out_of_scope_symbols": out_of_scope},
            )
            return TargetedFixResult(
                ok=False,
                card_key=attempt.card_key,
                action="halted_out_of_scope",
                pr_number=None,
                out_of_scope_symbols=tuple(out_of_scope),
                violations=tuple(f"OUT_OF_SCOPE_SYMBOL:{s}" for s in out_of_scope),
            )

        # 2. Red-first TDD proof & existing-test immutability check + full regression gate
        gate_violations: list[str] = []
        if (
            attempt.red_test_proof is None
            or not attempt.red_test_proof.failed_against_base
            or not attempt.red_test_proof.new_test_name.strip()
            or not attempt.red_test_proof.red_commit_sha.strip()
        ):
            gate_violations.append("MISSING_RED_FIRST_PROOF")

        gate_violations.extend(
            verify_existing_tests_unmodified(
                base_test_files=attempt.base_test_files,
                head_test_files=attempt.head_test_files,
            )
        )

        if not attempt.regression_passed:
            if attempt.failing_checks:
                for chk in attempt.failing_checks:
                    gate_violations.append(f"REGRESSION_RED:{mask_secrets(chk)}")
            else:
                gate_violations.append("REGRESSION_RED:cumulative-regression")

        if gate_violations:
            pr_num: int | None = None
            if attempt.green_commit_sha:
                pr_num = self._gh.ensure_pr(
                    repository=attempt.repository,
                    branch=attempt.branch,
                    title=f"draft({attempt.card_key.lower()}): targeted fix verification red for {attempt.target_symbol}",
                    draft=True,
                )
            fail_body = mask_secrets(
                "\n".join(
                    [
                        marker,
                        f"### Targeted Fix Verification Red — `{attempt.card_key}`",
                        f"- **Target Symbol:** `{attempt.target_symbol}`",
                        f"- **Commit:** `{attempt.green_commit_sha or 'no commit produced'}`",
                        "- **Violations:**",
                        *[f"  - `{v}`" for v in gate_violations],
                    ]
                )
            )
            if pr_num is not None:
                self._gh.upsert_comment(pr_num, marker=marker, body=fail_body)
            self._kaneo.upsert_comment(attempt.card_key, marker=marker, body=fail_body)
            self._append_audit(
                "red_verification_draft_pr",
                {"card_key": attempt.card_key, "pr_number": pr_num, "violations": gate_violations},
            )
            return TargetedFixResult(
                ok=False,
                card_key=attempt.card_key,
                action="red_verification_draft_pr",
                pr_number=pr_num,
                violations=tuple(gate_violations),
            )

        # 3. All checks green -> open verified ready pull request
        pr_num = self._gh.ensure_pr(
            repository=attempt.repository,
            branch=attempt.branch,
            title=f"fix({attempt.card_key.lower()}): targeted fix on {attempt.target_symbol}",
            draft=False,
        )
        self._append_audit(
            "opened_verified_pr",
            {
                "card_key": attempt.card_key,
                "pr_number": pr_num,
                "target_symbol": attempt.target_symbol,
                "red_commit": attempt.red_test_proof.red_commit_sha if attempt.red_test_proof else "",
                "green_commit": attempt.green_commit_sha,
            },
        )
        return TargetedFixResult(
            ok=True,
            card_key=attempt.card_key,
            action="opened_verified_pr",
            pr_number=pr_num,
        )


class FunctionTargetedFixActivities:
    """Temporal activities wrapping deterministic targeted-fix scope and gate verification."""

    def __init__(self, engine: FunctionTargetedFixEngine) -> None:
        self._engine = engine

    @activity.defn(name="execute_targeted_fix_attempt")
    async def execute_targeted_fix_attempt(self, payload: dict[str, Any]) -> dict[str, Any]:
        attempt = TargetedFixAttempt.from_dict(payload)
        return self._engine.execute_targeted_fix(attempt).to_dict()


@workflow.defn(name="FunctionTargetedFixWorkflow", sandboxed=False)
class FunctionTargetedFixWorkflow:
    """Deterministic Temporal workflow orchestrating single-symbol targeted fix verification."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=3,
        )
        return await workflow.execute_activity(
            "execute_targeted_fix_attempt",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=60),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-217",
    "UC-PLT-101",
    "PLT-FS-52",
    "PLT-F146",
    "FunctionTargetedFixWorkflow",
    "verify_python_ast_symbol_scope",
    "halted_out_of_scope",
    "MISSING_RED_FIRST_PROOF",
    "normal card",
    "CHIEF_TARGETED_FIX_MAX_HELPERS",
    "[REDACTED]",
)


def validate_targeted_fix_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-217 adoption dossier completeness and strict anonymity."""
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
