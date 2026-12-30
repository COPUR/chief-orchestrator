"""PLT-791 (UC-PLT-791 / parent PLT-749): Java and Gradle build memory cap and POSIX file-lock serializer.

Applies configured JVM heap and metaspace limits, caps Gradle worker concurrency, disables the
Gradle daemon by default, and serializes concurrent heavy builds via a POSIX flock file lock.
Zero Redis, zero new runtime dependencies; all limits and timeouts come from the single config loader.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import os
import pathlib
import signal
import subprocess
import sys
import time
from typing import Any, Iterator, Mapping, Sequence

from . import config as _cfg

EXIT_CONFIG_ERROR = 2
EXIT_LOCK_TIMEOUT = 124

_GRADLE_BINS = frozenset({"gradle", "gradlew"})


class BuildLockTimeoutError(TimeoutError):
    """Raised when a heavy build waits longer than the configured lock timeout."""


def _append_flags(existing: str, flags: Sequence[str]) -> str:
    tokens = existing.split() if existing else []
    out = list(tokens)
    for flag in flags:
        if flag not in out:
            out.append(flag)
    return " ".join(out)


def build_java_env(
    cfg: Mapping[str, Any],
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build child process environment with JVM heap/metaspace and Gradle caps applied."""
    env = dict(os.environ if base_env is None else base_env)
    heap_flag = f"-Xmx{int(cfg['max_heap_mb'])}m"
    meta_flag = f"-XX:MaxMetaspaceSize={int(cfg['max_metaspace_mb'])}m"
    daemon_val = "true" if cfg["gradle_daemon"] else "false"
    workers_val = str(int(cfg["gradle_max_workers"]))

    jvm_flags = (heap_flag, meta_flag)
    gradle_flags = (
        heap_flag,
        meta_flag,
        f"-Dorg.gradle.daemon={daemon_val}",
        f"-Dorg.gradle.workers.max={workers_val}",
    )

    env["JAVA_TOOL_OPTIONS"] = _append_flags(env.get("JAVA_TOOL_OPTIONS", ""), jvm_flags)
    env["MAVEN_OPTS"] = _append_flags(env.get("MAVEN_OPTS", ""), jvm_flags)
    env["GRADLE_OPTS"] = _append_flags(env.get("GRADLE_OPTS", ""), gradle_flags)
    return env


def prepare_command(command: Sequence[str], cfg: Mapping[str, Any]) -> list[str]:
    """Inject Gradle daemon/worker caps when wrapping gradle/gradlew; leave other commands intact."""
    cmd = list(command)
    if not cmd:
        return cmd
    exe = pathlib.Path(cmd[0]).name.lower()
    if exe not in _GRADLE_BINS:
        return cmd
    args = cmd[1:]
    extra: list[str] = []
    if not cfg["gradle_daemon"] and "--no-daemon" not in args and "--daemon" not in args:
        extra.append("--no-daemon")
    if not any(a == "--max-workers" or a.startswith("--max-workers=") for a in args):
        extra.append(f"--max-workers={int(cfg['gradle_max_workers'])}")
    return [cmd[0], *extra, *args]


class BuildLock:
    """Bounded POSIX flock exclusive lock for serializing heavy Java/Gradle builds."""

    def __init__(self, lock_path: str | pathlib.Path, *, timeout_s: float, poll_s: float = 0.05) -> None:
        self.lock_path = pathlib.Path(os.path.expanduser(str(lock_path)))
        self.timeout_s = float(timeout_s)
        self.poll_s = float(poll_s)

    @contextlib.contextmanager
    def acquire(self) -> Iterator[None]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+", encoding="utf-8")
        acquired = False
        deadline = time.monotonic() + self.timeout_s
        try:
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BuildLockTimeoutError(
                            f"timed out after {self.timeout_s:.2f}s waiting for build lock"
                        )
                    time.sleep(min(self.poll_s, remaining))
            fh.seek(0)
            fh.truncate()
            ts = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            fh.write(f"pid={os.getpid()} acquired_at={ts}\n")
            fh.flush()
            yield
        finally:
            try:
                if acquired:
                    fh.seek(0)
                    fh.truncate()
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()


def _terminate_process_group(proc: subprocess.Popen[Any], signum: int) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signum)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=2.0)


def run_wrapped_build(
    command: Sequence[str],
    *,
    cfg: Mapping[str, Any] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> int:
    """Acquire the build lock, apply memory/worker caps, execute command, and preserve exit code."""
    if not command:
        raise _cfg.ConfigError("no build command specified")
    eff = dict(cfg) if cfg is not None else _cfg.java_build_wrapper_env(
        None if base_env is None else dict(base_env)
    )
    child_env = build_java_env(eff, base_env=base_env)
    prepared = prepare_command(command, eff)
    lock = BuildLock(
        eff["lock_path"],
        timeout_s=float(eff["lock_timeout_s"]),
        poll_s=float(eff["lock_poll_s"]),
    )

    with lock.acquire():
        proc = subprocess.Popen(prepared, env=child_env, start_new_session=True)
        received_signal: list[int] = []
        prev_handlers: dict[int, Any] = {}

        def _handle_sig(signum: int, _frame: Any) -> None:
            received_signal.append(signum)
            _terminate_process_group(proc, signum)

        for sig in (signal.SIGTERM, signal.SIGINT):
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_sig)

        try:
            rc = proc.wait()
        finally:
            for sig, prev in prev_handlers.items():
                signal.signal(sig, prev)
            if proc.poll() is None:
                _terminate_process_group(proc, signal.SIGTERM)

        if received_signal:
            return 128 + received_signal[0]
        return (128 + (-rc)) if rc < 0 else int(rc)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--":
        args = args[1:]
    if not args:
        print("java-build-wrapper: missing command to execute", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    try:
        return run_wrapped_build(args)
    except _cfg.ConfigError as exc:
        print(f"java-build-wrapper: configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    except BuildLockTimeoutError as exc:
        print(f"java-build-wrapper: {exc}", file=sys.stderr)
        return EXIT_LOCK_TIMEOUT


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
