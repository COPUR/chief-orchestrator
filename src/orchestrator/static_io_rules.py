"""ORCH-11 (UC-ORCH-BACKLOG / ORCH-F-11): Static I/O rules and per-stack architecture tests.

Enforces across Python, Java, TypeScript/JS, and Go:
  - IO-001-HOTPATH-FS-SCAN: blocks directory walks, listings, and glob scans on request/hot paths.
  - IO-002-LOOP-REMOTE-OR-QUERY: blocks database queries and remote HTTP/RPC calls inside loops.
  - IO-003-UNBOUNDED-RESULT: blocks unbounded result-set loads (`fetchall()`, `.findAll()`, un-LIMITed `SELECT`) on hot paths.
  - Java 25 LTS + ArchUnit verification configured solely via `orchestrator.config.static_io_rules_env`.
  - Reviewed baseline support so existing violations are inventoried while any new violation blocks with file + line.
"""
from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import os
import pathlib
import re
from typing import Any, Mapping, Sequence

from . import config as _cfg

RULE_FS_SCAN = "IO-001-HOTPATH-FS-SCAN"
RULE_LOOP_IO = "IO-002-LOOP-REMOTE-OR-QUERY"
RULE_UNBOUNDED = "IO-003-UNBOUNDED-RESULT"

_SKIP_DIRS = frozenset({".git", ".venv", ".venv-ci", "venv", "node_modules", "__pycache__", "target", "build", "dist", "tests", "test"})

_PY_FS_CALLS = frozenset({"os.walk", "os.listdir", "os.scandir", "glob.glob", "glob.iglob"})
_PY_FS_METHODS = frozenset({"glob", "rglob", "iterdir"})
_PY_REMOTE_OR_QUERY_CALLS = frozenset(
    {
        "urllib.request.urlopen",
        "urlopen",
        "requests.get",
        "requests.post",
        "requests.put",
        "requests.delete",
        "requests.request",
        "httpx.get",
        "httpx.post",
        "subprocess.run",
        "subprocess.check_output",
    }
)
_PY_QUERY_METHODS = frozenset({"execute", "executemany", "_psql"})
_SELECT_NO_LIMIT_RE = re.compile(r"\bSELECT\b(?![\s\S]*\bLIMIT\b)", re.IGNORECASE)

_OTHER_FS_SCAN_RE = re.compile(
    r"\b(?:Files\.(?:walk|walkFileTree|find|list)|\.listFiles\s*\(|fs\.(?:readdir|readdirSync|promises\.readdir)|filepath\.(?:Walk|WalkDir)|os\.ReadDir)\b"
)
_OTHER_LOOP_START_RE = re.compile(r"\b(?:for|while)\s*\(|\bfor\s+[A-Za-z0-9_,\s:=]+\s+range\b|\.forEach\s*\(")
_OTHER_REMOTE_OR_QUERY_RE = re.compile(
    r"\b(?:[A-Za-z0-9_]*(?:Repository|Repo|Dao|Client|Template)\.(?:find\w*|query\w*|execute\w*|get\w*|post\w*)|fetch\s*\(|axios\.\w+\s*\(|http\.(?:Get|Post|Do)\s*\()"
)
_OTHER_UNBOUNDED_RE = re.compile(r"\.[A-Za-z0-9_]*findAll\s*\(\s*\)")

_JAVA_VER_PATTERNS = (
    re.compile(r"<maven\.compiler\.release>\s*(\d+)\s*</maven\.compiler\.release>"),
    re.compile(r"<java\.version>\s*(\d+)\s*</java\.version>"),
    re.compile(r"JavaLanguageVersion\.of\(\s*(\d+)\s*\)"),
    re.compile(r"sourceCompatibility\s*=\s*['\"]?(\d+)['\"]?"),
)


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _method_name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _fingerprint(finding: Mapping[str, Any]) -> str:
    raw = f"{finding['file']}|{finding['rule_id']}|{finding['symbol']}|{finding['detail']}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _is_hot_path_file(rel_path: str, patterns: Sequence[str]) -> bool:
    name = pathlib.PurePosixPath(rel_path).name
    return any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel_path, pat) for pat in patterns)


