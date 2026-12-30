"""Deterministic Trivy DB preflight guard, single-flight bootstrap, and fail-fast classifier (PLT-744).

Trace: UC-PLT-744 / PLT-FS-744 / PLT-F-744.
Zero new runtime dependencies, zero Redis, redacted diagnostics.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import os
import pathlib
import re
import subprocess
import threading
import time
from typing import Any, Callable, Iterator, Mapping

from temporalio.exceptions import ApplicationError

from . import debt_escalation as _debt
from .mask import mask as _mask

_PATH_REDACT_RE = re.compile(r"(?:/[A-Za-z0-9._-]+){2,}")
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


class TrivyNonRetryableError(ApplicationError, RuntimeError):
    """Non-retryable Trivy scanner/DB failure: fails fast in Temporal (attempt 1) and preserves RuntimeError."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "trivy_non_retryable",
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        safe_msg = _redact(message)
        self.code = str(code)
        self.detail = dict(detail or {})
        super().__init__(safe_msg, self.detail, type=self.code, non_retryable=True)


@dataclass(frozen=True)
class TrivyDbInspection:
    """Result of inspecting the local Trivy DB cache."""

    status: str  # fresh | stale | missing | empty | corrupt | unreadable
    db_path: str
    age_s: float | None
    size_bytes: int
    reason: str


@dataclass(frozen=True)
class TrivyErrorClassification:
    """Classified Trivy preflight or scan failure."""

    category: str
    retryable: bool
    code: str
    diagnostic: str
    action: str


@dataclass(frozen=True)
class TrivyPreflightResult:
    """Structured preflight status exported into security_scan telemetry."""

    status: str  # cached_fresh | bootstrapped | waited_peer_bootstrap | stubbed_runner
    cache_hit: bool
    downloaded: bool
    waited_for_lock: bool
    db_age_s: float | None
    policy: str
    debt_id: str = ""

    def to_telemetry(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status,
            "cache_hit": self.cache_hit,
            "downloaded": self.downloaded,
            "waited_for_lock": self.waited_for_lock,
            "db_age_s": round(self.db_age_s, 1) if self.db_age_s is not None else None,
            "policy": self.policy,
        }
        if self.debt_id:
            payload["debt_id"] = self.debt_id
        return payload


def _redact(text: str) -> str:
    cleaned = _mask(str(text or ""))
    cleaned = _PATH_REDACT_RE.sub("<path>", cleaned)
    return " ".join(cleaned.split())[:240]


def _parse_iso_ts(raw: str) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def inspect_trivy_db(
    cache_dir: str | pathlib.Path,
    *,
    max_age_s: int = 21600,
    now_ts: float | None = None,
) -> TrivyDbInspection:
    """Verify Trivy vulnerability DB existence, readability, integrity, and freshness."""
    root = pathlib.Path(cache_dir)
    db_file = root / "db" / "trivy.db"
    meta_file = root / "db" / "metadata.json"
    now = time.time() if now_ts is None else float(now_ts)

    if not db_file.exists():
        return TrivyDbInspection("missing", str(db_file), None, 0, "trivy.db absent")

    try:
        st = db_file.stat()
    except PermissionError:
        return TrivyDbInspection("unreadable", str(db_file), None, 0, "trivy.db stat permission denied")
    except OSError as exc:
        return TrivyDbInspection("unreadable", str(db_file), None, 0, _redact(str(exc)))

    if st.st_size <= 0:
        return TrivyDbInspection("empty", str(db_file), None, 0, "trivy.db is empty (0 bytes)")

    try:
        with db_file.open("rb") as fh:
            header = fh.read(64)
    except PermissionError:
        return TrivyDbInspection("unreadable", str(db_file), None, int(st.st_size), "trivy.db read permission denied")
    except OSError as exc:
        return TrivyDbInspection("corrupt", str(db_file), None, int(st.st_size), _redact(str(exc)))

    if not header:
        return TrivyDbInspection("empty", str(db_file), None, int(st.st_size), "trivy.db read returned empty")

    updated_ts: float | None = None
    if meta_file.exists():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except PermissionError:
            return TrivyDbInspection("unreadable", str(db_file), None, int(st.st_size), "metadata.json unreadable")
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return TrivyDbInspection("corrupt", str(db_file), None, int(st.st_size), "metadata.json corrupt")
        if not isinstance(meta, dict):
            return TrivyDbInspection("corrupt", str(db_file), None, int(st.st_size), "metadata.json not an object")
        updated_ts = _parse_iso_ts(str(meta.get("UpdatedAt") or meta.get("DownloadedAt") or ""))

    ref_ts = updated_ts if updated_ts is not None else float(st.st_mtime)
    age_s = max(0.0, now - ref_ts)
    if age_s > float(max_age_s):
        return TrivyDbInspection(
            "stale",
            str(db_file),
            age_s,
            int(st.st_size),
            f"trivy.db age {int(age_s)}s exceeds max {max_age_s}s",
        )
    return TrivyDbInspection("fresh", str(db_file), age_s, int(st.st_size), "fresh")


