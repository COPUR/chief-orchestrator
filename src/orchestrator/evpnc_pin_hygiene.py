"""EV PnC 20-repository dependency and immutable SHA-pin hygiene engine (PLT-68 / UC-PLT-43 / PLT-F51).

Enforces all five supply-chain & pin-hygiene dimensions from the Dependabot Watchdog audit
(`2026-12-04`) across all 20 EV PnC repositories (`EV_PNC_*` and `EV_PnC_Consent_*`):

1. `.github/dependabot.yml` present and covering at least `github-actions` plus active ecosystems
   (`gradle`, `gomod`, `docker`) with deterministic `render_dependabot_yml`.
2. Every `Dockerfile` `FROM` base image (excluding `scratch` and local build stage aliases) pinned
   by immutable `@sha256:<64-hex>` digest, and JVM service Dockerfiles aligned with Gradle Java 25 LTS.
3. Every `go.mod` aligned to `go 1.27` (preventing `go 1.24` drift) with `go.sum` present whenever
   external `require` dependencies are declared.
4. Every Gradle repository enforcing `gradle.lockfile`, `gradle-wrapper.properties`
   `distributionSha256Sum=<64-hex>`, and `junit-bom >= 5.12.2` (rejecting `5.11.4` drift).
5. Every GitHub Actions `uses:` reference (outside local `./` workflows) pinned to an immutable
   40-character commit SHA (rejecting mutable tags such as `actions/checkout@v4`), while holding
   caller `review.yml` / `auditor.yml` PR edits behind the Engineering Lead merge signal
   (`CALLER_PR_AWAITS_EL_SIGNAL` when `caller_pr_el_signal=False`).

Configuration is injected exclusively from `orchestrator.config.evpnc_pin_hygiene_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Iterable, Mapping, Sequence

CANONICAL_20_EVPNC_REPOS: tuple[str, ...] = (
    "COPUR/EV_PNC_docs",
    "COPUR/EV_PNC_infra",
    "COPUR/EV_PNC_infra-modules",
    "COPUR/EV_PNC_simulator",
    "COPUR/EV_PNC_ocpi-model",
    "COPUR/EV_PNC_ocpi-emsp",
    "COPUR/EV_PNC_hub-contracts",
    "COPUR/EV_PNC_hub-gateway",
    "COPUR/EV_PnC_Consent_contracts",
    "COPUR/EV_PnC_Consent_registry",
    "COPUR/EV_PnC_Consent_decision",
    "COPUR/EV_PnC_Consent_docs",
    "COPUR/EV_PnC_Consent_testkit",
    "COPUR/EV_PnC_Consent_infra",
    "COPUR/EV_PNC_telemetry",
    "COPUR/EV_PNC_pilot-analytics",
    "COPUR/EV_PNC_planner",
    "COPUR/EV_PNC_payments",
    "COPUR/EV_PNC_invoicing",
    "COPUR/EV_PNC_loyalty",
)

_ALLOWED_ECOSYSTEMS = frozenset({"github-actions", "gomod", "gradle", "docker"})
_FROM_LINE_RE = re.compile(r"(?im)^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+([A-Za-z0-9_.-]+))?\s*$")
_DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")
_TEMURIN_MAJOR_RE = re.compile(r"eclipse-temurin:(\d+)")
_GRADLE_JAVA_RE = re.compile(r"JavaLanguageVersion\.of\((\d+)\)")
_JUNIT_BOM_RE = re.compile(r"junit-bom:(\d+)\.(\d+)\.(\d+)")
_WRAPPER_SHA_RE = re.compile(r"(?m)^\s*distributionSha256Sum\s*=\s*[0-9a-fA-F]{64}\s*$")
_GO_DIRECTIVE_RE = re.compile(r"(?m)^\s*go\s+(\d+\.\d+)(?:\.\d+)?\s*$")
_GO_REQUIRE_RE = re.compile(r"(?m)^\s*require\b")
_USES_RE = re.compile(r"(?m)^\s*(?:-\s*)?uses:\s*['\"]?([^'\"\s#]+)['\"]?")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-68 traceability", re.compile(r"\bPLT-68\b")),
    ("UC-PLT-43 traceability", re.compile(r"\bUC-PLT-43\b")),
    ("PLT-F51 traceability", re.compile(r"\bPLT-F51\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/dependency-pin-hygiene/platform-security-resilience/mvp-1/dependabot-and-lock-pins/v01/enforce-dependency-pins"
        ),
    ),
    ("dependabot.yml standard", re.compile(r"dependabot\.yml")),
    ("Dockerfile @sha256 pinning", re.compile(r"@sha256")),
    ("Gradle lockfile & distributionSha256Sum", re.compile(r"distributionSha256Sum")),
    ("Go 1.27 & go.sum standard", re.compile(r"1\.27.*go\.sum", re.DOTALL)),
    ("Engineering Lead caller-PR signal gate", re.compile(r"CALLER_PR_AWAITS_EL_SIGNAL")),
)


@dataclass(frozen=True)
class PinHygienePolicy:
    enabled: bool
    card_id: str
    target_java_major: int
    target_go_minor: str
    min_junit_bom: str
    caller_pr_el_signal: bool
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "PinHygienePolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            target_java_major=int(cfg["target_java_major"]),
            target_go_minor=str(cfg["target_go_minor"]),
            min_junit_bom=str(cfg["min_junit_bom"]),
            caller_pr_el_signal=bool(cfg["caller_pr_el_signal"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class RepoPinSnapshot:
    repository: str
    dependabot_yml: str = ""
    dockerfile_text: str = ""
    gradle_build_text: str = ""
    has_gradle_lockfile: bool = True
    gradle_wrapper_properties_text: str = ""
    go_mod_text: str = ""
    has_go_sum: bool = True
    workflow_texts: tuple[str, ...] = ()
    touches_caller_review_or_auditor_pr: bool = False


@dataclass(frozen=True)
class PinHygieneVerdict:
    compliant: bool
    violations: tuple[str, ...]


def _parse_semver3(ver: str) -> tuple[int, int, int]:
    parts = [int(x) for x in ver.strip().split(".")[:3]]
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def render_dependabot_yml(ecosystems: Sequence[str], *, directory: str = "/") -> str:
    """Render a standardized weekly .github/dependabot.yml for an EV PnC repository."""
    if not ecosystems:
        raise ValueError("ecosystems must not be empty")
    dedup: list[str] = []
    for eco in ecosystems:
        norm = eco.strip().lower()
        if norm not in _ALLOWED_ECOSYSTEMS:
            raise ValueError(f"unsupported dependabot ecosystem: {eco!r}")
        if norm not in dedup:
            dedup.append(norm)

    lines = ["version: 2", "updates:"]
    for eco in dedup:
        lines.extend(
            [
                f'  - package-ecosystem: "{eco}"',
                f'    directory: "{directory}"',
                "    schedule:",
                '      interval: "weekly"',
                "    open-pull-requests-limit: 5",
            ]
        )
    return "\n".join(lines) + "\n"


def evaluate_repo_pin_hygiene(snap: RepoPinSnapshot, policy: PinHygienePolicy) -> PinHygieneVerdict:
    """Evaluate a repository snapshot against all five PLT-68 [SEC-DEP] pin-hygiene controls."""
    if not policy.enabled:
        return PinHygieneVerdict(compliant=False, violations=("PIN_HYGIENE_DISABLED_FAIL_CLOSED",))

    repo = snap.repository.strip()
    if repo not in CANONICAL_20_EVPNC_REPOS:
        return PinHygieneVerdict(compliant=False, violations=("PIN_HYGIENE_UNKNOWN_EVPNC_REPO",))

    violations: list[str] = []

    if snap.touches_caller_review_or_auditor_pr and not policy.caller_pr_el_signal:
        violations.append("CALLER_PR_AWAITS_EL_SIGNAL")

    # 1. .github/dependabot.yml must exist and include github-actions.
    if "version: 2" not in snap.dependabot_yml or "github-actions" not in snap.dependabot_yml:
        violations.append("MISSING_DEPENDABOT_YML")

    # 2. Dockerfile FROM lines must pin @sha256:<64-hex> (except scratch and build stage aliases).
    dockerfile_java_majors: set[int] = set()
    if snap.dockerfile_text.strip():
        stage_aliases: set[str] = set()
        for m in _FROM_LINE_RE.finditer(snap.dockerfile_text):
            image_ref = m.group(1).strip()
            alias = (m.group(2) or "").strip()
            if image_ref.lower() != "scratch" and image_ref not in stage_aliases:
                if not _DIGEST_RE.search(image_ref):
                    violations.append("DOCKERFILE_UNPINNED_BASE_IMAGE")
            if alias:
                stage_aliases.add(alias)
            tm = _TEMURIN_MAJOR_RE.search(image_ref)
            if tm:
                dockerfile_java_majors.add(int(tm.group(1)))

    # 3. Gradle toolchain (Java 25 LTS), gradle.lockfile, wrapper distributionSha256Sum, and JUnit BOM >= 5.12.2.
    if snap.gradle_build_text.strip():
        gm = _GRADLE_JAVA_RE.search(snap.gradle_build_text)
        if gm:
            gradle_major = int(gm.group(1))
            if gradle_major != policy.target_java_major or (
                dockerfile_java_majors and dockerfile_java_majors != {gradle_major}
            ):
                violations.append("JAVA_VERSION_DRIFT_OR_MISMATCH")
        elif dockerfile_java_majors and dockerfile_java_majors != {policy.target_java_major}:
            violations.append("JAVA_VERSION_DRIFT_OR_MISMATCH")

        if not snap.has_gradle_lockfile:
            violations.append("GRADLE_LOCKFILE_MISSING")

        if not _WRAPPER_SHA_RE.search(snap.gradle_wrapper_properties_text):
            violations.append("GRADLE_WRAPPER_SHA256_MISSING")

        min_bom = _parse_semver3(policy.min_junit_bom)
        for jm in _JUNIT_BOM_RE.finditer(snap.gradle_build_text):
            found_bom = (int(jm.group(1)), int(jm.group(2)), int(jm.group(3)))
            if found_bom < min_bom:
                violations.append("JUNIT_BOM_BELOW_MINIMUM")

    # 4. Go 1.27 alignment and go.sum presence when external dependencies exist.
    if snap.go_mod_text.strip():
        gom = _GO_DIRECTIVE_RE.search(snap.go_mod_text)
        if not gom or gom.group(1) != policy.target_go_minor:
            violations.append("GO_TOOLCHAIN_VERSION_DRIFT")
        if _GO_REQUIRE_RE.search(snap.go_mod_text) and not snap.has_go_sum:
            violations.append("GO_SUM_MISSING_FOR_DEPENDENCIES")

    # 5. GitHub Actions uses: must pin 40-char commit SHA (local ./ workflows allowed).
    for wf in snap.workflow_texts:
        for um in _USES_RE.finditer(wf):
            ref_target = um.group(1).strip()
            if ref_target.startswith("./"):
                continue
            if "@" not in ref_target or not _HEX40_RE.fullmatch(ref_target.rsplit("@", 1)[1]):
                violations.append("GITHUB_ACTION_NOT_SHA_PINNED")

    dedup = tuple(dict.fromkeys(violations))
    return PinHygieneVerdict(compliant=len(dedup) == 0, violations=dedup)


def evaluate_estate_completeness(repositories: Iterable[str]) -> dict[str, Any]:
    """Verify whether all 20 EV PnC repositories are covered."""
    present = {r.strip() for r in repositories if r.strip()}
    missing = [r for r in CANONICAL_20_EVPNC_REPOS if r not in present]
    return {
        "complete": len(missing) == 0,
        "covered_count": len(CANONICAL_20_EVPNC_REPOS) - len(missing),
        "expected_count": len(CANONICAL_20_EVPNC_REPOS),
        "missing_repositories": missing,
    }


def validate_pin_hygiene_markdown(markdown_text: str) -> list[str]:
    """Validate completeness across all 20 EV PnC repositories and strict anonymity of the PLT-68 doc."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-68 section: {label}")
    for repo in CANONICAL_20_EVPNC_REPOS:
        short_name = repo.split("/")[-1]
        if short_name not in markdown_text:
            errors.append(f"markdown missing EV PnC repository: {short_name}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
