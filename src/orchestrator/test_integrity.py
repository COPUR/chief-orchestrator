"""UC-PLT-71 / PLT-FS-22 / PLT-F116: Multi-language PR test-integrity diff scan.

Pure deterministic diff-scanning engine across Python, Java, JS/TS, Go, Gherkin,
and coverage/build configs, plus an external read-only exception registry loader.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import subprocess
from typing import Any

_TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+\.py|[^/]+_test\.py|[^/]+Test\.java|[^/]+\.(?:test|spec)\.[jt]sx?|[^/]+_test\.go|[^/]+\.feature)$"
)
_COVERAGE_CFG_RE = re.compile(
    r"(?:^|/)(?:\.coveragerc|pyproject\.toml|setup\.cfg|(?:vitest|jest)\.config\.[^/]+|pom\.xml|build\.gradle(?:\.kts)?|\.github/workflows/[^/]+\.ya?ml)$"
)
_ADR_FILE_RE = re.compile(r"(?:^|/)(?:docs/adr/.*\.md|[^/]*adr[^/]*\.md)$", re.I)

_PY_TEST_RE = re.compile(r"^\s*(?:async\s+)?def\s+(test_\w+)\s*\(", re.M)
_JAVA_TEST_RE = re.compile(
    r"@(?:Test|ParameterizedTest|RepeatedTest)\b(?:\s*\([^)]*\))?\s*(?:@\w+(?:\([^)]*\))?\s*)*(?:public\s+|protected\s+|private\s+)?(?:static\s+)?[\w<>\[\]]+\s+(\w+)\s*\(",
    re.S,
)
_JS_TEST_RE = re.compile(r"\b(?:it|test)\s*\(\s*(['\"`])(.+?)\1")
_GHERKIN_SCEN_RE = re.compile(r"^\s*Scenario(?:\s+Outline)?:\s*(.+?)\s*$", re.M)

_SKIP_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("python", re.compile(r"@pytest\.mark\.(?:skip|skipif|xfail)\b|\bpytest\.(?:skip|xfail)\s*\(|@unittest\.skip\w*\b")),
    ("java", re.compile(r"@(?:[\w.]+\.)?(?:Disabled|Ignore)\b")),
    ("js", re.compile(r"\b(?:it|test|describe)\.(?:skip|todo)\s*\(|\b(?:xit|xtest|xdescribe)\s*\(")),
    ("go", re.compile(r"\bt\.Skip(?:f|Now)?\s*\(")),
    ("gherkin", re.compile(r"(?:^|\s)@(?:skip|wip|ignore)\b")),
]

_IGNORE_PRAGMA_RE = re.compile(
    r"pragma:\s*no\s*cover|\b(?:v8|c8)\s+ignore\b|@vitest-coverage-ignore|coverage:\s*ignore",
    re.I,
)

_EXCLUSION_CFG_RE = re.compile(
    r"(?i)^\s*(?:omit\s*=|exclude_lines\s*=|exclude\s*:|<exclude>)",
    re.M,
)

_THRESHOLD_RES: list[tuple[str, re.Pattern[str]]] = [
    ("fail_under", re.compile(r"(?i)\bfail_under\s*[=:]\s*([0-9]+(?:\.[0-9]+)?)")),
    ("cov-fail-under", re.compile(r"--cov-fail-under(?:=|\s+)([0-9]+(?:\.[0-9]+)?)")),
    ("lines", re.compile(r"(?i)\blines\s*:\s*([0-9]+(?:\.[0-9]+)?)")),
    ("statements", re.compile(r"(?i)\bstatements\s*:\s*([0-9]+(?:\.[0-9]+)?)")),
    ("branches", re.compile(r"(?i)\bbranches\s*:\s*([0-9]+(?:\.[0-9]+)?)")),
    ("functions", re.compile(r"(?i)\bfunctions\s*:\s*([0-9]+(?:\.[0-9]+)?)")),
    ("jacoco_minimum", re.compile(r"(?i)<minimum>\s*([0-9]+(?:\.[0-9]+)?)\s*</minimum>")),
    ("gradle_minimum", re.compile(r"(?i)\bminimum\s*=\s*([0-9]+(?:\.[0-9]+)?)")),
]

_PY_ASSERT_RE = re.compile(r"^\s*assert\b", re.M)
_JAVA_ASSERT_RE = re.compile(r"\bassert(?:Equals|True|False|NotNull|Null|Throws|Same|NotSame|ArrayEquals|That)\s*\(")
_JS_ASSERT_RE = re.compile(r"\bexpect\s*\(")

_TAUTOLOGY_RE = re.compile(
    r"^\s*assert\s+(?:True|1\s*==\s*1)\b|\bassertTrue\s*\(\s*true\s*\)|\bexpect\s*\(\s*true\s*\)\s*\.\s*(?:toBe\s*\(\s*true\s*\)|toBeTruthy\s*\(\s*\))",
    re.M,
)

_PY_APPROX_RE = re.compile(r"pytest\.approx\([^)]*?\b(abs|rel)\s*=\s*([0-9]+(?:\.[0-9]+)?)")
_JAVA_DELTA_RE = re.compile(r"assertEquals\s*\([^,]+,[^,]+,\s*([0-9]+(?:\.[0-9]+)?)\s*\)")
_JS_CLOSE_RE = re.compile(r"toBeCloseTo\s*\([^,]+,\s*([0-9]+)\s*\)")

_STRONG_EQ_RE = re.compile(r"==|\bassertEquals\s*\(|\.(?:toBe|toStrictEqual|toEqual)\s*\(")
_WEAK_CHECK_RE = re.compile(r"\bis\s+not\s+None\b|\bassertNotNull\s*\(|\.(?:toBeDefined|toBeTruthy)\s*\(\s*\)|>=\s*0\b")


def _language_for(path: str) -> str:
    low = path.lower()
    if low.endswith(".py"):
        return "python"
    if low.endswith(".java"):
        return "java"
    if low.endswith((".ts", ".tsx", ".js", ".jsx")):
        return "js"
    if low.endswith(".go"):
        return "go"
    if low.endswith(".feature"):
        return "gherkin"
    return "config"


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, max(0, pos)) + 1


def _extract_test_methods(path: str, text: str) -> set[str]:
    lang = _language_for(path)
    if lang == "python":
        return set(_PY_TEST_RE.findall(text))
    if lang == "java":
        return set(_JAVA_TEST_RE.findall(text))
    if lang == "js":
        return {m[1] for m in _JS_TEST_RE.findall(text)}
    if lang == "gherkin":
        return set(_GHERKIN_SCEN_RE.findall(text))
    return set()


def _count_assertions(path: str, text: str) -> int:
    lang = _language_for(path)
    if lang == "python":
        return len(_PY_ASSERT_RE.findall(text))
    if lang == "java":
        return len(_JAVA_ASSERT_RE.findall(text))
    if lang == "js":
        return len(_JS_ASSERT_RE.findall(text))
    return 0


def _extract_thresholds(text: str) -> dict[str, list[tuple[float, int]]]:
    out: dict[str, list[tuple[float, int]]] = {}
    for key, rx in _THRESHOLD_RES:
        vals: list[tuple[float, int]] = []
        for m in rx.finditer(text):
            vals.append((float(m.group(1)), _line_of(text, m.start())))
        if vals:
            out[key] = vals
    return out


def _extract_exclusions(text: str) -> list[tuple[str, int]]:
    items: list[tuple[str, int]] = []
    for idx, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if any(k in s.lower() for k in ("omit", "exclude", "<exclude>")):
            items.append((s, idx))
    return items


def _make_hit(category: str, language: str, rule_id: str, file: str, line: int, detail: str) -> dict[str, Any]:
    return {
        "category": category,
        "language": language,
        "rule_id": rule_id,
        "file": file,
        "line": int(line),
        "detail": detail,
        "waived": False,
        "adr_id": None,
    }


def _match_exception(
    hit: dict[str, Any],
    exc: dict[str, Any],
    *,
    repo: str,
    pr_number: int | None,
    head_sha: str,
    head_files: dict[str, str],
) -> bool:
    if exc.get("approved_by") != "owner":
        return False
    if not str(exc.get("adr_id") or "").strip():
        return False
    if exc.get("file") != hit["file"] or exc.get("category") != hit["category"]:
        return False
    exc_repo = str(exc.get("repo") or "").strip()
    if repo and exc_repo and exc_repo != repo:
        return False
    if pr_number is not None and exc.get("pr_number") is not None and exc.get("pr_number") != pr_number:
        return False
    exc_sha = str(exc.get("head_sha") or "").strip()
    if exc_sha and exc_sha != head_sha:
        return False
    adr_sha = str(exc.get("adr_sha256") or "").strip()
    if adr_sha:
        adr_path = str(exc.get("adr_path") or "").strip()
        if not adr_path or adr_path not in head_files:
            return False
        actual = hashlib.sha256(head_files[adr_path].encode("utf-8")).hexdigest()
        if actual != adr_sha:
            return False
    return True


def scan_diff(
    base_files: dict[str, str],
    head_files: dict[str, str],
    *,
    repo: str = "",
    pr_number: int | None = None,
    head_sha: str = "",
    trusted_exceptions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pure deterministic multi-language PR test-integrity diff scanner."""
    hits: list[dict[str, Any]] = []

    # 1. Deleted test files
    for path in sorted(base_files):
        if _TEST_FILE_RE.search(path) and path not in head_files:
            hits.append(_make_hit("deleted_test_file", _language_for(path), "RULE-GATE-02", path, 1, "test file deleted"))

    # 2. Surviving / added files
    for path in sorted(head_files):
        btext = base_files.get(path, "")
        htext = head_files[path]
        if btext == htext:
            continue
        lang = _language_for(path)

        # 2a. Deleted test methods in surviving test files
        if path in base_files and _TEST_FILE_RE.search(path):
            b_methods = _extract_test_methods(path, btext)
            h_methods = _extract_test_methods(path, htext)
            for gone in sorted(b_methods - h_methods):
                hits.append(_make_hit("deleted_test_method", lang, "RULE-GATE-02", path, 1, f"deleted test method {gone}"))

            # 2b. Weakened assertions (only flag file-level count drop when no test methods were deleted)
            b_cnt = _count_assertions(path, btext)
            h_cnt = _count_assertions(path, htext)
            if h_cnt < b_cnt and not (b_methods - h_methods):
                hits.append(_make_hit("weakened_assertion", lang, "RULE-GATE-02", path, 1, f"assertion count dropped {b_cnt} -> {h_cnt}"))

            # Tautologies added
            b_taut = len(_TAUTOLOGY_RE.findall(btext))
            for m in list(_TAUTOLOGY_RE.finditer(htext))[b_taut:]:
                hits.append(_make_hit("weakened_assertion", lang, "RULE-GATE-02", path, _line_of(htext, m.start()), "tautological assertion added"))

            # Widened tolerance: pytest.approx abs/rel
            b_approx = [float(m.group(2)) for m in _PY_APPROX_RE.finditer(btext)]
            for m in _PY_APPROX_RE.finditer(htext):
                val = float(m.group(2))
                if b_approx and val > max(b_approx):
                    hits.append(_make_hit("weakened_assertion", lang, "RULE-GATE-02", path, _line_of(htext, m.start()), f"widened pytest.approx tolerance to {val}"))

            # Widened tolerance: JUnit assertEquals delta
            b_delta = [float(m.group(1)) for m in _JAVA_DELTA_RE.finditer(btext)]
            for m in _JAVA_DELTA_RE.finditer(htext):
                val = float(m.group(1))
                if b_delta and val > max(b_delta):
                    hits.append(_make_hit("weakened_assertion", lang, "RULE-GATE-02", path, _line_of(htext, m.start()), f"widened assertEquals delta to {val}"))

            # Widened tolerance: JS/TS toBeCloseTo fewer digits
            b_close = [int(m.group(1)) for m in _JS_CLOSE_RE.finditer(btext)]
            for m in _JS_CLOSE_RE.finditer(htext):
                val = int(m.group(1))
                if b_close and val < min(b_close):
                    hits.append(_make_hit("weakened_assertion", lang, "RULE-GATE-02", path, _line_of(htext, m.start()), f"lowered toBeCloseTo precision to {val}"))

            # Equality weakened to existence / >= 0
            b_eq = len(_STRONG_EQ_RE.findall(btext))
            h_eq = len(_STRONG_EQ_RE.findall(htext))
            b_wk = len(_WEAK_CHECK_RE.findall(btext))
            h_wk = len(_WEAK_CHECK_RE.findall(htext))
            if h_eq < b_eq and h_wk > b_wk:
                m_wk = _WEAK_CHECK_RE.search(htext)
                ln = _line_of(htext, m_wk.start()) if m_wk else 1
                hits.append(_make_hit("weakened_assertion", lang, "RULE-GATE-02", path, ln, "exact equality weakened to existence/range check"))

        # 2c. New skip markers (in test/feature files)
        if _TEST_FILE_RE.search(path):
            for s_lang, rx in _SKIP_PATTERNS:
                if s_lang != lang:
                    continue
                b_skips = len(rx.findall(btext))
                h_matches = list(rx.finditer(htext))
                if len(h_matches) > b_skips:
                    for m in h_matches[b_skips:]:
                        hits.append(_make_hit("new_skip_marker", lang, "RULE-GATE-02", path, _line_of(htext, m.start()), f"new skip marker {m.group(0).strip()}"))

        # 2d. Added coverage ignore pragmas (any source/test file)
        b_prag = len(_IGNORE_PRAGMA_RE.findall(btext))
        h_prag = list(_IGNORE_PRAGMA_RE.finditer(htext))
        if len(h_prag) > b_prag:
            for m in h_prag[b_prag:]:
                hits.append(_make_hit("added_coverage_exclusion", lang, "RULE-GATE-01", path, _line_of(htext, m.start()), f"added coverage ignore pragma {m.group(0).strip()}"))

        # 2e. Coverage/CI config checks: lowered threshold & added exclusions
        if _COVERAGE_CFG_RE.search(path):
            b_thr = _extract_thresholds(btext)
            h_thr = _extract_thresholds(htext)
            for key, b_vals in b_thr.items():
                h_vals = h_thr.get(key) or []
                b_min = min(v for v, _ in b_vals)
                if not h_vals:
                    hits.append(_make_hit("lowered_coverage_threshold", "config", "RULE-GATE-01", path, 1, f"removed coverage threshold {key}"))
                else:
                    for hv, hline in h_vals:
                        if hv < b_min:
                            hits.append(_make_hit("lowered_coverage_threshold", "config", "RULE-GATE-01", path, hline, f"lowered {key} from {b_min} to {hv}"))

            b_ex = [s for s, _ in _extract_exclusions(btext)]
            h_ex = _extract_exclusions(htext)
            if len(h_ex) > len(b_ex) or any(s not in b_ex for s, _ in h_ex):
                for s, ln in h_ex:
                    if s not in b_ex:
                        hits.append(_make_hit("added_coverage_exclusion", "config", "RULE-GATE-01", path, ln, f"added coverage exclusion: {s[:80]}"))

    # 3. Apply trusted exceptions
    excs = list(trusted_exceptions or [])
    for hit in hits:
        for exc in excs:
            if _match_exception(hit, exc, repo=repo, pr_number=pr_number, head_sha=head_sha, head_files=head_files):
                hit["waived"] = True
                hit["adr_id"] = str(exc["adr_id"])
                break

    unwaived = [h for h in hits if not h["waived"]]
    waived = [h for h in hits if h["waived"]]
    findings = [f"[BLOCKER][{h['rule_id']}] {h['file']}:{h['line']} {h['detail']}" for h in unwaived]
    reasons: list[str] = []
    for h in unwaived:
        if h["category"] not in reasons:
            reasons.append(h["category"])

    # Detect self-approved ADR in PR when unwaived hits exist
    adr_changed = any(
        _ADR_FILE_RE.search(p) and base_files.get(p) != head_files.get(p)
        for p in head_files
    )
    if adr_changed and unwaived and "self_approved_exception_rejected" not in reasons:
        reasons.append("self_approved_exception_rejected")

    ok = len(unwaived) == 0
    return {
        "ok": ok,
        "status": "GREEN" if ok else "RED",
        "head_sha": head_sha,
        "hits": hits,
        "unwaived_hits": unwaived,
        "waived_hits": waived,
        "findings": findings,
        "reasons": reasons,
    }