def _scan_python_file(rel_path: str, text: str) -> list[dict[str, Any]]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []

    findings: list[dict[str, Any]] = []

    def _add(line: int, rule_id: str, symbol: str, detail: str) -> None:
        rec = {"file": rel_path, "line": int(line), "rule_id": rule_id, "symbol": symbol, "detail": detail}
        rec["fingerprint"] = _fingerprint(rec)
        findings.append(rec)

    def _walk(node: ast.AST, *, current_fn: str, in_loop: bool) -> None:
        for child in ast.iter_child_nodes(node):
            fn_name = current_fn
            loop_flag = in_loop
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_name = child.name
                loop_flag = False
            elif isinstance(child, (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                loop_flag = True

            if isinstance(child, ast.Call):
                cname = _call_name(child.func)
                mname = _method_name(child.func)
                line = getattr(child, "lineno", 1)

                if cname in _PY_FS_CALLS or mname in _PY_FS_METHODS:
                    _add(line, RULE_FS_SCAN, fn_name, f"file-system scan ({cname or mname}) on hot path")

                if loop_flag and (cname in _PY_REMOTE_OR_QUERY_CALLS or mname in _PY_QUERY_METHODS):
                    _add(line, RULE_LOOP_IO, fn_name, f"query or remote call ({cname or mname}) inside loop")

                if mname == "fetchall":
                    _add(line, RULE_UNBOUNDED, fn_name, "unbounded fetchall() on hot path")
                elif mname in _PY_QUERY_METHODS and child.args:
                    first = child.args[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str) and _SELECT_NO_LIMIT_RE.search(first.value):
                        _add(line, RULE_UNBOUNDED, fn_name, "unbounded SELECT without LIMIT on hot path")

            _walk(child, current_fn=fn_name, in_loop=loop_flag)

    _walk(tree, current_fn="<module>", in_loop=False)
    return findings


def _scan_other_stack_file(rel_path: str, text: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    loop_depth = 0
    loop_brace_levels: list[int] = []
    brace_depth = 0

    def _add(line: int, rule_id: str, detail: str) -> None:
        rec = {"file": rel_path, "line": int(line), "rule_id": rule_id, "symbol": pathlib.PurePosixPath(rel_path).stem, "detail": detail}
        rec["fingerprint"] = _fingerprint(rec)
        findings.append(rec)

    for idx, raw_line in enumerate(text.splitlines(), start=1):
        code = raw_line.split("//", 1)[0]
        if _OTHER_FS_SCAN_RE.search(code):
            _add(idx, RULE_FS_SCAN, "file-system scan on request/hot path")
        if _OTHER_UNBOUNDED_RE.search(code):
            _add(idx, RULE_UNBOUNDED, "unbounded findAll() without pagination on hot path")
        if loop_depth > 0 and _OTHER_REMOTE_OR_QUERY_RE.search(code):
            _add(idx, RULE_LOOP_IO, "query or remote call inside loop")

        started_loop = bool(_OTHER_LOOP_START_RE.search(code))
        opens = code.count("{")
        closes = code.count("}")
        if started_loop:
            loop_depth += 1
            loop_brace_levels.append(brace_depth + max(1, opens))
        brace_depth += opens - closes
        while loop_brace_levels and brace_depth < loop_brace_levels[-1]:
            loop_brace_levels.pop()
            loop_depth = max(0, loop_depth - 1)

    return findings


def scan_repository(
    repo_root: str | pathlib.Path,
    *,
    cfg: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Scan all hot-path source files in repo_root for static I/O violations."""
    eff = dict(cfg) if cfg is not None else _cfg.static_io_rules_env()
    if not eff.get("enabled", True):
        return []
    root = pathlib.Path(repo_root).resolve()
    patterns = tuple(eff["hot_path_patterns"])
    findings: list[dict[str, Any]] = []

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for fname in sorted(filenames):
            if not fname.endswith((".py", ".java", ".ts", ".tsx", ".js", ".go")):
                continue
            full = pathlib.Path(dirpath) / fname
            rel = full.relative_to(root).as_posix()
            if not _is_hot_path_file(rel, patterns):
                continue
            text = full.read_text(encoding="utf-8", errors="replace")
            if fname.endswith(".py"):
                findings.extend(_scan_python_file(rel, text))
            else:
                findings.extend(_scan_other_stack_file(rel, text))

    findings.sort(key=lambda f: (f["file"], f["line"], f["rule_id"], f["fingerprint"]))
    return findings


def verify_java_architecture_setup(
    repo_root: str | pathlib.Path,
    *,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify a Java repository enforces Java 25 LTS and ArchUnit architecture tests."""
    eff = dict(cfg) if cfg is not None else _cfg.static_io_rules_env()
    req_major = int(eff["required_java_major"])
    root = pathlib.Path(repo_root).resolve()
    build_files = [p for p in (root / "pom.xml", root / "build.gradle", root / "build.gradle.kts") if p.is_file()]
    if not build_files:
        return {"ok": False, "violations": ["no Maven pom.xml or Gradle build file found"]}

    combined = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in build_files)
    violations: list[str] = []

    versions: set[int] = set()
    for pat in _JAVA_VER_PATTERNS:
        for m in pat.finditer(combined):
            versions.add(int(m.group(1)))
    if not versions:
        violations.append(f"missing explicit Java {req_major} LTS target in build configuration")
    elif versions != {req_major}:
        violations.append(f"Java target must be {req_major} LTS only (found {sorted(versions)})")

    if eff.get("require_archunit", True):
        if "com.tngtech.archunit" not in combined and "archunit" not in combined.lower():
            violations.append("missing ArchUnit dependency (com.tngtech.archunit) in Java build configuration")
        arch_tests = list((root / "src" / "test").rglob("*Arch*Test.java")) if (root / "src" / "test").is_dir() else []
        if not arch_tests:
            violations.append("missing *Arch*Test.java architecture test suite under src/test")

    return {"ok": len(violations) == 0, "java_versions": sorted(versions), "violations": violations}


def write_baseline(path: str | pathlib.Path, findings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Write a deterministic reviewed static I/O baseline JSON file atomically."""
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    entries = [
        {
            "fingerprint": str(f["fingerprint"]),
            "file": str(f["file"]),
            "line": int(f["line"]),
            "rule_id": str(f["rule_id"]),
            "symbol": str(f["symbol"]),
            "detail": str(f["detail"]),
        }
        for f in sorted(findings, key=lambda x: (str(x["file"]), int(x["line"]), str(x["fingerprint"])))
    ]
    doc = {"schema": "static-io-baseline/1.0", "entries": entries}
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return doc


def load_baseline(path: str | pathlib.Path) -> set[str]:
    """Load reviewed baseline fingerprints; fail closed on malformed JSON or schema."""
    p = pathlib.Path(path)
    if not p.is_file():
        return set()
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"corrupt static I/O baseline JSON: {p.name}") from exc
    if not isinstance(doc, Mapping) or not isinstance(doc.get("entries"), list):
        raise ValueError(f"invalid static I/O baseline structure in {p.name}")
    fps: set[str] = set()
    for entry in doc["entries"]:
        if not isinstance(entry, Mapping) or not str(entry.get("fingerprint") or "").strip():
            raise ValueError("baseline entry missing fingerprint")
        fps.add(str(entry["fingerprint"]))
    return fps


def evaluate_repository(
    repo_root: str | pathlib.Path,
    *,
    baseline_path: str | pathlib.Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate repository hot-path static I/O rules against the reviewed baseline."""
    eff = dict(cfg) if cfg is not None else _cfg.static_io_rules_env()
    bpath = pathlib.Path(baseline_path) if baseline_path is not None else pathlib.Path(eff["baseline_path"])
    known = load_baseline(bpath)
    findings = scan_repository(repo_root, cfg=eff)
    baselined = [f for f in findings if f["fingerprint"] in known]
    new_v = [f for f in findings if f["fingerprint"] not in known]
    return {
        "ok": len(new_v) == 0,
        "total_findings": len(findings),
        "baselined_violations": baselined,
        "new_violations": new_v,
    }