def classify_trivy_error(
    returncode: int,
    stderr: str,
    *,
    exc: BaseException | None = None,
) -> TrivyErrorClassification:
    """Deterministically classify Trivy errors into non-retryable vs retryable with actionable guidance."""
    low = f"{stderr or ''} {exc or ''}".lower()
    diag = _redact(stderr or str(exc or f"exit {returncode}"))

    if isinstance(exc, FileNotFoundError) or returncode == 127 or (
        "trivy" in low and ("not found" in low or "no such file" in low)
    ):
        return TrivyErrorClassification(
            category="environment",
            retryable=False,
            code="missing_binary",
            diagnostic=diag,
            action="Install checksum-verified trivy binary on worker PATH or configure TRIVY_BIN.",
        )

    if isinstance(exc, PermissionError) or "permission denied" in low or "read-only file system" in low:
        return TrivyErrorClassification(
            category="cache_permissions",
            retryable=False,
            code="unreadable_db",
            diagnostic=diag,
            action="Fix read/write permissions on configured TRIVY_CACHE_DIR for the worker service user.",
        )

    if any(
        tok in low
        for tok in (
            "corrupt",
            "unable to open a db",
            "bolt",
            "unexpected eof",
            "malformed",
            "schema version",
            "invalid db",
            "metadata.json",
        )
    ):
        return TrivyErrorClassification(
            category="cache_corruption",
            retryable=False,
            code="corrupt_db",
            diagnostic=diag,
            action="Purge corrupted Trivy cache directory and re-run single-flight DB bootstrap.",
        )

    if any(
        tok in low
        for tok in (
            "--skip-db-update",
            "cannot be specified on the first run",
            "db missing",
            "database not found",
            "trivy.db absent",
            "trivy.db is empty",
        )
    ):
        return TrivyErrorClassification(
            category="cache_missing",
            retryable=False,
            code="missing_db",
            diagnostic=diag,
            action="Run Trivy DB preflight bootstrap or populate TRIVY_CACHE_DIR before scanning.",
        )

    if any(tok in low for tok in ("unknown flag", "flag provided but not defined", "invalid severity")):
        return TrivyErrorClassification(
            category="configuration",
            retryable=False,
            code="invalid_config",
            diagnostic=diag,
            action="Fix invalid Trivy CLI flag or severity policy configuration.",
        )

    if any(
        tok in low
        for tok in (
            "timeout",
            "i/o timeout",
            "connection reset",
            "temporary failure",
            "503",
            "502",
            "429",
            "tls handshake",
        )
    ):
        return TrivyErrorClassification(
            category="network",
            retryable=True,
            code="transient_network",
            diagnostic=diag,
            action="Retry Trivy DB download after transient registry/network failure.",
        )

    return TrivyErrorClassification(
        category="scanner",
        retryable=True,
        code="scanner_error",
        diagnostic=diag,
        action="Inspect redacted Trivy stderr and re-run security scan.",
    )


def record_trivy_preflight_debt(
    debt_ledger_path: str | pathlib.Path,
    *,
    chief: str,
    repo: str,
    head_sha: str,
    classification: TrivyErrorClassification,
    card_key: str = "",
) -> dict[str, Any]:
    """Record a structured non-blocking debt item for non-retryable Trivy failures."""
    store = _debt.DebtLedgerStore(debt_ledger_path)
    family = str(chief or "PLT").strip().upper()
    resolved_card = str(card_key or f"{family}-TRIVY").strip().upper()
    finding = f"trivy_preflight:{classification.code}:{classification.diagnostic[:120]} | action={classification.action}"
    return store.record_debt(
        family=family,
        repo=str(repo or "").strip(),
        card_key=resolved_card,
        gate="security_scan",
        finding=finding[:240],
        severity="major",
        src_ref=f"{repo}@{str(head_sha or '')[:12]}",
    )


def _get_thread_lock(lock_key: str) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        lk = _THREAD_LOCKS.get(lock_key)
        if lk is None:
            lk = threading.Lock()
            _THREAD_LOCKS[lock_key] = lk
        return lk


