"""RED-first unit and wrapper tests for PLT-791 (UC-PLT-791 / parent PLT-749).

Verifies:
  - Gherkin specification traceability and scenario coverage.
  - Single configuration loader (`orchestrator.config.java_build_wrapper_env`) defaults,
    overrides, and fail-closed rejection of invalid values.
  - JVM heap/metaspace capping, Gradle worker cap, and daemon-off default.
  - POSIX file lock serialization across concurrent `bin/java-build-wrapper.sh` processes,
    exact exit-code preservation, lock release on normal exit/failure/SIGTERM, and distinct
    nonzero timeout exit status without starting the wrapped command.
  - Zero Redis and single-loader hygiene.
"""
from __future__ import annotations

import ast
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "features" / "plt_791_java_gradle_build_memory_cap.feature"
WRAPPER = ROOT / "bin" / "java-build-wrapper.sh"


def _wrapper_env(tmp_path: pathlib.Path, **overrides: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "JAVA_BUILD_LOCK_PATH": str(tmp_path / "java-build.lock"),
        "JAVA_BUILD_LOCK_TIMEOUT_S": "5",
        "JAVA_BUILD_LOCK_POLL_S": "0.02",
        **overrides,
    }
    return env


def test_plt_791_feature_file_parses_with_traceability():
    assert FEATURE.is_file(), f"missing Gherkin spec: {FEATURE}"
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    feat = doc["feature"]
    tags = {t["name"] for t in feat.get("tags") or []}
    for tag in ("@PLT-791", "@UC-PLT-791", "@PLT-FS-791", "@PLT-F-791"):
        assert tag in tags, f"missing tag {tag}"
    scenarios = [ch["scenario"]["name"] for ch in feat["children"] if ch.get("scenario")]
    assert "Heavy Java builds serialize with capped heap" in scenarios
    assert "Build lock is released after failure" in scenarios
    assert "Waiting build times out" in scenarios


def test_plt_791_config_defaults_overrides_and_invalid_values():
    from orchestrator import config as C

    assert hasattr(C, "java_build_wrapper_env")
    defaults = C.java_build_wrapper_env(env={})
    assert defaults["max_heap_mb"] == 1536
    assert defaults["max_metaspace_mb"] == 384
    assert defaults["gradle_max_workers"] == 2
    assert defaults["gradle_daemon"] is False
    assert defaults["lock_timeout_s"] == 300.0
    assert defaults["lock_poll_s"] == 0.05
    assert defaults["lock_path"].endswith("var/locks/java-build.lock")

    custom = C.java_build_wrapper_env(
        env={
            "JAVA_BUILD_MAX_HEAP_MB": "1024",
            "JAVA_BUILD_MAX_METASPACE_MB": "256",
            "JAVA_BUILD_GRADLE_MAX_WORKERS": "3",
            "JAVA_BUILD_GRADLE_DAEMON": "true",
            "JAVA_BUILD_LOCK_TIMEOUT_S": "12.5",
            "JAVA_BUILD_LOCK_POLL_S": "0.1",
            "JAVA_BUILD_LOCK_PATH": "/tmp/custom-java-build.lock",
        }
    )
    assert custom["max_heap_mb"] == 1024
    assert custom["max_metaspace_mb"] == 256
    assert custom["gradle_max_workers"] == 3
    assert custom["gradle_daemon"] is True
    assert custom["lock_timeout_s"] == 12.5
    assert custom["lock_poll_s"] == 0.1
    assert custom["lock_path"] == "/tmp/custom-java-build.lock"

    for bad_env in (
        {"JAVA_BUILD_MAX_HEAP_MB": "0"},
        {"JAVA_BUILD_MAX_HEAP_MB": "64"},
        {"JAVA_BUILD_MAX_HEAP_MB": "99999"},
        {"JAVA_BUILD_MAX_HEAP_MB": "abc"},
        {"JAVA_BUILD_MAX_METASPACE_MB": "16"},
        {"JAVA_BUILD_MAX_METASPACE_MB": "9999"},
        {"JAVA_BUILD_GRADLE_MAX_WORKERS": "0"},
        {"JAVA_BUILD_GRADLE_MAX_WORKERS": "32"},
        {"JAVA_BUILD_GRADLE_DAEMON": "maybe"},
        {"JAVA_BUILD_LOCK_TIMEOUT_S": "0"},
        {"JAVA_BUILD_LOCK_TIMEOUT_S": "-5"},
        {"JAVA_BUILD_LOCK_TIMEOUT_S": "nan"},
        {"JAVA_BUILD_LOCK_TIMEOUT_S": "99999"},
        {"JAVA_BUILD_LOCK_POLL_S": "0"},
        {"JAVA_BUILD_LOCK_POLL_S": "60"},
        {"JAVA_BUILD_LOCK_PATH": "bad\x00path"},
    ):
        with pytest.raises(C.ConfigError):
            C.java_build_wrapper_env(env=bad_env)


