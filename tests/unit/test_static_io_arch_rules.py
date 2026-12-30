"""RED-first unit and contract tests for ORCH-11 (UC-ORCH-BACKLOG / ORCH-F-11): Static I/O rules and architecture tests per stack."""
from __future__ import annotations

import ast
import json
import pathlib

from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "features" / "backlog" / "orch_11.feature"
BASELINE_PATH = ROOT / "policy" / "static-io-baseline.json"


def test_orch_11_feature_file_parses_with_traceability():
    assert FEATURE.is_file(), f"missing Gherkin spec: {FEATURE}"
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    feat = doc["feature"]
    tags = {t["name"] for t in feat.get("tags") or []}
    for tag in ("@ORCH-11", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-11"):
        assert tag in tags
    scenarios = [ch["scenario"]["name"] for ch in feat["children"] if ch.get("scenario")]
    assert "ORCH-11 is implemented as described" in scenarios
    assert "File-system scan on a request or hot path blocks with file and line" in scenarios
    assert "Java architecture tests enforce Java 25 LTS and ArchUnit via single config loader" in scenarios


def test_orch_11_single_loader_config_defaults_and_fail_closed_validation():
    from orchestrator import config as C

    assert hasattr(C, "static_io_rules_env")
    defaults = C.static_io_rules_env(env={})
    assert defaults["enabled"] is True
    assert defaults["required_java_major"] == 25
    assert defaults["require_archunit"] is True
    assert defaults["baseline_path"].endswith("policy/static-io-baseline.json")
    assert "web.py" in ",".join(defaults["hot_path_patterns"])

    # Rejects non-25 Java versions (e.g. 21 or non-LTS 26), invalid booleans, NUL paths
    for bad_env in (
        {"STATIC_IO_JAVA_MAJOR": "21"},
        {"STATIC_IO_JAVA_MAJOR": "26"},
        {"STATIC_IO_JAVA_MAJOR": "abc"},
        {"STATIC_IO_RULES_ENABLED": "maybe"},
        {"STATIC_IO_BASELINE_PATH": "bad\x00.json"},
    ):
        with pytest.raises(C.ConfigError):
            C.static_io_rules_env(env=bad_env)


def test_orch_11_detects_hot_path_fs_scans_across_python_java_ts_and_go(tmp_path):
    from orchestrator import static_io_rules as SIR

    # Python hot-path file with os.walk, Path.rglob, os.listdir
    py_file = tmp_path / "web_handler.py"
    py_file.write_text(
        "import glob, os, pathlib\n"
        "def do_GET(req):\n"
        "    files = os.listdir('/var/data')\n"
        "    more = list(pathlib.Path('.').rglob('*.json'))\n"
        "    for r, d, f in os.walk('.'):\n"
        "        pass\n"
        "    return glob.glob('*.txt')\n",
        encoding="utf-8",
    )
    # Java controller with Files.walk
    java_file = tmp_path / "OrderController.java"
    java_file.write_text(
        "@RestController\n"
        "public class OrderController {\n"
        "    @GetMapping(\"/orders\")\n"
        "    public void list() throws Exception {\n"
        "        java.nio.file.Files.walk(java.nio.file.Path.of(\".\"));\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    # TypeScript handler with fs.readdirSync and Go handler with filepath.WalkDir
    ts_file = tmp_path / "apiHandler.ts"
    ts_file.write_text(
        "import fs from 'fs';\n"
        "export function handleRequest() {\n"
        "  return fs.readdirSync('./items');\n"
        "}\n",
        encoding="utf-8",
    )
    go_file = tmp_path / "http_handler.go"
    go_file.write_text(
        "package api\n"
        "import \"path/filepath\"\n"
        "func ServeHTTP() {\n"
        "    _ = filepath.WalkDir(\".\", nil)\n"
        "}\n",
        encoding="utf-8",
    )

    findings = SIR.scan_repository(tmp_path)
    fs_findings = [f for f in findings if f["rule_id"] == "IO-001-HOTPATH-FS-SCAN"]
    by_file = {f["file"]: f for f in fs_findings}
    assert "web_handler.py" in by_file and by_file["web_handler.py"]["line"] in (3, 4, 5, 7)
    assert "OrderController.java" in by_file and by_file["OrderController.java"]["line"] == 5
    assert "apiHandler.ts" in by_file and by_file["apiHandler.ts"]["line"] == 3
    assert "http_handler.go" in by_file and by_file["http_handler.go"]["line"] == 4


def test_orch_11_detects_query_or_remote_call_in_loop_and_unbounded_results(tmp_path):
    from orchestrator import static_io_rules as SIR

    py_hot = tmp_path / "request_handler.py"
    py_hot.write_text(
        "import urllib.request\n"
        "def handle_orders(db, ids):\n"
        "    rows = db.execute('SELECT * FROM orders').fetchall()\n"
        "    for oid in ids:\n"
        "        urllib.request.urlopen(f'http://127.0.0.1:8080/item/{oid}', timeout=2)\n"
        "        db.execute('SELECT * FROM line_items WHERE order_id = %s', (oid,))\n"
        "    return rows\n",
        encoding="utf-8",
    )
    java_hot = tmp_path / "LoanController.java"
    java_hot.write_text(
        "@RestController\n"
        "public class LoanController {\n"
        "    public void getAll(java.util.List<String> ids) {\n"
        "        var all = loanRepository.findAll();\n"
        "        for (String id : ids) {\n"
        "            loanRepository.findById(id);\n"
        "        }\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    findings = SIR.scan_repository(tmp_path)
    rules_by_file: dict[str, set[str]] = {}
    for f in findings:
        rules_by_file.setdefault(f["file"], set()).add(f["rule_id"])

    assert "IO-002-LOOP-REMOTE-OR-QUERY" in rules_by_file["request_handler.py"]
    assert "IO-003-UNBOUNDED-RESULT" in rules_by_file["request_handler.py"]
    assert "IO-002-LOOP-REMOTE-OR-QUERY" in rules_by_file["LoanController.java"]
    assert "IO-003-UNBOUNDED-RESULT" in rules_by_file["LoanController.java"]


def test_orch_11_java_25_lts_and_archunit_verifier(tmp_path):
    from orchestrator import config as C
    from orchestrator import static_io_rules as SIR

    cfg = C.static_io_rules_env(env={})

    # Valid Java 25 LTS Maven repo with ArchUnit dependency and ArchitectureTest.java
    good_java = tmp_path / "good-java"
    test_dir = good_java / "src" / "test" / "java" / "com" / "example"
    test_dir.mkdir(parents=True)
    (good_java / "pom.xml").write_text(
        "<project><properties><maven.compiler.release>25</maven.compiler.release></properties>"
        "<dependencies><dependency><groupId>com.tngtech.archunit</groupId>"
        "<artifactId>archunit-junit5</artifactId><version>1.4.0</version></dependency></dependencies></project>\n",
        encoding="utf-8",
    )
    (test_dir / "HexagonalArchitectureTest.java").write_text(
        "import com.tngtech.archunit.junit.AnalyzeClasses;\n@AnalyzeClasses public class HexagonalArchitectureTest {}\n",
        encoding="utf-8",
    )
    res_ok = SIR.verify_java_architecture_setup(good_java, cfg=cfg)
    assert res_ok["ok"] is True, res_ok["violations"]

    # Rejects Java 26 (non-LTS) or Java 21, and rejects missing ArchUnit
    bad_java = tmp_path / "bad-java"
    bad_java.mkdir()
    (bad_java / "pom.xml").write_text(
        "<project><properties><java.version>26</java.version></properties></project>\n",
        encoding="utf-8",
    )
    res_bad = SIR.verify_java_architecture_setup(bad_java, cfg=cfg)
    assert res_bad["ok"] is False
    joined = " | ".join(res_bad["violations"])
    assert "25" in joined
    assert "archunit" in joined.lower()


def test_orch_11_reviewed_baseline_blocks_only_new_violations_and_is_idempotent(tmp_path):
    from orchestrator import static_io_rules as SIR

    # 1. Live chief-orchestrator repo has reviewed baseline committed and 0 new unbaselined violations
    assert BASELINE_PATH.is_file(), f"missing reviewed baseline: {BASELINE_PATH}"
    live_eval1 = SIR.evaluate_repository(ROOT, baseline_path=BASELINE_PATH)
    live_eval2 = SIR.evaluate_repository(ROOT, baseline_path=BASELINE_PATH)
    assert live_eval1["ok"] is True, f"unbaselined violations in repo: {live_eval1['new_violations']}"
    assert live_eval1 == live_eval2  # idempotent

    # 2. Introducing a new violation on top of an existing baseline blocks and names file + line
    repo = tmp_path / "sample-repo"
    repo.mkdir()
    hot = repo / "web_routes.py"
    hot.write_text("import os\ndef do_GET():\n    return os.listdir('.')\n", encoding="utf-8")

    initial_findings = SIR.scan_repository(repo)
    assert len(initial_findings) == 1
    bfile = tmp_path / "baseline.json"
    SIR.write_baseline(bfile, initial_findings)

    # Existing baselined violation passes
    ev_base = SIR.evaluate_repository(repo, baseline_path=bfile)
    assert ev_base["ok"] is True
    assert len(ev_base["baselined_violations"]) == 1
    assert ev_base["new_violations"] == []

    # Planting a new violation blocks and reports exact file + line
    hot.write_text(
        "import os\ndef do_GET():\n    _ = os.listdir('.')\n    return list(os.walk('.'))\n",
        encoding="utf-8",
    )
    ev_new = SIR.evaluate_repository(repo, baseline_path=bfile)
    assert ev_new["ok"] is False
    assert len(ev_new["new_violations"]) == 1
    assert ev_new["new_violations"][0]["file"] == "web_routes.py"
    assert ev_new["new_violations"][0]["line"] == 4

    # Corrupt baseline fails closed with ValueError and writes no partial files
    bad_bfile = tmp_path / "corrupt.json"
    bad_bfile.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValueError):
        SIR.load_baseline(bad_bfile)


def test_orch_11_zero_redis_and_single_loader_hygiene():
    src = (ROOT / "src" / "orchestrator" / "static_io_rules.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "redis" not in alias.name.lower()
        elif isinstance(node, ast.ImportFrom):
            assert "redis" not in (node.module or "").lower()
    assert "os.environ.get(" not in src and "os.getenv(" not in src and "os.environ[" not in src
