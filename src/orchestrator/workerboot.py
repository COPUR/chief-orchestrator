"""Worker boot for unattended (launchd) running: wait for Temporal with capped exponential backoff instead of crashing
(after a Mac restart Docker and Temporal come up later than the LaunchAgent), mask anything token-shaped in the logs, and keep
the launchd log file under a size cap. All numbers come from the one config loader (worker.connect / worker.log)."""
from __future__ import annotations
import asyncio, itertools, logging, os, pathlib, sys, threading
from . import config
from .client import connect as _connect
from .mask import mask

log = logging.getLogger("orchestrator.boot")


def backoff_delays(initial: float, factor: float, cap: float):
    d = float(initial)
    while True:
        v = min(d, cap)
        yield int(v) if v == int(v) else v
        d *= factor


async def connect_with_retry(connect=None, sleep=asyncio.sleep, conn: dict | None = None):
    """Connect to Temporal, waiting (never crash-looping) until it is reachable. CancelledError and KeyboardInterrupt propagate.
    With worker.connect.max_wait_s > 0 the last error is raised once the next wait would exceed that budget."""
    conn = conn or config.load()["worker"]["connect"]
    connect = connect or _connect
    waited, delays = 0.0, backoff_delays(conn["initial_s"], conn["factor"], conn["max_s"])
    for attempt in itertools.count(1):
        try:
            return await connect()
        except Exception as e:   # noqa: BLE001 - any connect failure means "not up yet"
            delay = next(delays)
            if conn["max_wait_s"] and waited + delay > conn["max_wait_s"]:
                raise
            log.warning("Temporal not reachable (attempt %d, retry in %ss): %s", attempt, delay, mask(str(e))[:300])
            await sleep(delay)
            waited += delay


class MaskingFormatter(logging.Formatter):
    def format(self, record):
        return mask(super().format(record))


class MaskedStreamHandler(logging.StreamHandler):
    """Writes to the CURRENT sys.stderr (launchd's log file), masked; resolved per emit so captured streams never go stale."""
    def __init__(self):
        super().__init__()

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, _):
        pass


def setup_logging(level=logging.INFO):
    root = logging.getLogger()
    if not any(isinstance(h, MaskedStreamHandler) for h in root.handlers):
        h = MaskedStreamHandler()
        h.setFormatter(MaskingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        root.addHandler(h)
    root.setLevel(level)


def rotate_log(path, max_bytes: int, keep: int) -> bool:
    """Copy-truncate rotation: launchd keeps its file descriptor, so the file is emptied in place. True if rotated."""
    p = pathlib.Path(path)
    try:
        if p.stat().st_size < max_bytes:
            return False
    except FileNotFoundError:
        return False
    if keep > 0:
        for i in range(keep - 1, 0, -1):
            src = p.with_name(f"{p.name}.{i}")
            if src.exists():
                src.replace(p.with_name(f"{p.name}.{i + 1}"))
        data = p.read_bytes()
        p.with_name(f"{p.name}.1").write_bytes(data)
    with open(p, "r+b") as f:
        f.truncate(0)
    return True


def reopen_std(path, fds=(1, 2)) -> list:
    """launchd opens StandardOutPath/StandardErrorPath itself. If a descriptor really is that file, re-point it at an O_APPEND one
    so copy-truncate can never leave a sparse hole at the old offset. Descriptors of other files are never touched."""
    try:
        ino = os.stat(path)
    except OSError:
        return []
    done = []
    for fd in fds:
        try:
            st = os.fstat(fd)
        except OSError:
            continue
        if (st.st_dev, st.st_ino) != (ino.st_dev, ino.st_ino):
            continue
        new = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        try:
            os.dup2(new, fd)
        finally:
            os.close(new)
        done.append(fd)
    return done


class LogRotator(threading.Thread):
    def __init__(self, cfg: dict):
        super().__init__(name="log-rotator", daemon=True)
        self.cfg, self._stop_evt = cfg, threading.Event()

    def run(self):
        try:
            reopen_std(self.cfg["file"])
        except OSError as e:
            log.warning("log reopen failed: %s", mask(str(e)))
        while True:
            try:
                if rotate_log(self.cfg["file"], self.cfg["max_bytes"], self.cfg["keep"]):
                    reopen_std(self.cfg["file"])
            except OSError as e:   # never take the worker down over a log problem
                log.warning("log rotation failed: %s", mask(str(e)))
            if self._stop_evt.wait(self.cfg["check_s"]):
                return

    def stop(self):
        self._stop_evt.set()
        self.join(5)


def start_log_rotation(cfg: dict | None = None):
    cfg = cfg or config.load()["worker"]["log"]
    if not cfg.get("file"):
        return None
    t = LogRotator(cfg)
    t.start()
    return t


def boot():
    """Logging + rotation for a worker process. Returns the rotator (or None) so tests can stop it."""
    setup_logging()
    return start_log_rotation()