def test_plt_791_env_caps_and_gradle_command_preparation():
    from orchestrator import config as C
    from orchestrator import java_build_wrapper as JBW

    cfg = C.java_build_wrapper_env(
        env={
            "JAVA_BUILD_MAX_HEAP_MB": "1024",
            "JAVA_BUILD_MAX_METASPACE_MB": "256",
            "JAVA_BUILD_GRADLE_MAX_WORKERS": "2",
        }
    )
    env = JBW.build_java_env(cfg, base_env={"JAVA_TOOL_OPTIONS": "-Dfile.encoding=UTF-8"})
    assert "-Dfile.encoding=UTF-8" in env["JAVA_TOOL_OPTIONS"]
    assert "-Xmx1024m" in env["JAVA_TOOL_OPTIONS"]
    assert "-XX:MaxMetaspaceSize=256m" in env["JAVA_TOOL_OPTIONS"]
    assert "-Xmx1024m" in env["MAVEN_OPTS"]
    assert "-XX:MaxMetaspaceSize=256m" in env["MAVEN_OPTS"]
    assert "-Xmx1024m" in env["GRADLE_OPTS"]
    assert "-Dorg.gradle.daemon=false" in env["GRADLE_OPTS"]
    assert "-Dorg.gradle.workers.max=2" in env["GRADLE_OPTS"]

    gradle_cmd = JBW.prepare_command(["./gradlew", "test"], cfg)
    assert "--no-daemon" in gradle_cmd
    assert "--max-workers=2" in gradle_cmd

    # Respects explicit caller flags without duplicating
    explicit_cmd = JBW.prepare_command(["gradle", "--no-daemon", "--max-workers=1", "build"], cfg)
    assert explicit_cmd.count("--no-daemon") == 1
    assert "--max-workers=2" not in explicit_cmd

    # Non-Gradle commands keep original args untouched
    mvn_cmd = JBW.prepare_command(["mvn", "test"], cfg)
    assert mvn_cmd == ["mvn", "test"]

    # Daemon enabled override
    daemon_cfg = C.java_build_wrapper_env(env={"JAVA_BUILD_GRADLE_DAEMON": "true"})
    daemon_env = JBW.build_java_env(daemon_cfg, base_env={})
    assert "-Dorg.gradle.daemon=true" in daemon_env["GRADLE_OPTS"]
    assert "--no-daemon" not in JBW.prepare_command(["./gradlew", "test"], daemon_cfg)


