"""Golden Principles single source of truth, generator, skill resolver, gate evaluator, and traceability validator."""

from __future__ import annotations

import csv
import fnmatch
import hashlib
import pathlib
import re
from typing import Any, Iterable

import yaml

ADAPTERS: tuple[str, ...] = ("agents-md", "gemini-md", "claude", "cursor", "orchestrator-skill")
ROLES: tuple[str, ...] = (
    "chief",
    "business-architect",
    "drafter",
    "gate_a_checker",
    "gate_b_reviewer",
    "subagent_worker",
)
VALID_STATUSES = {
    "implemented",
    "extraction copy of canonical v4.0 .docx",
    "superseded-by-author (v4.0)",
    "superseded-by-author (v4.0 files 12:11)",
    "consolidated-by-author (in v4)",
    "restored (DEC-13)",
    "corrected",
    "deliberately-excluded",
    "non-normative",
}
LOCKED_JOURNEY_SHA256 = "64c5df3bff12991273b22b914c381ee4247bce9f19e99f1bf31dee6b8479925f"
DEFAULT_POLICY_DIR = pathlib.Path(__file__).resolve().parents[2] / "policy" / "golden-principles"

_SECRET_RE = re.compile(r'(?:AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9_]{12,}|API_KEY\s*=\s*"[^"]+")')
_LOG_SENSITIVE_RE = re.compile(r"log\.(?:info|debug|warn|error)\([^)]*(?:authorization|password|token|secret|resetUrl)", re.I)
_EXT_CALL_RE = re.compile(r"\b\w*Client\.\w+\(")
_SET_LOCAL_TENANT_RE = re.compile(r"\bSET\s+LOCAL\s+app\.current_tenant\b", re.I)
_UNSAFE_ROLE_RE = re.compile(r"\b(?:SUPERUSER|BYPASSRLS)\b")
_TENANT_HEADER_RE = re.compile(r'getHeader\(\s*"X-Tenant-Id"\s*\)')
_TENANT_SET_RE = re.compile(r"\bTenantContext\.set\(")
_TENANT_CLEAR_RE = re.compile(r"\bTenantContext\.clear\(")
_MEMBERSHIP_CHECK_RE = re.compile(r"\b(?:isActiveMember|membership|verifyMembership|checkMembership)\b", re.I)


