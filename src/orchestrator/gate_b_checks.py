"""Gate B preflight against the base branch's required checks and error classification."""
from __future__ import annotations

import hashlib
import re
import json
import subprocess
from typing import Any, Callable, Mapping
from urllib.parse import quote

from .mask import mask as _mask

_QUERY = """
query($owner:String!, $name:String!, $number:Int!, $head:String!, $cursor:String) {
 repository(owner:$owner, name:$name) {
  pullRequest(number:$number) {
   headRefOid baseRefName mergeable mergeStateStatus
   baseRef {
    branchProtectionRule {
     requiresStatusChecks requiresStrictStatusChecks requiredStatusCheckContexts
     requiredStatusChecks { context app { databaseId } }
    }
    refUpdateRule { requiredStatusCheckContexts }
    rules(first:100) {
     pageInfo { hasNextPage }
     nodes { type parameters {
      ... on RequiredStatusChecksParameters {
       strictRequiredStatusChecksPolicy
       requiredStatusChecks { context integrationId }
      }
     } }
    }
    comparison: compare(headRef:$head) { behindBy }
   }
  }
  object(expression:$head) {
   ... on Commit {
    oid
    statusCheckRollup {
     contexts(first:100, after:$cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
       __typename
       ... on CheckRun { databaseId name status conclusion checkSuite { app { databaseId } } }
       ... on StatusContext { context state }
      }
     }
    }
   }
  }
 }
}
"""


_HTTP_5XX = re.compile(
    r"(?:\bhttp(?:/\d(?:\.\d)?)?\s*[:=]?\s*5\d\d\b|\b(?:status(?:_code)?|code)\s*[:=]?\s*5\d\d\b|"
    r"\b5\d\d\s+(?:internal server error|bad gateway|service unavailable|gateway timeout)\b)",
    re.IGNORECASE,
)
_HTTP_TIMEOUT = re.compile(r"\bhttp\s*408\b", re.IGNORECASE)
_TRANSIENT_TEXT = (
    "timed out",
    "timeout",
    "internal server error",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "connection reset",
    "connection refused",
    "connection aborted",
    "unexpected eof",
    "tls handshake",
    "temporary failure in name resolution",
    "network is unreachable",
    "i/o timeout",
)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def is_transient_gate_b_error(exc: BaseException) -> bool:
    """Only server errors, timeouts and interrupted connections are retried by Temporal."""
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired, ConnectionError)):
        return True
    text = str(exc).lower()
    # A permanent 4xx response wins over any incidental wording in its body.
    m = re.search(r"\bhttp(?:/\d(?:\.\d)?)?\s*[:=]?\s*([45]\d\d)\b", text)
    if m:
        code = int(m.group(1))
        return code >= 500 or code == 408
    if _HTTP_5XX.search(text) or _HTTP_TIMEOUT.search(text):
        return True
    return any(tok in text for tok in _TRANSIENT_TEXT)


def listed_check_fingerprint(pr: Mapping[str, Any]) -> str:
    return fingerprint(
        {
            "ci_status": pr.get("ci_status"),
            "mergeable": pr.get("mergeable"),
            "checks": pr.get("check_state") or [],
        }
    )


def normalize_listed_checks(checks: list[Mapping[str, Any]]) -> list[list[str]]:
    return sorted(
        [
            [
                str(c.get("name") or c.get("context") or ""),
                str(c.get("status") or ""),
                str(c.get("conclusion") or c.get("state") or ""),
            ]
            for c in checks
        ]
    )


def _app(value: Any) -> int | None:
    if value is None:
        return None
    n = int(value)
    return n if n > 0 else None