def test_plt_791_concurrent_builds_serialize_with_capped_memory(tmp_path):
    assert WRAPPER.is_file() and os.access(WRAPPER, os.X_OK), f"wrapper must be executable: {WRAPPER}"
    trace_file = tmp_path / "trace.jsonl"
    fake_build = (
        "import json, os, pathlib, time; "
        f"p = pathlib.Path({str(trace_file)!r}); "
        "t0 = time.monotonic(); "
        "time.sleep(0.25); "
        "t1 = time.monotonic(); "
        "rec = {'pid': os.getpid(), 'start': t0, 'end': t1, "
        "'java_opts': os.environ.get('JAVA_TOOL_OPTIONS', ''), "
        "'gradle_opts': os.environ.get('GRADLE_OPTS', '')}; "
        "p.open('a', encoding='utf-8').write(json.dumps(rec) + '\\n')"
    )
    env = _wrapper_env(
        tmp_path,
        JAVA_BUILD_MAX_HEAP_MB="768",
        JAVA_BUILD_MAX_METASPACE_MB="192",
        JAVA_BUILD_GRADLE_MAX_WORKERS="1",
    )
    cmd = [str(WRAPPER), sys.executable, "-c", fake_build]
    p1 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
    finally:
        for proc in (p1, p2):
            if proc.poll() is None:
                proc.kill()
    assert p1.returncode == 0, err1 + out1
    assert p2.returncode == 0, err2 + out2

    rows = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 2
    rows.sort(key=lambda r: r["start"])
    assert rows[1]["start"] >= rows[0]["end"] - 0.005, f"concurrent builds overlapped: {rows}"
    for r in rows:
        assert "-Xmx768m" in r["java_opts"]
        assert "-XX:MaxMetaspaceSize=192m" in r["java_opts"]
        assert "-Dorg.gradle.daemon=false" in r["gradle_opts"]
        assert "-Dorg.gradle.workers.max=1" in r["gradle_opts"]


