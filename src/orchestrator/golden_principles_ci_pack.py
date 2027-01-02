"""Golden Principles CI Enforcement Pack (PLT-172 / UC-PLT-67 / PLT-FS-18 / PLT-F112).

Free, local-first CI enforcement pack mapped directly to canonical RULE-IDs in
`policy/golden-principles/rules-index.yaml`:

1. **ArchUnit Pack (Java 25 LTS / Spring)**:
   - Flags `@Entity` returned or accepted in `@RestController` / `@Controller` signatures (`RULE-DB-05`).
   - Flags `@Transactional` on controllers and same-class `@Transactional` self-invocation (`RULE-DB-01`).
   - Flags read/query `@Transactional` methods missing `readOnly = true` (`RULE-DB-02`).
   - Enforces Java 25 LTS only — never Java 26 or 27 (`RULE-JAVA-01` / `DEC-02`).
2. **Semgrep OSS Pack**:
   - Validates every rule in `ci-pack/semgrep/golden-principles.yaml` against `rules-index.yaml`.
   - Emits normalized `[SEVERITY][RULE-ID] file:line message` findings (`RULE-DB-03`, `RULE-AUTH-01`, `RULE-SEC-01`, `RULE-DB-14`).
3. **gitleaks Config (`RULE-SEC-01`)**:
   - Extends default secret detection plus PII/sensitive log patterns (Authorization headers, resetUrl tokens, PAN/CVV).
4. **Conditional `golangci-lint` Pack (`RULE-DB-07`, Go repos only)**:
   - Emits `.golangci.yml` with `sqlclosecheck` and `rowserrcheck` ONLY when the target repository contains Go files (`go.mod` / `**/*.go`).

Configuration is injected exclusively via `orchestrator.config.golden_principles_ci_pack_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import pathlib
import re
from typing import Any, Mapping

import yaml

_JAVA_VER_RE = re.compile(
    r"(?:<maven\.compiler\.release>\s*(\d+)\s*</maven\.compiler\.release>|<java\.version>\s*(\d+)\s*</java\.version>)"
)
_ENTITY_CLASS_RE = re.compile(r"@Entity\b[\s\S]{0,200}?\b(?:class|record)\s+([A-Z][A-Za-z0-9_]*)")
_CONTROLLER_RE = re.compile(r"@(?:RestController|Controller)\b")
_METHOD_DECL_RE = re.compile(
    r"^\s*(?:public|protected|private)\s+(?:static\s+)?([A-Za-z0-9_<>,\s\[\]?]+?)\s+([a-z][A-Za-z0-9_]*)\s*\(([^)]*)\)"
)
_READ_METHOD_PREFIX_RE = re.compile(r"^(?:find|get|list|load|query|read|search)[A-Z0-9_]")
_EXT_CLIENT_CALL_RE = re.compile(r"\b\w*Client\.\w+\(")
_UNVERIFIED_JWT_RE = re.compile(r"\bparseClaimsJwt\s*\(|verify_signature[\"']?\s*:\s*False")
_SECRET_OR_PII_LOG_RE = re.compile(
    r"(?i)(?:log\.(?:info|debug|warn|error)\([^)]*(?:authorization|password|token|secret|resetUrl|cvv|pan\s*[=:])|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9_]{12,})"
)
_UNSAFE_RLS_RE = re.compile(r"(?i)(?:SET\s+LOCAL\s+app\.current_tenant|\bBYPASSRLS\b|\bSUPERUSER\b)")
_GITLEAKS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Authorization Bearer header logged", re.compile(r"(?i)log\.(?:info|debug|warn|error)\([^)]*Authorization:\s*Bearer\s+[A-Za-z0-9._-]{8,}")),
    ("Password reset URL/token logged", re.compile(r"(?i)log\.(?:info|debug|warn|error)\([^)]*resetUrl=https?://[^\"'\s]+token=[A-Za-z0-9._-]{8,}")),
    ("PAN or CVV logged", re.compile(r"(?i)log\.(?:info|debug|warn|error)\([^)]*(?:\bcvv\s*[=:]\s*\d{3,4}\b|\bpan\s*[=:]\s*\d{13,19}\b)")),
    ("Hardcoded cloud/GitHub credential", re.compile(r"(?:AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
)
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/(?:Users|home)/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-172 traceability", re.compile(r"\bPLT-172\b")),
    ("UC-PLT-67 traceability", re.compile(r"\bUC-PLT-67\b")),
    ("PLT-FS-18 traceability", re.compile(r"\bPLT-FS-18\b")),
    ("PLT-F112 traceability", re.compile(r"\bPLT-F112\b")),
    (
        "workflow ID pattern",
        re.compile(r"/plt/golden-principles/production-ruleset-v4-governance/mvp-2/golden-principles-ci-pack/v01/"),
    ),
    ("ArchUnit Java 25 rules", re.compile(r"ArchUnit.*RULE-DB-05.*RULE-DB-01.*RULE-DB-02", re.DOTALL)),
    ("Semgrep OSS pack", re.compile(r"Semgrep.*rules-index\.yaml", re.DOTALL)),
    ("gitleaks RULE-SEC-01", re.compile(r"gitleaks.*RULE-SEC-01", re.DOTALL)),
    ("golangci-lint conditional Go rules", re.compile(r"golangci-lint.*sqlclosecheck.*rowserrcheck.*RULE-DB-07", re.DOTALL)),
)


@dataclass(frozen=True)
class GoldenPrinciplesCiPackPolicy:
    enabled: bool
    card_id: str
    required_java_major: int
    free_local_only: bool
    policy_dir: pathlib.Path
    go_linters: tuple[str, ...]
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "GoldenPrinciplesCiPackPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            required_java_major=int(cfg["required_java_major"]),
            free_local_only=bool(cfg["free_local_only"]),
            policy_dir=pathlib.Path(str(cfg["policy_dir"])),
            go_linters=tuple(str(x) for x in cfg["go_linters"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class CiPackEvalResult:
    passed: bool
    tool: str
    findings: tuple[str, ...]


def format_finding(severity: str, rule_id: str, rel_path: str, line: int, message: str) -> str:
    """Format a CI enforcement finding in canonical `[SEVERITY][RULE-ID] file:line message` format."""
    return f"[{severity.upper()}][{rule_id}] {rel_path}:{line} {message}"


def _iter_repo_files(repo_root: pathlib.Path, suffixes: tuple[str, ...]) -> list[pathlib.Path]:
    root = pathlib.Path(repo_root)
    if not root.is_dir():
        return []
    out: list[pathlib.Path] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or ".git" in p.parts:
            continue
        if p.name in suffixes or p.suffix.lower() in suffixes:
            out.append(p)
    return out


def repo_has_go_code(target_repo: pathlib.Path) -> bool:
    """Return True iff the target repository contains go.mod or at least one .go file."""
    return bool(_iter_repo_files(target_repo, ("go.mod", ".go")))


def load_rules_index_ids(policy_dir: pathlib.Path) -> set[str]:
    """Load canonical RULE-IDs from policy/golden-principles/rules-index.yaml."""
    idx_path = pathlib.Path(policy_dir) / "rules-index.yaml"
    if not idx_path.is_file():
        return set()
    data = yaml.safe_load(idx_path.read_text(encoding="utf-8")) or {}
    return {str(r["id"]).strip() for r in (data.get("rules") or []) if isinstance(r, dict) and r.get("id")}


def validate_ci_pack_artifacts(policy_dir: pathlib.Path) -> list[str]:
    """Validate that all CI enforcement pack artifacts exist and map exclusively to canonical rules-index IDs."""
    pdir = pathlib.Path(policy_dir)
    pack_dir = pdir / "ci-pack"
    errors: list[str] = []

    required_files = (
        pdir / "rules-index.yaml",
        pack_dir / "archunit" / "GoldenPrinciplesArchTest.java",
        pack_dir / "semgrep" / "golden-principles.yaml",
        pack_dir / "gitleaks" / "gitleaks-golden-principles.toml",
        pack_dir / "golangci" / "golangci-golden-principles.yml",
    )
    for req in required_files:
        if not req.is_file():
            errors.append(f"missing required CI pack artifact: {req.name}")
    if errors:
        return errors

    canonical_ids = load_rules_index_ids(pdir)
    sg_data = yaml.safe_load((pack_dir / "semgrep" / "golden-principles.yaml").read_text(encoding="utf-8")) or {}
    sg_rules = sg_data.get("rules") or []
    if not sg_rules:
        errors.append("semgrep/golden-principles.yaml defines 0 rules")
    for rule in sg_rules:
        meta = (rule or {}).get("metadata") or {}
        rid = str(meta.get("rule_id") or "").strip()
        if not rid or rid not in canonical_ids:
            errors.append(f"Semgrep rule {(rule or {}).get('id')!r} references unknown RULE-ID: {rid!r}")

    gl_text = (pack_dir / "gitleaks" / "gitleaks-golden-principles.toml").read_text(encoding="utf-8")
    if "useDefault = true" not in gl_text:
        errors.append("gitleaks-golden-principles.toml must enable [extend] useDefault = true")

    go_data = yaml.safe_load((pack_dir / "golangci" / "golangci-golden-principles.yml").read_text(encoding="utf-8")) or {}
    enabled_go = set((go_data.get("linters") or {}).get("enable") or [])
    for linter in ("sqlclosecheck", "rowserrcheck"):
        if linter not in enabled_go:
            errors.append(f"golangci-golden-principles.yml missing required linter: {linter}")

    return errors


def evaluate_archunit_java_rules(
    target_repo: pathlib.Path,
    *,
    policy: GoldenPrinciplesCiPackPolicy,
) -> CiPackEvalResult:
    """Evaluate Java 25 LTS & Spring ArchUnit golden principles locally against a repository."""
    if not policy.enabled:
        return CiPackEvalResult(
            passed=False,
            tool="archunit",
            findings=("[BLOCKER][RULE-GATE-01] policy:0 CI_PACK_DISABLED_FAIL_CLOSED",),
        )

    root = pathlib.Path(target_repo)
    findings: list[str] = []

    for build_file in _iter_repo_files(root, ("pom.xml",)):
        rel = build_file.relative_to(root).as_posix()
        text = build_file.read_text(encoding="utf-8")
        for idx, line in enumerate(text.splitlines(), start=1):
            m = _JAVA_VER_RE.search(line)
            if m:
                ver = int(m.group(1) or m.group(2))
                if ver != policy.required_java_major:
                    findings.append(
                        format_finding(
                            "BLOCKER",
                            "RULE-JAVA-01",
                            rel,
                            idx,
                            f"Java version {ver} violates Java {policy.required_java_major} LTS policy (DEC-02)",
                        )
                    )

    java_files = _iter_repo_files(root, (".java",))
    entity_names: set[str] = set()
    file_texts: dict[pathlib.Path, str] = {}
    for jf in java_files:
        txt = jf.read_text(encoding="utf-8")
        file_texts[jf] = txt
        for em in _ENTITY_CLASS_RE.finditer(txt):
            entity_names.add(em.group(1))

    for jf in java_files:
        rel = jf.relative_to(root).as_posix()
        txt = file_texts[jf]
        lines = txt.splitlines()
        is_controller = bool(_CONTROLLER_RE.search(txt))

        tx_methods: list[tuple[str, int, str]] = []
        pending_tx_line: int | None = None
        pending_tx_text = ""

        for idx, line in enumerate(lines, start=1):
            if "@Transactional" in line:
                pending_tx_line = idx
                pending_tx_text = line
                if is_controller:
                    findings.append(
                        format_finding(
                            "BLOCKER",
                            "RULE-DB-01",
                            rel,
                            idx,
                            "@Transactional must not be placed on controller layer",
                        )
                    )
            m = _METHOD_DECL_RE.match(line)
            if m:
                ret_type, method_name, params = m.group(1), m.group(2), m.group(3)
                if is_controller and entity_names:
                    for ename in sorted(entity_names):
                        if re.search(rf"\b{re.escape(ename)}\b", ret_type) or re.search(rf"\b{re.escape(ename)}\b", params):
                            findings.append(
                                format_finding(
                                    "BLOCKER",
                                    "RULE-DB-05",
                                    rel,
                                    idx,
                                    f"Controller method {method_name} exposes or accepts @Entity {ename}; use DTO/projection",
                                )
                            )
                if pending_tx_line is not None:
                    tx_methods.append((method_name, pending_tx_line, pending_tx_text))
                    if _READ_METHOD_PREFIX_RE.match(method_name) and "readOnly" not in pending_tx_text:
                        findings.append(
                            format_finding(
                                "CRITICAL",
                                "RULE-DB-02",
                                rel,
                                pending_tx_line,
                                f"Read/query @Transactional method {method_name} must specify readOnly = true",
                            )
                        )
                    pending_tx_line = None
                    pending_tx_text = ""

        # Detect same-class @Transactional self-invocation (RULE-DB-01)
        tx_method_names = {name for name, _, _ in tx_methods}
        if tx_method_names:
            for idx, line in enumerate(lines, start=1):
                if _METHOD_DECL_RE.match(line):
                    continue
                for mname in sorted(tx_method_names):
                    if re.search(rf"\bthis\.{re.escape(mname)}\s*\(", line):
                        findings.append(
                            format_finding(
                                "BLOCKER",
                                "RULE-DB-01",
                                rel,
                                idx,
                                f"@Transactional self-invocation of this.{mname}() bypasses Spring proxy",
                            )
                        )

    return CiPackEvalResult(passed=len(findings) == 0, tool="archunit", findings=tuple(findings))


def evaluate_semgrep_pack(
    target_repo: pathlib.Path,
    *,
    policy: GoldenPrinciplesCiPackPolicy,
) -> CiPackEvalResult:
    """Evaluate local-first Semgrep OSS golden-principles patterns mapped to canonical RULE-IDs."""
    if not policy.enabled:
        return CiPackEvalResult(
            passed=False,
            tool="semgrep",
            findings=("[BLOCKER][RULE-GATE-01] policy:0 CI_PACK_DISABLED_FAIL_CLOSED",),
        )

    root = pathlib.Path(target_repo)
    findings: list[str] = []
    for path in _iter_repo_files(root, (".java", ".py", ".ts", ".js", ".go", ".sql")):
        rel = path.relative_to(root).as_posix()
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        in_tx = False
        for idx, line in enumerate(lines, start=1):
            if "@Transactional" in line:
                in_tx = True
            if in_tx and _EXT_CLIENT_CALL_RE.search(line):
                findings.append(
                    format_finding(
                        "BLOCKER",
                        "RULE-DB-03",
                        rel,
                        idx,
                        "Synchronous external client call inside @Transactional boundary",
                    )
                )
            if _UNVERIFIED_JWT_RE.search(line):
                findings.append(
                    format_finding(
                        "BLOCKER",
                        "RULE-AUTH-01",
                        rel,
                        idx,
                        "Unverified JWT parsing or signature verification bypass detected",
                    )
                )
            if _SECRET_OR_PII_LOG_RE.search(line):
                findings.append(
                    format_finding(
                        "BLOCKER",
                        "RULE-SEC-01",
                        rel,
                        idx,
                        "Hardcoded secret or sensitive auth/resetUrl/PII logged",
                    )
                )
            if _UNSAFE_RLS_RE.search(line):
                findings.append(
                    format_finding(
                        "BLOCKER",
                        "RULE-DB-14",
                        rel,
                        idx,
                        "Unsafe SET LOCAL app.current_tenant or BYPASSRLS/SUPERUSER role",
                    )
                )

    return CiPackEvalResult(passed=len(findings) == 0, tool="semgrep", findings=tuple(findings))


def evaluate_gitleaks_rules(
    target_repo: pathlib.Path,
    *,
    policy: GoldenPrinciplesCiPackPolicy,
) -> CiPackEvalResult:
    """Evaluate RULE-SEC-01 secret and PII log patterns from the gitleaks enforcement pack."""
    if not policy.enabled:
        return CiPackEvalResult(
            passed=False,
            tool="gitleaks",
            findings=("[BLOCKER][RULE-GATE-01] policy:0 CI_PACK_DISABLED_FAIL_CLOSED",),
        )

    root = pathlib.Path(target_repo)
    findings: list[str] = []
    for path in _iter_repo_files(root, (".java", ".py", ".ts", ".js", ".go", ".yml", ".yaml", ".env")):
        rel = path.relative_to(root).as_posix()
        for idx, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
            for desc, pat in _GITLEAKS_PATTERNS:
                if pat.search(line):
                    findings.append(format_finding("BLOCKER", "RULE-SEC-01", rel, idx, desc))
    return CiPackEvalResult(passed=len(findings) == 0, tool="gitleaks", findings=tuple(findings))


def _render_ci_pack_map(target_repo: pathlib.Path, policy: GoldenPrinciplesCiPackPolicy) -> dict[str, str]:
    pack_dir = policy.policy_dir / "ci-pack"
    out: dict[str, str] = {
        "archunit/GoldenPrinciplesArchTest.java": (pack_dir / "archunit" / "GoldenPrinciplesArchTest.java").read_text(
            encoding="utf-8"
        ),
        "semgrep/golden-principles.yaml": (pack_dir / "semgrep" / "golden-principles.yaml").read_text(
            encoding="utf-8"
        ),
        ".gitleaks.toml": (pack_dir / "gitleaks" / "gitleaks-golden-principles.toml").read_text(encoding="utf-8"),
    }
    if repo_has_go_code(target_repo):
        out[".golangci.yml"] = (pack_dir / "golangci" / "golangci-golden-principles.yml").read_text(encoding="utf-8")
    return out


def emit_ci_pack(
    target_repo: pathlib.Path,
    out_dir: pathlib.Path,
    *,
    policy: GoldenPrinciplesCiPackPolicy,
) -> dict[str, str]:
    """Deterministically emit reusable Golden Principles CI pack configs (golangci-lint only for Go repos)."""
    rendered = _render_ci_pack_map(target_repo, policy)
    base = pathlib.Path(out_dir)
    for rel, content in sorted(rendered.items()):
        dest = base / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    return rendered


def check_ci_pack_drift(
    target_repo: pathlib.Path,
    out_dir: pathlib.Path,
    *,
    policy: GoldenPrinciplesCiPackPolicy,
) -> list[str]:
    """Return a list of drifted or missing emitted CI pack files (empty when byte-identical)."""
    expected = _render_ci_pack_map(target_repo, policy)
    base = pathlib.Path(out_dir)
    drifted: list[str] = []
    for rel, content in sorted(expected.items()):
        dest = base / rel
        if not dest.is_file() or dest.read_text(encoding="utf-8") != content:
            drifted.append(rel)
    if ".golangci.yml" not in expected and (base / ".golangci.yml").exists():
        drifted.append(".golangci.yml (unexpected for non-Go repo)")
    return drifted


def validate_ci_pack_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-172-golden-principles-ci-pack.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-172 section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
