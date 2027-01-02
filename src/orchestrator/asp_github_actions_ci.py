"""[TEST-P1-22] Api-Souq-Plus GitHub Actions CI & registry contract gate
(PLT-95 / UC-PLT-45 / PLT-FS-10 / PLT-F67; pairs with PLT-69, PLT-71, PLT-72, PLT-75).

Provides:
1. Deterministic GitHub Actions CI workflow generator (`render_asp_registry_ci_workflow`) producing
   the SHA-pinned, free self-hosted `registry / validate-and-build` pull-request check running
   existing unit tests (`>= 85%` coverage) and the API/Event/MCP registry contract gate;
2. Registry manifest & OpenAPI 3.1 breaking-change evaluator (`evaluate_registry_contract_bundle`)
   checking Draft 2020-12 manifest completeness, PLT-80 `exposure: public` hold rules, and
   unversioned operation removals;
3. Workflow security & ruleset check verifier (`evaluate_asp_pr_ci_gate`) rejecting
   `pull_request_target`, mutable Action tags, write permissions, paid hosted runners, bypass flags,
   missing required ruleset status check, failing tests/coverage, or unapproved live pushes
   (`ASP_OWNER_PUSH_APPROVAL_PENDING` while `owner_push_approved` is false);
4. Deterministic Temporal workflow (`AspGitHubActionsCiWorkflow`) and hash-chained audit trail.
"""

from __future__ import annotations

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
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.[A-Za-z]{2,}", re.I)
USES_RE = re.compile(r"(?m)^\s*(?:-\s*)?uses:\s*['\"]?([^'\"\s#]+)['\"]?")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
REQUIRED_MANIFEST_FIELDS = ("schemaVersion", "serviceId", "ownerRole", "exposure", "version", "contracts")


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _major_version(ver_str: str) -> int:
    head = str(ver_str).strip().lstrip("vV").split(".", 1)[0]
    try:
        return int(head)
    except ValueError:
        return 0


@dataclasses.dataclass(frozen=True)
class AspCiGatePolicy:
    enabled: bool
    card_id: str
    owner_push_approved: bool
    required_check_name: str
    min_coverage_pct: float
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, env_cfg: Mapping[str, Any]) -> "AspCiGatePolicy":
        return cls(
            enabled=bool(env_cfg["enabled"]),
            card_id=str(env_cfg["card_id"]),
            owner_push_approved=bool(env_cfg["owner_push_approved"]),
            required_check_name=str(env_cfg["required_check_name"]),
            min_coverage_pct=float(env_cfg["min_coverage_pct"]),
            workflow_id_pattern=str(env_cfg["workflow_id_pattern"]),
        )


@dataclasses.dataclass(frozen=True)
class AspPrCiSnapshot:
    ci_workflow_text: str
    ruleset_required_checks: tuple[str, ...]
    tests_passed: bool
    measured_coverage_pct: float
    manifest: Mapping[str, Any]
    base_openapi: Mapping[str, Any]
    head_openapi: Mapping[str, Any]
    live_push_requested: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ci_workflow_text": self.ci_workflow_text,
            "ruleset_required_checks": list(self.ruleset_required_checks),
            "tests_passed": self.tests_passed,
            "measured_coverage_pct": self.measured_coverage_pct,
            "manifest": dict(self.manifest),
            "base_openapi": dict(self.base_openapi),
            "head_openapi": dict(self.head_openapi),
            "live_push_requested": self.live_push_requested,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "AspPrCiSnapshot":
        return cls(
            ci_workflow_text=str(raw["ci_workflow_text"]),
            ruleset_required_checks=tuple(str(c) for c in raw.get("ruleset_required_checks", ())),
            tests_passed=bool(raw["tests_passed"]),
            measured_coverage_pct=float(raw["measured_coverage_pct"]),
            manifest=dict(raw.get("manifest", {})),
            base_openapi=dict(raw.get("base_openapi", {})),
            head_openapi=dict(raw.get("head_openapi", {})),
            live_push_requested=bool(raw.get("live_push_requested", False)),
        )


@dataclasses.dataclass(frozen=True)
class AspPrCiEvaluation:
    ok: bool
    required_check_verified: bool
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "required_check_verified": self.required_check_verified,
            "violations": list(self.violations),
        }


