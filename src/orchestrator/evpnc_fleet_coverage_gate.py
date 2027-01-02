"""[TEST-P1-11] EV PnC fleet (9 repos): >= 85% JaCoCo / go-cover CI coverage gate
(PLT-93 / UC-PLT-52 / PLT-FS-07 / PLT-F65).

Codifies and enforces the >= 85% CI coverage gate, measured `%` step summary, and WIP-max-2
one-PR-per-repo rollout across the 9 EV PnC repositories lacking a coverage gate:
- 6 Java 25 LTS / Gradle (`jacoco`) repositories:
  `COPUR/EV_PnC_Consent_registry`, `COPUR/EV_PnC_Consent_decision`, `COPUR/EV_PNC_ocpi-emsp`,
  `COPUR/EV_PNC_hub-gateway`, `COPUR/EV_PNC_loyalty`, `COPUR/EV_PNC_pilot-analytics`;
- 3 Go 1.27 (`go-cover`) repositories:
  `COPUR/EV_PNC_planner`, `COPUR/EV_PNC_telemetry`, `COPUR/EV_PNC_infra-modules`.

Configuration is injected exclusively via `orchestrator.config.evpnc_fleet_coverage_gate_env`
(Twelve-Factor single-loader rule).
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
import xml.etree.ElementTree as ET
from typing import Any, Iterable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

GENESIS_HASH = "0" * 64
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.[A-Za-z]{2,}", re.I)
JACOCO_MIN_RE = re.compile(r"minimum\s*=\s*([0-9]*\.?[0-9]+)")
GO_TOTAL_PCT_RE = re.compile(r"(?m)^total:\s+\(statements\)\s+([0-9]+(?:\.[0-9]+)?)%\s*$")
GO_FUNC_LINE_RE = re.compile(r"^(\S+?):\d+:\s+\S+\s+([0-9]+(?:\.[0-9]+)?)%\s*$")

EVPNC_9_COVERAGE_REPO_STACKS: dict[str, str] = {
    "COPUR/EV_PnC_Consent_registry": "jacoco",
    "COPUR/EV_PnC_Consent_decision": "jacoco",
    "COPUR/EV_PNC_ocpi-emsp": "jacoco",
    "COPUR/EV_PNC_hub-gateway": "jacoco",
    "COPUR/EV_PNC_loyalty": "jacoco",
    "COPUR/EV_PNC_planner": "go-cover",
    "COPUR/EV_PNC_telemetry": "go-cover",
    "COPUR/EV_PNC_pilot-analytics": "jacoco",
    "COPUR/EV_PNC_infra-modules": "go-cover",
}


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclasses.dataclass(frozen=True)
class FleetCoveragePolicy:
    enabled: bool
    card_id: str
    min_coverage_pct: float
    wip_max: int
    target_java_major: int
    target_go_minor: str
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, env_cfg: Mapping[str, Any]) -> "FleetCoveragePolicy":
        return cls(
            enabled=bool(env_cfg["enabled"]),
            card_id=str(env_cfg["card_id"]),
            min_coverage_pct=float(env_cfg["min_coverage_pct"]),
            wip_max=int(env_cfg["wip_max"]),
            target_java_major=int(env_cfg["target_java_major"]),
            target_go_minor=str(env_cfg["target_go_minor"]),
            workflow_id_pattern=str(env_cfg["workflow_id_pattern"]),
        )


@dataclasses.dataclass(frozen=True)
class RepoCoverageSnapshot:
    repository: str
    stack: str  # "jacoco" | "go-cover"
    ci_workflow_text: str
    build_config_text: str
    coverage_report_text: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "RepoCoverageSnapshot":
        return cls(
            repository=str(raw["repository"]),
            stack=str(raw["stack"]),
            ci_workflow_text=str(raw["ci_workflow_text"]),
            build_config_text=str(raw["build_config_text"]),
            coverage_report_text=str(raw["coverage_report_text"]),
        )


@dataclasses.dataclass(frozen=True)
class SingleRepoCoverageEvaluation:
    ok: bool
    repository: str
    stack: str
    measured_bundle_pct: float
    module_pcts: dict[str, float]
    violations: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class FleetCoverageEvaluation:
    ok: bool
    evaluated_count: int
    measured_pct_by_repo: dict[str, float]
    markdown_summary: str
    violations: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class PrWavePlanResult:
    scheduled_prs: tuple[dict[str, Any], ...]
    deferred_count: int
    wip_saturated: bool


def render_gradle_jacoco_gate_snippet(*, min_pct: float = 85.0) -> str:
    ratio = round(min_pct / 100.0, 4)
    return (
        "java {\n"
        "    toolchain {\n"
        "        languageVersion = JavaLanguageVersion.of(25)\n"
        "    }\n"
        "}\n\n"
        "jacocoTestReport {\n"
        "    reports {\n"
        "        xml.required = true\n"
        "        html.required = true\n"
        "    }\n"
        "}\n\n"
        "jacocoTestCoverageVerification {\n"
        "    violationRules {\n"
        "        rule {\n"
        "            limit {\n"
        "                counter = 'LINE'\n"
        "                value = 'COVEREDRATIO'\n"
        f"                minimum = {ratio:.2f}\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n"
        "check.dependsOn jacocoTestCoverageVerification\n"
    )


def render_ci_coverage_workflow(*, stack: str, min_pct: float = 85.0) -> str:
    if stack == "jacoco":
        cmd = (
            "      - name: Run tests and >= 85% JaCoCo coverage gate\n"
            "        run: ./gradlew test jacocoTestReport jacocoTestCoverageVerification --no-daemon\n"
            "      - name: Publish measured JaCoCo coverage summary\n"
            "        run: |\n"
            "          python3 -c 'import xml.etree.ElementTree as ET, sys; "
            "r=ET.parse(\"build/reports/jacoco/test/jacocoTestReport.xml\").getroot(); "
            "c=[x for x in r.findall(\"counter\") if x.attrib.get(\"type\")==\"LINE\"][0]; "
            "cov=int(c.attrib[\"covered\"]); mis=int(c.attrib[\"missed\"]); "
            "pct=(100.0*cov/(cov+mis)) if (cov+mis) else 0.0; "
            "open(sys.argv[1],\"a\").write(f\"### Coverage: {pct:.2f}%\\n\")' \"$GITHUB_STEP_SUMMARY\"\n"
        )
    elif stack == "go-cover":
        cmd = (
            "      - name: Run tests and >= 85% go-cover gate\n"
            "        run: |\n"
            "          go test -race -covermode=atomic -coverprofile=coverage.out ./...\n"
            f"          PCT=$(go tool cover -func=coverage.out | awk '/^total:/ {{gsub(\"%\",\"\",$3); print $3}}')\n"
            '          echo "### Coverage: ${PCT}%" >> "$GITHUB_STEP_SUMMARY"\n'
            f'          awk -v p="$PCT" \'BEGIN {{ if (p + 0.0 < {min_pct:.1f}) exit 1 }}\'\n'
        )
    else:
        raise ValueError(f"unsupported stack: {stack}")

    return (
        "name: ci-coverage-gate\n"
        "on:\n"
        "  pull_request:\n"
        "  push:\n"
        "    branches: [main]\n"
        "concurrency:\n"
        "  group: ci-${{ github.ref }}\n"
        "  cancel-in-progress: true\n"
        "jobs:\n"
        "  coverage-gate:\n"
        '    runs-on: ["self-hosted", "copur-free", "linux", "arm64"]\n'
        "    steps:\n"
        "      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683\n"
        f"{cmd}"
    )


def parse_jacoco_xml_summary(xml_text: str) -> tuple[float, dict[str, float]]:
    root = ET.fromstring(xml_text)
    module_pcts: dict[str, float] = {}
    for pkg in root.findall(".//package"):
        pname = pkg.attrib.get("name", "default")
        for cnt in pkg.findall("counter"):
            if cnt.attrib.get("type") == "LINE":
                cov = int(cnt.attrib.get("covered", "0"))
                mis = int(cnt.attrib.get("missed", "0"))
                tot = cov + mis
                module_pcts[pname] = round((100.0 * cov / tot), 2) if tot > 0 else 100.0

    bundle_pct = 0.0
    for cnt in root.findall("counter"):
        if cnt.attrib.get("type") == "LINE":
            cov = int(cnt.attrib.get("covered", "0"))
            mis = int(cnt.attrib.get("missed", "0"))
            tot = cov + mis
            bundle_pct = round((100.0 * cov / tot), 2) if tot > 0 else 0.0
            break
    return bundle_pct, module_pcts


def parse_go_cover_func_summary(func_text: str) -> tuple[float, dict[str, float]]:
    m_total = GO_TOTAL_PCT_RE.search(func_text)
    if not m_total:
        raise ValueError("missing `total: (statements) XX.X%` line in go cover output")
    total_pct = round(float(m_total.group(1)), 2)

    by_pkg: dict[str, list[float]] = {}
    for raw in func_text.splitlines():
        m = GO_FUNC_LINE_RE.match(raw.strip())
        if m:
            pkg = str(pathlib.PurePosixPath(m.group(1)).parent)
            by_pkg.setdefault(pkg, []).append(float(m.group(2)))
    module_pcts = {pkg: round(sum(vals) / len(vals), 2) for pkg, vals in sorted(by_pkg.items())}
    return total_pct, module_pcts


def evaluate_single_repo_coverage(
    *,
    policy: FleetCoveragePolicy,
    snapshot: RepoCoverageSnapshot,
) -> SingleRepoCoverageEvaluation:
    violations: list[str] = []
    repo = snapshot.repository
    expected_stack = EVPNC_9_COVERAGE_REPO_STACKS.get(repo)
    if expected_stack is None:
        violations.append(f"UNKNOWN_EVPNC_COVERAGE_REPO:{repo}")
    elif snapshot.stack != expected_stack:
        violations.append(f"STACK_MISMATCH:{repo}:expected={expected_stack},got={snapshot.stack}")

    wf = snapshot.ci_workflow_text
    if "continue-on-error: true" in wf or "--no-verify" in wf:
        violations.append(f"CI_BYPASS_FORBIDDEN:{repo}")
    if any(lbl in wf for lbl in ("ubuntu-", "macos-", "windows-")) and "self-hosted" not in wf:
        violations.append(f"PAID_HOSTED_RUNNER_FORBIDDEN:{repo}")
    if "GITHUB_STEP_SUMMARY" not in wf:
        violations.append(f"CI_SUMMARY_STEP_MISSING:{repo}")

    measured_pct = 0.0
    module_pcts: dict[str, float] = {}

    if snapshot.stack == "jacoco":
        if "jacocoTestCoverageVerification" not in wf:
            violations.append(f"CI_JACOCO_VERIFICATION_MISSING:{repo}")
        m_min = JACOCO_MIN_RE.search(snapshot.build_config_text)
        req_ratio = policy.min_coverage_pct / 100.0
        if not m_min:
            violations.append(f"JACOCO_MINIMUM_RULE_MISSING:{repo}")
        elif float(m_min.group(1)) + 1e-6 < req_ratio:
            violations.append(f"JACOCO_MINIMUM_BELOW_THRESHOLD:{repo}:{m_min.group(1)}<{req_ratio:.2f}")
        try:
            measured_pct, module_pcts = parse_jacoco_xml_summary(snapshot.coverage_report_text)
        except Exception:
            violations.append(f"JACOCO_REPORT_INVALID:{repo}")
    elif snapshot.stack == "go-cover":
        if "go tool cover -func" not in wf:
            violations.append(f"CI_GOCOVER_VERIFICATION_MISSING:{repo}")
        try:
            measured_pct, module_pcts = parse_go_cover_func_summary(snapshot.coverage_report_text)
        except Exception:
            violations.append(f"GOCOVER_REPORT_INVALID:{repo}")
    else:
        violations.append(f"UNSUPPORTED_STACK:{snapshot.stack}")

    if measured_pct < policy.min_coverage_pct:
        violations.append(
            f"COVERAGE_BELOW_THRESHOLD:{repo}:{measured_pct:.2f}<{policy.min_coverage_pct:.2f}"
        )
    for mod_name, mod_pct in sorted(module_pcts.items()):
        if mod_pct < policy.min_coverage_pct:
            violations.append(
                f"MODULE_COVERAGE_BELOW_THRESHOLD:{repo}:{mod_name}:{mod_pct:.2f}<{policy.min_coverage_pct:.2f}"
            )

    return SingleRepoCoverageEvaluation(
        ok=(len(violations) == 0),
        repository=repo,
        stack=snapshot.stack,
        measured_bundle_pct=measured_pct,
        module_pcts=module_pcts,
        violations=tuple(violations),
    )


def _append_audit(audit_path: pathlib.Path, action: str, details: dict[str, Any]) -> None:
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    prev_hash = GENESIS_HASH
    if audit_path.is_file():
        lines = [ln for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            prev_hash = json.loads(lines[-1]).get("entry_hash", GENESIS_HASH)
    entry: dict[str, Any] = {
        "action": action,
        "card_id": "PLT-93",
        "details": details,
        "prev_hash": prev_hash,
    }
    entry["entry_hash"] = _sha256_text(_canonical_json(entry))
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(_canonical_json(entry) + "\n")


def verify_coverage_audit_chain(audit_path: pathlib.Path) -> list[str]:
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


def evaluate_fleet_coverage(
    *,
    policy: FleetCoveragePolicy,
    snapshots: Iterable[RepoCoverageSnapshot],
    audit_log_path: pathlib.Path,
) -> FleetCoverageEvaluation:
    if not policy.enabled:
        _append_audit(audit_log_path, "fleet_eval_refused", {"reason": "disabled"})
        return FleetCoverageEvaluation(
            ok=False,
            evaluated_count=0,
            measured_pct_by_repo={},
            markdown_summary="",
            violations=("EVPNC_COV_DISABLED_FAIL_CLOSED",),
        )

    snaps = list(snapshots)
    seen_repos = {s.repository for s in snaps}
    violations: list[str] = []
    for req_repo in EVPNC_9_COVERAGE_REPO_STACKS:
        if req_repo not in seen_repos:
            violations.append(f"MISSING_FLEET_REPO_SNAPSHOT:{req_repo}")

    measured_by_repo: dict[str, float] = {}
    md_lines = [
        "| Repository | Stack | Measured Coverage | Gate (>= 85.0%) |",
        "| :--- | :--- | ---: | :--- |",
    ]
    for snap in snaps:
        ev = evaluate_single_repo_coverage(policy=policy, snapshot=snap)
        measured_by_repo[snap.repository] = ev.measured_bundle_pct
        violations.extend(ev.violations)
        verdict = "PASS" if ev.ok else "FAIL"
        md_lines.append(f"| `{snap.repository}` | `{snap.stack}` | {ev.measured_bundle_pct:.2f}% | {verdict} |")

    ok = len(violations) == 0
    _append_audit(
        audit_log_path,
        "fleet_eval_completed",
        {"ok": ok, "evaluated_count": len(snaps), "measured_pct_by_repo": measured_by_repo},
    )
    return FleetCoverageEvaluation(
        ok=ok,
        evaluated_count=len(snaps),
        measured_pct_by_repo=measured_by_repo,
        markdown_summary="\n".join(md_lines),
        violations=tuple(violations),
    )


def plan_fleet_coverage_pr_wave(
    *,
    policy: FleetCoveragePolicy,
    completed_repos: Iterable[str],
    open_pr_repos: Iterable[str],
) -> PrWavePlanResult:
    """Schedule one PR per repo across the 9 EV PnC repos while strictly respecting `WIP max 2`."""
    done_set = set(completed_repos)
    open_set = set(open_pr_repos)
    available_slots = max(0, policy.wip_max - len(open_set))

    pending = [r for r in EVPNC_9_COVERAGE_REPO_STACKS if r not in done_set and r not in open_set]
    to_schedule = pending[:available_slots]
    deferred = len(pending) - len(to_schedule)

    scheduled = tuple(
        {
            "repository": repo,
            "repositories_in_pr": [repo],
            "stack": EVPNC_9_COVERAGE_REPO_STACKS[repo],
            "branch": "feat/plt_93-coverage-gate",
            "min_coverage_pct": policy.min_coverage_pct,
        }
        for repo in to_schedule
    )
    return PrWavePlanResult(
        scheduled_prs=scheduled,
        deferred_count=deferred,
        wip_saturated=(available_slots == 0),
    )


class EvPncFleetCoverageActivities:
    """Temporal activities running 9-repo coverage evaluation and WIP-max-2 wave planning."""

    def __init__(self, *, policy: FleetCoveragePolicy, audit_log_path: pathlib.Path) -> None:
        self._policy = policy
        self._audit_path = pathlib.Path(audit_log_path)

    @activity.defn(name="evaluate_evpnc_fleet_coverage")
    async def evaluate_evpnc_fleet_coverage(self, payload: dict[str, Any]) -> dict[str, Any]:
        snaps = [RepoCoverageSnapshot.from_dict(s) for s in payload.get("snapshots", ())]
        ev = evaluate_fleet_coverage(
            policy=self._policy,
            snapshots=snaps,
            audit_log_path=self._audit_path,
        )
        wave = plan_fleet_coverage_pr_wave(
            policy=self._policy,
            completed_repos=payload.get("completed_repos", ()),
            open_pr_repos=payload.get("open_pr_repos", ()),
        )
        return {
            "ok": ev.ok,
            "evaluated_count": ev.evaluated_count,
            "measured_pct_by_repo": ev.measured_pct_by_repo,
            "markdown_summary": ev.markdown_summary,
            "violations": list(ev.violations),
            "next_pr_wave": list(wave.scheduled_prs),
            "deferred_count": wave.deferred_count,
        }


@workflow.defn(name="EvPncFleetCoverageGateWorkflow", sandboxed=False)
class EvPncFleetCoverageGateWorkflow:
    """Deterministic Temporal workflow enforcing EV PnC 9-repo >= 85% CI coverage gates."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=3,
        )
        return await workflow.execute_activity(
            "evaluate_evpnc_fleet_coverage",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=60),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-93",
    "UC-PLT-52",
    "PLT-FS-07",
    "PLT-F65",
    "EV_PnC_Consent_registry",
    "EV_PnC_Consent_decision",
    "EV_PNC_ocpi-emsp",
    "EV_PNC_hub-gateway",
    "EV_PNC_loyalty",
    "EV_PNC_planner",
    "EV_PNC_telemetry",
    "EV_PNC_pilot-analytics",
    "EV_PNC_infra-modules",
    "jacocoTestCoverageVerification",
    "go tool cover -func",
    "WIP max 2",
    "EvPncFleetCoverageGateWorkflow",
)


def validate_evpnc_coverage_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-93 adoption dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    return errors