def _parse_module(path: pathlib.Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8")
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            fm = yaml.safe_load(parts[1]) or {}
            return fm, parts[2].lstrip("\n")
    return {}, text


def _matches_any_glob(rel_path: str, globs: Iterable[str]) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./").lower()
    for g in globs:
        pat = str(g).strip().lower()
        if not pat:
            continue
        if fnmatch.fnmatch(norm, pat):
            return True
        if pat.startswith("**/") and fnmatch.fnmatch(norm, pat[3:]):
            return True
    return False


def _load_modules(policy_dir: pathlib.Path) -> list[tuple[str, dict[str, Any], str]]:
    mod_dir = policy_dir / "modules"
    out: list[tuple[str, dict[str, Any], str]] = []
    for p in sorted(mod_dir.glob("*.md")):
        fm, body = _parse_module(p)
        out.append((p.stem, fm, body))
    return out


def _repo_rel_paths(target_repo: pathlib.Path) -> list[str]:
    if not target_repo.is_dir():
        return []
    return sorted(
        p.relative_to(target_repo).as_posix()
        for p in target_repo.rglob("*")
        if p.is_file() and ".git" not in p.parts
    )


def resolve_skill_set(
    role: str,
    repo_paths: Iterable[str],
    provider: str | None = None,
    *,
    policy_dir: pathlib.Path = DEFAULT_POLICY_DIR,
) -> list[str]:
    """Resolve provider-agnostic skill IDs for a role and set of repository paths."""
    _ = provider  # intentionally ignored: provider-agnostic
    paths = list(repo_paths)
    all_modules = role in ("gate_a_checker", "gate_b_reviewer")
    skills: list[str] = ["golden-core"]
    for stem, fm, _ in _load_modules(policy_dir):
        if stem == "00-core-governance":
            continue
        globs = fm.get("paths") or []
        if all_modules or any(_matches_any_glob(rp, globs) for rp in paths):
            sid = f"golden-{stem}"
            if sid not in skills:
                skills.append(sid)
    return skills


def generate(
    source_dir: str | pathlib.Path,
    target_repo: str | pathlib.Path,
    out_dir: str | pathlib.Path,
    adapters: Iterable[str] | None = None,
    role: str | None = None,
) -> dict[str, str]:
    """Deterministically generate adapter outputs under out_dir from policy/golden-principles."""
    src = pathlib.Path(source_dir)
    repo = pathlib.Path(target_repo)
    out = pathlib.Path(out_dir)
    selected_adapters = tuple(ADAPTERS) if adapters is None else tuple(adapters)
    for a in selected_adapters:
        if a not in ADAPTERS:
            raise ValueError(f"unknown adapter: {a}")

    repo_paths = _repo_rel_paths(repo)
    all_mods = role in ("gate_a_checker", "gate_b_reviewer")
    loaded = _load_modules(src)

    core_stem, core_fm, core_body = next(m for m in loaded if m[0] == "00-core-governance")
    active_domain: list[tuple[str, dict[str, Any], str]] = []
    for stem, fm, body in loaded:
        if stem == "00-core-governance":
            continue
        globs = fm.get("paths") or []
        if all_mods or any(_matches_any_glob(rp, globs) for rp in repo_paths):
            active_domain.append((stem, fm, body))

    written: dict[str, str] = {}

    def _emit(rel_path: str, content: str) -> None:
        dest = out / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        written[rel_path] = content

    summary_header = "# Golden Principles (Generated)\n\n" + core_body.strip() + "\n"
    if active_domain:
        summary_header += "\n## Active Domain Modules\n" + "\n".join(
            f"- `golden-{s}`: {fm.get('description', s)}" for s, fm, _ in active_domain
        ) + "\n"

    if "agents-md" in selected_adapters:
        _emit("AGENTS.md", summary_header)
    if "gemini-md" in selected_adapters:
        _emit("GEMINI.md", summary_header)
    if "claude" in selected_adapters:
        _emit("CLAUDE.md", summary_header)
        for s, _, body in active_domain:
            _emit(f".claude/rules/{s}.md", body)
    if "cursor" in selected_adapters:
        _emit(f".cursor/rules/{core_stem}.mdc", f"---\nalwaysApply: true\n---\n\n{core_body}")
        for s, fm, body in active_domain:
            globs_yaml = yaml.safe_dump({"description": fm.get("description", s), "globs": fm.get("paths") or []}, sort_keys=False)
            _emit(f".cursor/rules/{s}.mdc", f"---\n{globs_yaml}---\n\n{body}")
    if "orchestrator-skill" in selected_adapters:
        _emit("skills/golden-core/SKILL.md", f"---\nname: golden-core\ndescription: {core_fm.get('description', 'Core')}\n---\n\n{core_body}")
        for s, fm, body in active_domain:
            _emit(f"skills/golden-{s}/SKILL.md", f"---\nname: golden-{s}\ndescription: {fm.get('description', s)}\n---\n\n{body}")

    return written


def evaluate_gate(
    gate: str,
    changes: list[dict[str, str]],
    findings_extra: list[str] | None = None,
) -> dict[str, Any]:
    """Evaluate golden-principles rules for gate_a or gate_b against changed files."""
    if gate not in ("gate_a", "gate_b"):
        raise ValueError(f"unknown gate: {gate}")

    findings: list[str] = list(findings_extra or [])
    for ch in changes:
        path = str(ch.get("path") or "unknown")
        content = str(ch.get("content") or "")
        lines = content.splitlines()
        is_controller = "@RestController" in content or "@Controller" in content
        in_tx = False
        for idx, line in enumerate(lines, start=1):
            if "@Transactional" in line:
                in_tx = True
                if is_controller:
                    findings.append(
                        f"[BLOCKER][RULE-DB-01] {path}:{idx} @Transactional must not be placed on controller layer"
                    )
            if in_tx and _EXT_CALL_RE.search(line):
                findings.append(
                    f"[BLOCKER][RULE-DB-03] {path}:{idx} synchronous external client call inside @Transactional boundary"
                )
            if _SECRET_RE.search(line):
                findings.append(
                    f"[BLOCKER][RULE-SEC-01] {path}:{idx} hardcoded secret or credential detected"
                )
            if _LOG_SENSITIVE_RE.search(line):
                findings.append(
                    f"[BLOCKER][RULE-SEC-01] {path}:{idx} sensitive auth/token/resetUrl logged"
                )
            if _SET_LOCAL_TENANT_RE.search(line):
                findings.append(
                    f"[BLOCKER][RULE-DB-14] {path}:{idx} string-built SET LOCAL app.current_tenant; use parameterized set_config"
                )
            if _UNSAFE_ROLE_RE.search(line):
                findings.append(
                    f"[BLOCKER][RULE-DB-14] {path}:{idx} runtime role must use NOSUPERUSER and NOBYPASSRLS"
                )
        if _TENANT_SET_RE.search(content):
            set_line = next((i for i, l in enumerate(lines, start=1) if _TENANT_SET_RE.search(l)), 1)
            if _TENANT_HEADER_RE.search(content) and not _MEMBERSHIP_CHECK_RE.search(content):
                findings.append(
                    f"[BLOCKER][RULE-SEC-11] {path}:{set_line} unverified X-Tenant-Id assigned to TenantContext without membership check"
                )
            if not (_TENANT_CLEAR_RE.search(content) and "finally" in content):
                findings.append(
                    f"[BLOCKER][RULE-SEC-11] {path}:{set_line} TenantContext.clear() must be called in finally block"
                )

    has_blocker = any(f.startswith("[BLOCKER]") for f in findings)
    return {"status": "red" if has_blocker else "green", "findings": findings}


def _source_lines(path: pathlib.Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    return lines


def validate_traceability(policy_dir: str | pathlib.Path) -> list[str]:
    """Validate policy/golden-principles/traceability.csv against all source files."""
    pdir = pathlib.Path(policy_dir)
    csv_path = pdir / "traceability.csv"
    if not csv_path.is_file():
        return ["missing traceability.csv"]

    errors: list[str] = []
    with csv_path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))

    seen: dict[str, set[int]] = {}
    cache: dict[str, list[str]] = {}
    for r in rows:
        rel = (r.get("file") or "").strip()
        line_no = int(r.get("line_start") or 0)
        seen.setdefault(rel, set()).add(line_no)
        sp = pdir / "sources" / rel
        if rel.endswith(".docx"):
            if not sp.is_file():
                errors.append(f"missing source file: {rel}")
                continue
            expected_hash = hashlib.sha256(sp.read_bytes()).hexdigest()[:16]
        else:
            if rel not in cache:
                if not sp.is_file():
                    errors.append(f"missing source file: {rel}")
                    cache[rel] = []
                else:
                    cache[rel] = _source_lines(sp)
            src_lines = cache[rel]
            if line_no < 1 or line_no > len(src_lines):
                errors.append(f"invalid line number {rel}:{line_no}")
                continue
            expected_hash = hashlib.sha256(src_lines[line_no - 1].encode("utf-8")).hexdigest()[:16]
        if r.get("excerpt_sha256_16") != expected_hash:
            errors.append(f"excerpt hash mismatch at {rel}:{line_no}")
        status = (r.get("status") or "").strip()
        if status == "pending" or status not in VALID_STATUSES:
            errors.append(f"invalid status {status!r} at {rel}:{line_no}")
        if (r.get("normative") or "").strip().lower() in ("yes", "true", "1"):
            for col in ("rule_id", "severity", "target", "status"):
                if not (r.get(col) or "").strip():
                    errors.append(f"unmapped normative line {rel}:{line_no} missing {col}")
            if status == "corrected" and "DEC-" not in (r.get("note") or ""):
                errors.append(f"corrected row missing DEC- id at {rel}:{line_no}")

    sources_root = pdir / "sources"
    for sp in sorted(sources_root.rglob("*")):
        if not sp.is_file() or sp.name.startswith("._") or sp.name == ".DS_Store" or sp.suffix == ".docx":
            continue
        rel = sp.relative_to(sources_root).as_posix()
        if rel not in seen:
            continue
        n = len(_source_lines(sp))
        present = seen.get(rel, set())
        missing = [i for i in range(1, n + 1) if i not in present]
        if missing:
            errors.append(f"{rel}: missing {len(missing)} source lines (first: {missing[0]})")

    return errors