def gh_required_check_snapshot(
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    gh_app_bin: str,
    runner: Callable[..., tuple[int, str, str]],
) -> dict[str, Any]:
    """Read base-branch requirements and the actual checks on the PR head in one GraphQL request."""
    owner, name = repo.split("/", 1)

    def call(args: list[str]) -> Any:
        rc, out, err = runner([gh_app_bin, "api", *args], timeout=30)
        if rc != 0:
            raise RuntimeError(_mask(f"gh required checks failed for {repo}#{pr_number}: {err or out}"))
        try:
            data = json.loads(out)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"gh required checks returned invalid JSON for {repo}#{pr_number}") from exc
        if isinstance(data, dict) and data.get("errors"):
            raise RuntimeError(_mask(f"gh required checks failed for {repo}#{pr_number}: {json.dumps(data['errors'])}"))
        return data

    contexts: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        args = [
            "graphql", "-f", f"query={_QUERY}",
            "-f", f"owner={owner}", "-f", f"name={name}",
            "-F", f"number={int(pr_number)}", "-f", f"head={head_sha}",
        ]
        if cursor is not None:
            args += ["-f", f"cursor={cursor}"]
        data = call(args)
        repository = ((data or {}).get("data") or {}).get("repository") or {}
        pull = repository.get("pullRequest")
        if not isinstance(pull, dict):
            raise RuntimeError(f"gh required checks failed for {repo}#{pr_number}: pull request not found")
        if str(pull.get("headRefOid") or "") != head_sha:
            live = str(pull.get("headRefOid") or "")
            return {
                "head_sha": live,
                "fingerprint": fingerprint({"live_head": live}),
                "problems": [f"head_sha_drifted: expected {head_sha}, live {live}"],
                "code": "head_sha_drifted",
            }
        commit = repository.get("object") or {}
        rollup = commit.get("statusCheckRollup") or {}
        connection = rollup.get("contexts") or {}
        contexts.extend(c for c in (connection.get("nodes") or []) if isinstance(c, dict))
        page = connection.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        cursor = str(page.get("endCursor") or "")
        if not cursor or cursor in seen:
            raise RuntimeError(f"gh required checks failed for {repo}#{pr_number}: invalid pagination")
        seen.add(cursor)

    base_name = str(pull.get("baseRefName") or "")
    base = pull.get("baseRef")
    if not isinstance(base, dict):
        raise RuntimeError(f"gh required checks failed for {repo}#{pr_number}: base branch not found")

    required: set[tuple[str, int | None]] = set()
    strict = False

    def add(context: Any, app: Any = None) -> None:
        if context:
            required.add((str(context), _app(app)))

    protection = base.get("branchProtectionRule") or {}
    if protection.get("requiresStatusChecks"):
        pinned = protection.get("requiredStatusChecks") or []
        pinned_names: set[str] = set()
        for item in pinned:
            ctx = str(item.get("context") or "")
            pinned_names.add(ctx)
            add(ctx, (item.get("app") or {}).get("databaseId"))
        for ctx in protection.get("requiredStatusCheckContexts") or []:
            if ctx not in pinned_names:
                add(ctx)
        strict = bool(protection.get("requiresStrictStatusChecks"))

    def add_rule(rule: Mapping[str, Any]) -> None:
        nonlocal strict
        if str(rule.get("type") or "").lower() != "required_status_checks":
            return
        params = rule.get("parameters") or {}
        strict = strict or bool(params.get("strictRequiredStatusChecksPolicy") or params.get("strict_required_status_checks_policy"))
        for item in params.get("requiredStatusChecks") or params.get("required_status_checks") or []:
            add(item.get("context"), item.get("integrationId", item.get("integration_id")))

    rules = base.get("rules") or {}
    for rule in rules.get("nodes") or []:
        if isinstance(rule, dict):
            add_rule(rule)
    if (rules.get("pageInfo") or {}).get("hasNextPage"):
        rest_rules = call([f"repos/{repo}/rules/branches/{quote(base_name, safe='')}"])
        for rule in rest_rules or []:
            add_rule(rule)

    known = {ctx for ctx, _ in required}
    for ctx in (base.get("refUpdateRule") or {}).get("requiredStatusCheckContexts") or []:
        if ctx not in known:
            add(ctx)

    commit_ok = str((repository.get("object") or {}).get("oid") or "") == head_sha
    problems: list[str] = []
    code = "required_checks_not_green"
    check_state: list[list[Any]] = []

    runs: list[dict[str, Any]] = []
    statuses: list[dict[str, Any]] = []
    for c in contexts:
        if c.get("__typename") == "CheckRun":
            run_app = ((c.get("checkSuite") or {}).get("app") or {}).get("databaseId")
            runs.append({**c, "_app": _app(run_app)})
            check_state.append(["check", c.get("name"), c.get("status"), c.get("conclusion"), _app(run_app)])
        elif c.get("__typename") == "StatusContext":
            statuses.append(c)
            check_state.append(["status", c.get("context"), c.get("state")])

    required_list = sorted([[ctx, app] for ctx, app in required], key=lambda x: (str(x[0]), x[1] or 0))
    for ctx, app in required_list:
        matching_runs = [
            r for r in runs
            if r.get("name") == ctx and (app is None or r.get("_app") == app)
        ]
        matching_status = [s for s in statuses if app is None and s.get("context") == ctx]
        observed: list[str] = []
        if matching_runs:
            latest = max(matching_runs, key=lambda r: int(r.get("databaseId") or 0))
            status = str(latest.get("status") or "").upper()
            conclusion = str(latest.get("conclusion") or "").upper()
            observed.append(conclusion.lower() if status == "COMPLETED" and conclusion else (status.lower() or "pending"))
        for s in matching_status:
            observed.append(str(s.get("state") or "pending").lower())
        if not observed or not commit_ok:
            problems.append(f"{ctx}=missing")
        elif not any(state in ("success", "neutral", "skipped") for state in observed):
            problems.append(f"{ctx}={','.join(observed)}")
        elif any(state not in ("success", "neutral", "skipped") for state in observed):
            # Conflicting latest results for the same required context are not green.
            problems.append(f"{ctx}={','.join(observed)}")

    behind = int((base.get("comparison") or {}).get("behindBy") or 0)
    if strict and behind > 0:
        if not problems:
            code = "branch_behind"
        problems.append(f"branch is {behind} commit(s) behind {base_name}; strict required checks need an up-to-date branch")
    if str(pull.get("mergeable") or "").upper() == "CONFLICTING":
        if not problems:
            code = "not_mergeable"
        problems.append("pull request has merge conflicts")

    fp = fingerprint(
        {
            "base": base_name,
            "required": required_list,
            "strict": strict,
            "checks": sorted(check_state, key=lambda x: json.dumps(x, default=str)),
        }
    )
    return {"head_sha": head_sha, "fingerprint": fp, "problems": problems, "code": code, "required": required_list}