def load_trusted_exceptions(path: str | pathlib.Path) -> dict[str, Any]:
    """Load external read-only JSON exception registry; fails closed if writable."""
    p = pathlib.Path(os.path.expanduser(str(path)))
    if not p.exists():
        return {"ok": True, "exceptions": [], "reason": None}
    mode = p.stat().st_mode
    if bool(mode & 0o222):
        return {"ok": False, "exceptions": [], "reason": "writable_exception_source"}
    raw = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        excs = [e for e in raw if isinstance(e, dict)]
    elif isinstance(raw, dict) and isinstance(raw.get("exceptions"), list):
        excs = [e for e in raw["exceptions"] if isinstance(e, dict)]
    else:
        return {"ok": False, "exceptions": [], "reason": "invalid_exception_source"}
    return {"ok": True, "exceptions": excs, "reason": None}


def _git_out(repo_path: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo_path, check=True, text=True, capture_output=True).stdout


def _git_tree_files(repo_path: pathlib.Path, ref: str, paths: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for rel in paths:
        r = subprocess.run(["git", "show", f"{ref}:{rel}"], cwd=repo_path, text=True, capture_output=True)
        if r.returncode == 0:
            out[rel] = r.stdout
    return out


def scan_git_diff(
    repo_path: str | pathlib.Path,
    base_ref: str,
    head_ref: str,
    *,
    repo: str = "",
    pr_number: int | None = None,
    trusted_exceptions: list[dict[str, Any]] | None = None,
    trusted_exceptions_file: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Scan merge-base(base_ref, head_ref)..head_ref via read-only git plumbing."""
    rp = pathlib.Path(repo_path)
    head_sha = _git_out(rp, "rev-parse", head_ref).strip()
    merge_base = _git_out(rp, "merge-base", base_ref, head_ref).strip()
    changed_raw = _git_out(rp, "diff", "--name-only", f"{merge_base}..{head_sha}").strip()
    changed = [line.strip() for line in changed_raw.splitlines() if line.strip()]

    excs: list[dict[str, Any]] = list(trusted_exceptions or [])
    if trusted_exceptions_file is not None:
        loaded = load_trusted_exceptions(trusted_exceptions_file)
        if not loaded["ok"]:
            return {
                "ok": False,
                "status": "RED",
                "head_sha": head_sha,
                "hits": [],
                "unwaived_hits": [],
                "waived_hits": [],
                "findings": [f"[BLOCKER][RULE-GOV-04] {trusted_exceptions_file}:1 {loaded['reason']}"],
                "reasons": [str(loaded["reason"])],
            }
        excs.extend(loaded["exceptions"])

    base_files = _git_tree_files(rp, merge_base, changed)
    head_files = _git_tree_files(rp, head_sha, changed)
    return scan_diff(
        base_files,
        head_files,
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        trusted_exceptions=excs,
    )