def test_plt_791_lock_released_after_failure_and_termination(tmp_path):
    env = _wrapper_env(tmp_path)

    # 1. Failing build preserves exact nonzero exit code and releases lock
    fail_res = subprocess.run(
        [str(WRAPPER), sys.executable, "-c", "import sys; sys.exit(42)"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert fail_res.returncode == 42

    next_res = subprocess.run(
        [str(WRAPPER), sys.executable, "-c", "print('after-failure-ok')"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert next_res.returncode == 0
    assert "after-failure-ok" in next_res.stdout

    # 2. Terminated build (SIGTERM) releases lock so next build runs
    started = tmp_path / "holder.started"
    holder = subprocess.Popen(
        [
            str(WRAPPER),
            sys.executable,
            "-c",
            f"import pathlib, time; pathlib.Path({str(started)!r}).write_text('1'); time.sleep(30)",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started.exists(), "holder build did not start in time"
        holder.send_signal(signal.SIGTERM)
        holder.wait(timeout=10)
        assert holder.returncode != 0
    finally:
        if holder.poll() is None:
            holder.kill()

    after_term = subprocess.run(
        [str(WRAPPER), sys.executable, "-c", "print('after-term-ok')"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert after_term.returncode == 0
    assert "after-term-ok" in after_term.stdout


def test_plt_791_waiting_build_times_out_without_starting(tmp_path):
    from orchestrator import java_build_wrapper as JBW

    started = tmp_path / "busy.started"
    marker = tmp_path / "should_not_run.marker"
    holder_env = _wrapper_env(tmp_path, JAVA_BUILD_LOCK_TIMEOUT_S="5")
    holder = subprocess.Popen(
        [
            str(WRAPPER),
            sys.executable,
            "-c",
            f"import pathlib, time; pathlib.Path({str(started)!r}).write_text('1'); time.sleep(10)",
        ],
        env=holder_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started.exists(), "holder did not acquire lock in time"

        waiter_env = _wrapper_env(tmp_path, JAVA_BUILD_LOCK_TIMEOUT_S="0.2", JAVA_BUILD_LOCK_POLL_S="0.02")
        waiter = subprocess.run(
            [
                str(WRAPPER),
                sys.executable,
                "-c",
                f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran')",
            ],
            env=waiter_env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert waiter.returncode == JBW.EXIT_LOCK_TIMEOUT
        assert waiter.returncode != 0
        assert not marker.exists(), "timed-out build must never start the wrapped command"
    finally:
        holder.terminate()
        try:
            holder.wait(timeout=5)
        except subprocess.TimeoutExpired:
            holder.kill()


def test_plt_791_cli_errors_and_hygiene(tmp_path):
    from orchestrator import java_build_wrapper as JBW

    # Missing command -> config error exit code
    assert JBW.main([]) == JBW.EXIT_CONFIG_ERROR
    assert JBW.main(["--"]) == JBW.EXIT_CONFIG_ERROR

    # Invalid config env via wrapper -> distinct config error exit code
    bad_res = subprocess.run(
        [str(WRAPPER), sys.executable, "-c", "print('nope')"],
        env=_wrapper_env(tmp_path, JAVA_BUILD_MAX_HEAP_MB="bad"),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert bad_res.returncode == JBW.EXIT_CONFIG_ERROR

    # Zero Redis and single-loader compliance in java_build_wrapper.py
    src = (ROOT / "src" / "orchestrator" / "java_build_wrapper.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "redis" not in alias.name.lower()
        elif isinstance(node, ast.ImportFrom):
            assert "redis" not in (node.module or "").lower()
    assert "os.environ.get(" not in src and "os.getenv(" not in src and "os.environ[" not in src


def test_plt_791_in_process_lock_run_and_cli_paths(tmp_path, monkeypatch):
    from orchestrator import config as C
    from orchestrator import java_build_wrapper as JBW

    lock_file = tmp_path / "inproc.lock"
    cfg = C.java_build_wrapper_env(
        env={
            "JAVA_BUILD_LOCK_PATH": str(lock_file),
            "JAVA_BUILD_LOCK_TIMEOUT_S": "0.15",
            "JAVA_BUILD_LOCK_POLL_S": "0.02",
        }
    )

    assert JBW.prepare_command([], cfg) == []

    with pytest.raises(C.ConfigError):
        JBW.run_wrapped_build([], cfg=cfg)

    # In-process success and nonzero exit preservation
    assert JBW.run_wrapped_build([sys.executable, "-c", "pass"], cfg=cfg, base_env={"PATH": os.environ.get("PATH", "")}) == 0
    assert JBW.run_wrapped_build([sys.executable, "-c", "import sys; sys.exit(7)"], cfg=cfg, base_env={"PATH": os.environ.get("PATH", "")}) == 7

    # In-process lock contention -> BuildLockTimeoutError and main() -> EXIT_LOCK_TIMEOUT
    holder_lock = JBW.BuildLock(lock_file, timeout_s=1.0, poll_s=0.02)
    waiter_lock = JBW.BuildLock(lock_file, timeout_s=0.1, poll_s=0.02)
    with holder_lock.acquire():
        with pytest.raises(JBW.BuildLockTimeoutError):
            with waiter_lock.acquire():
                pass  # pragma: no cover

        monkeypatch.setenv("JAVA_BUILD_LOCK_PATH", str(lock_file))
        monkeypatch.setenv("JAVA_BUILD_LOCK_TIMEOUT_S", "0.1")
        monkeypatch.setenv("JAVA_BUILD_LOCK_POLL_S", "0.02")
        assert JBW.main(["--", sys.executable, "-c", "pass"]) == JBW.EXIT_LOCK_TIMEOUT

    # In-process main() success after lock release and config error path
    assert JBW.main(["--", sys.executable, "-c", "pass"]) == 0
    monkeypatch.setenv("JAVA_BUILD_MAX_HEAP_MB", "invalid")
    assert JBW.main([sys.executable, "-c", "pass"]) == JBW.EXIT_CONFIG_ERROR

    # Direct process group termination helper
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True)
    JBW._terminate_process_group(sleeper, signal.SIGTERM)
    assert sleeper.poll() is not None
    # Already exited process is a safe no-op
    JBW._terminate_process_group(sleeper, signal.SIGTERM)