def render_asp_registry_ci_workflow(*, policy: AspCiGatePolicy) -> str:
    """Render `.github/workflows/registry-ci.yml` producing `registry / validate-and-build`."""
    return (
        "name: registry\n"
        "on:\n"
        "  pull_request:\n"
        "    branches: [main]\n"
        "  push:\n"
        "    branches: [main]\n"
        "permissions:\n"
        "  contents: read\n"
        "concurrency:\n"
        "  group: asp-registry-ci-${{ github.ref }}\n"
        "  cancel-in-progress: true\n"
        "jobs:\n"
        "  validate-and-build:\n"
        '    runs-on: ["self-hosted", "copur-free", "linux", "arm64"]\n'
        "    steps:\n"
        "      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683\n"
        "      - name: Run unit tests and coverage threshold\n"
        f"        run: npm test -- --coverage --coverageThreshold='{{\"global\":{{\"lines\":{policy.min_coverage_pct:.0f}}}}}'\n"
        "      - name: Run API registry manifest and breaking-change contract gate\n"
        "        run: npm run registry:contract-gate\n"
        "      - name: Publish registry CI summary\n"
        '        run: echo "### Registry CI & Contract Gate Passed" >> "$GITHUB_STEP_SUMMARY"\n'
    )


def _extract_openapi_ops(spec: Mapping[str, Any]) -> set[str]:
    ops: set[str] = set()
    paths = spec.get("paths") or {}
    if isinstance(paths, Mapping):
        for p, item in paths.items():
            if isinstance(item, Mapping):
                for method in item:
                    if str(method).lower() in HTTP_METHODS:
                        ops.add(f"{str(method).upper()} {p}")
    return ops


def evaluate_registry_contract_bundle(
    *,
    manifest: Mapping[str, Any],
    base_openapi: Mapping[str, Any],
    head_openapi: Mapping[str, Any],
) -> list[str]:
    violations: list[str] = []
    for req_key in REQUIRED_MANIFEST_FIELDS:
        val = manifest.get(req_key)
        if val is None or (isinstance(val, (str, list, tuple)) and len(val) == 0):
            violations.append(f"MANIFEST_MISSING_FIELD:{req_key}")

    if str(manifest.get("exposure", "")).strip().lower() == "public":
        violations.append("PUBLIC_EXPOSURE_REQUIRES_HOLD")

    head_ver = str(head_openapi.get("openapi", ""))
    if not head_ver.startswith("3.1"):
        violations.append(f"OPENAPI_31_REQUIRED:got={head_ver}")

    base_ops = _extract_openapi_ops(base_openapi)
    head_ops = _extract_openapi_ops(head_openapi)
    removed_ops = sorted(base_ops - head_ops)

    if removed_ops:
        b_major = _major_version(str((base_openapi.get("info") or {}).get("version", "0.0.0")))
        h_major = _major_version(str((head_openapi.get("info") or {}).get("version", "0.0.0")))
        has_migration = bool(str(manifest.get("migrationNote", "")).strip())
        if h_major <= b_major or not has_migration:
            for op in removed_ops:
                violations.append(f"BREAKING_OPENAPI_OPERATION_REMOVED:{op}")

    return violations