@contextmanager
def _single_flight_lock(lock_path: pathlib.Path, *, timeout_s: float) -> Iterator[bool]:
    """Cross-thread and cross-process exclusive file lock for single-flight Trivy DB bootstrap."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    key = str(lock_path.resolve())
    tlock = _get_thread_lock(key)
    deadline = time.monotonic() + float(timeout_s)
    waited = False

    if not tlock.acquire(blocking=False):
        waited = True
        remaining = max(0.01, deadline - time.monotonic())
        if not tlock.acquire(timeout=remaining):
            raise TimeoutError(f"Trivy DB bootstrap lock timed out after {timeout_s}s")

    fd = -1
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                waited = True
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Trivy DB bootstrap file lock timed out after {timeout_s}s")
                time.sleep(0.05)
        try:
            yield waited
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        tlock.release()


def _default_bootstrap_runner(cmd: list[str], timeout: int = 300) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)
    return proc.returncode, proc.stdout, _redact(proc.stderr)


def ensure_trivy_db_ready(
    cfg: Mapping[str, Any],
    *,
    chief: str,
    repo: str,
    head_sha: str,
    card_key: str = "",
    runner: Callable[..., tuple[int, str, str]] | None = None,
    heartbeat: Callable[[str], Any] | None = None,
) -> TrivyPreflightResult:
    """Verify Trivy DB freshness or run single-flight file-locked bootstrap; classify non-retryable failures as debt."""
    cache_dir = pathlib.Path(str(cfg["cache_dir"]))
    max_age_s = int(cfg["db_max_age_s"])
    lock_timeout_s = float(cfg["lock_timeout_s"])
    bootstrap_timeout_s = int(cfg["bootstrap_timeout_s"])
    policy = str(cfg["policy"]).lower()
    trivy_bin = str(cfg["trivy_bin"])
    debt_path = str(cfg["debt_ledger_path"])
    exec_runner = runner or _default_bootstrap_runner

    def _fail_non_retryable(cls: TrivyErrorClassification) -> None:
        debt = record_trivy_preflight_debt(
            debt_path,
            chief=chief,
            repo=repo,
            head_sha=head_sha,
            classification=cls,
            card_key=card_key,
        )
        raise TrivyNonRetryableError(
            f"trivy preflight non-retryable ({cls.code}): {cls.diagnostic}",
            code=f"trivy_{cls.code}",
            detail={
                "code": cls.code,
                "category": cls.category,
                "action": cls.action,
                "debt_id": debt["debt_id"],
            },
        )

    initial = inspect_trivy_db(cache_dir, max_age_s=max_age_s)
    if initial.status == "fresh":
        return TrivyPreflightResult(
            status="cached_fresh",
            cache_hit=True,
            downloaded=False,
            waited_for_lock=False,
            db_age_s=initial.age_s,
            policy=policy,
        )

    if initial.status == "unreadable":
        _fail_non_retryable(classify_trivy_error(1, initial.reason, exc=PermissionError(initial.reason)))

    if policy == "fail_fast":
        _fail_non_retryable(classify_trivy_error(1, f"{initial.status}: {initial.reason}"))

    lock_file = cache_dir / ".trivy-db.lock"
    with _single_flight_lock(lock_file, timeout_s=lock_timeout_s) as waited:
        recheck = inspect_trivy_db(cache_dir, max_age_s=max_age_s)
        if recheck.status == "fresh":
            return TrivyPreflightResult(
                status="waited_peer_bootstrap",
                cache_hit=True,
                downloaded=False,
                waited_for_lock=True,
                db_age_s=recheck.age_s,
                policy=policy,
            )

        if heartbeat is not None:
            try:
                heartbeat("trivy-db-bootstrap")
            except RuntimeError:
                pass

        cmd = [trivy_bin, "image", "--download-db-only", "--cache-dir", str(cache_dir)]
        try:
            rc, _out, err = exec_runner(cmd, timeout=bootstrap_timeout_s)
        except (FileNotFoundError, PermissionError) as exc:
            _fail_non_retryable(classify_trivy_error(127 if isinstance(exc, FileNotFoundError) else 1, str(exc), exc=exc))
        except Exception as exc:
            cls = classify_trivy_error(1, str(exc), exc=exc)
            if not cls.retryable:
                _fail_non_retryable(cls)
            raise RuntimeError(f"trivy bootstrap transient error ({cls.code}): {cls.diagnostic}") from exc

        if rc != 0:
            cls = classify_trivy_error(rc, err)
            if not cls.retryable:
                _fail_non_retryable(cls)
            raise RuntimeError(f"trivy bootstrap failed ({cls.code}): {cls.diagnostic}")

        post = inspect_trivy_db(cache_dir, max_age_s=max_age_s)
        if post.status != "fresh":
            _fail_non_retryable(classify_trivy_error(1, f"post-bootstrap db {post.status}: {post.reason}"))

        return TrivyPreflightResult(
            status="bootstrapped",
            cache_hit=False,
            downloaded=True,
            waited_for_lock=waited,
            db_age_s=post.age_s,
            policy=policy,
        )


def handle_trivy_scan_error(
    returncode: int,
    stderr: str,
    *,
    cfg: Mapping[str, Any],
    chief: str,
    repo: str,
    head_sha: str,
    card_key: str = "",
    exc: BaseException | None = None,
) -> None:
    """Classify a Trivy scan error; record structured debt and raise non-retryable on permanent faults."""
    cls = classify_trivy_error(returncode, stderr, exc=exc)
    if not cls.retryable:
        debt = record_trivy_preflight_debt(
            cfg["debt_ledger_path"],
            chief=chief,
            repo=repo,
            head_sha=head_sha,
            classification=cls,
            card_key=card_key,
        )
        raise TrivyNonRetryableError(
            f"trivy failed ({cls.code}): {cls.diagnostic}",
            code=f"trivy_{cls.code}",
            detail={
                "code": cls.code,
                "category": cls.category,
                "action": cls.action,
                "debt_id": debt["debt_id"],
            },
        )
    raise RuntimeError(f"trivy failed: {cls.diagnostic}")