def _append_audit(audit_path: pathlib.Path, action: str, details: dict[str, Any]) -> None:
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    prev_hash = GENESIS_HASH
    if audit_path.is_file():
        lines = [ln for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            prev_hash = json.loads(lines[-1]).get("entry_hash", GENESIS_HASH)
    entry: dict[str, Any] = {
        "action": action,
        "card_id": "PLT-95",
        "details": details,
        "prev_hash": prev_hash,
    }
    entry["entry_hash"] = _sha256_text(_canonical_json(entry))
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(_canonical_json(entry) + "\n")


def verify_asp_ci_audit_chain(audit_path: pathlib.Path) -> list[str]:
    if not audit_path.is_file():
        return []
    errors: list[str] = []
    expected_prev = GENESIS_HASH
    for idx, raw in enumerate(audit_path.read_text(encoding="utf-8").splitlines(), start=1):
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


def evaluate_asp_pr_ci_gate(
    *,
    policy: AspCiGatePolicy,
    snapshot: AspPrCiSnapshot,
    audit_log_path: pathlib.Path,
) -> AspPrCiEvaluation:
    if not policy.enabled:
        _append_audit(audit_log_path, "asp_ci_refused", {"reason": "disabled"})
        return AspPrCiEvaluation(
            ok=False,
            required_check_verified=False,
            violations=("ASP_CI_DISABLED_FAIL_CLOSED",),
        )

    violations: list[str] = []
    if snapshot.live_push_requested and not policy.owner_push_approved:
        violations.append("ASP_OWNER_PUSH_APPROVAL_PENDING")

    wf = snapshot.ci_workflow_text
    if "pull_request_target" in wf:
        violations.append("PULL_REQUEST_TARGET_FORBIDDEN")
    if "pull_request:" not in wf:
        violations.append("PR_TRIGGER_MISSING")
    if "contents: write" in wf or "pull-requests: write" in wf:
        violations.append("OVERPRIVILEGED_WORKFLOW_PERMISSIONS")
    if "continue-on-error: true" in wf or "--no-verify" in wf:
        violations.append("CI_BYPASS_FORBIDDEN")
    if any(lbl in wf for lbl in ("ubuntu-", "macos-", "windows-")) and "self-hosted" not in wf:
        violations.append("PAID_HOSTED_RUNNER_FORBIDDEN")

    for m in USES_RE.finditer(wf):
        ref_str = m.group(1)
        if ref_str.startswith("./"):
            continue
        if "@" not in ref_str or not HEX40_RE.match(ref_str.split("@", 1)[1]):
            violations.append(f"GITHUB_ACTION_NOT_SHA_PINNED:{ref_str}")

    check_ok = policy.required_check_name in snapshot.ruleset_required_checks
    if not check_ok:
        violations.append(f"REQUIRED_STATUS_CHECK_MISSING_FROM_RULESET:{policy.required_check_name}")

    if not snapshot.tests_passed:
        violations.append("ASP_UNIT_TESTS_FAILED")
    if snapshot.measured_coverage_pct < policy.min_coverage_pct:
        violations.append(
            f"ASP_COVERAGE_BELOW_THRESHOLD:{snapshot.measured_coverage_pct:.2f}<{policy.min_coverage_pct:.2f}"
        )

    violations.extend(
        evaluate_registry_contract_bundle(
            manifest=snapshot.manifest,
            base_openapi=snapshot.base_openapi,
            head_openapi=snapshot.head_openapi,
        )
    )

    ok = len(violations) == 0
    _append_audit(
        audit_log_path,
        "asp_ci_evaluated",
        {"ok": ok, "required_check_verified": check_ok, "violations": violations},
    )
    return AspPrCiEvaluation(
        ok=ok,
        required_check_verified=check_ok,
        violations=tuple(violations),
    )


class AspGitHubActionsCiActivities:
    """Temporal activities running Api-Souq-Plus PR CI and registry contract gate verification."""

    def __init__(self, *, policy: AspCiGatePolicy, audit_log_path: pathlib.Path) -> None:
        self._policy = policy
        self._audit_path = pathlib.Path(audit_log_path)

    @activity.defn(name="evaluate_asp_ci_gate")
    async def evaluate_asp_ci_gate(self, payload: dict[str, Any]) -> dict[str, Any]:
        snap = AspPrCiSnapshot.from_dict(payload)
        return evaluate_asp_pr_ci_gate(
            policy=self._policy,
            snapshot=snap,
            audit_log_path=self._audit_path,
        ).to_dict()


@workflow.defn(name="AspGitHubActionsCiWorkflow", sandboxed=False)
class AspGitHubActionsCiWorkflow:
    """Deterministic Temporal workflow enforcing Api-Souq-Plus PR CI and registry contract gates."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=3,
        )
        return await workflow.execute_activity(
            "evaluate_asp_ci_gate",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=60),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-95",
    "UC-PLT-45",
    "PLT-FS-10",
    "PLT-F67",
    "Api-Souq-Plus",
    "registry / validate-and-build",
    "ASP_OWNER_PUSH_APPROVAL_PENDING",
    "PULL_REQUEST_TARGET_FORBIDDEN",
    "BREAKING_OPENAPI_OPERATION_REMOVED",
    "AspGitHubActionsCiWorkflow",
)


def validate_asp_ci_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-95 adoption dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    return errors
