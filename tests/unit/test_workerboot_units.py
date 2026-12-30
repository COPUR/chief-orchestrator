"""Unit: worker boot (launchd readiness): Temporal connect with capped backoff and no crash loop, masked logging, and size-capped
log rotation. Written BEFORE the code (red first)."""
import asyncio, logging, pathlib, sys, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import config as C, workerboot as WB

CONN = {"initial_s": 2, "factor": 2.0, "max_s": 60, "max_wait_s": 0}


def test_backoff_delays_double_then_cap():
    it = WB.backoff_delays(2, 2.0, 60)
    assert [next(it) for _ in range(8)] == [2, 4, 8, 16, 32, 60, 60, 60]


def test_connect_waits_with_backoff_until_temporal_is_up(caplog):
    calls, slept = [], []

    async def fake_connect():
        calls.append(1)
        if len(calls) < 4:
            raise RuntimeError("Failed client connect: connection refused")
        return "client"

    async def fake_sleep(s):
        slept.append(s)
    with caplog.at_level(logging.INFO):
        got = asyncio.run(WB.connect_with_retry(fake_connect, fake_sleep, CONN))
    assert got == "client" and len(calls) == 4 and slept == [2, 4, 8]
    assert "temporal not reachable" in caplog.text.lower() and "attempt 3" in caplog.text


def test_connect_gives_up_only_when_a_max_wait_is_configured():
    slept = []

    async def never():
        raise OSError("down")

    async def fake_sleep(s):
        slept.append(s)
    with pytest.raises(OSError):
        asyncio.run(WB.connect_with_retry(never, fake_sleep, dict(CONN, max_wait_s=10)))
    assert sum(slept) <= 10 and slept == [2, 4]  # 2+4 = 6 ok, the next 8 would pass the 10 s budget


def test_connect_never_swallows_cancellation():
    async def boom():
        raise asyncio.CancelledError()

    async def fake_sleep(s):
        pass
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(WB.connect_with_retry(boom, fake_sleep, CONN))


def test_connect_default_uses_the_real_connect_and_config(monkeypatch):
    seen = {}

    async def fake_connect():
        seen["ok"] = True
        return "c"
    monkeypatch.setattr(WB, "_connect", fake_connect)
    assert asyncio.run(WB.connect_with_retry()) == "c" and seen["ok"]


def test_masking_formatter_masks_message_and_traceback():
    f = WB.MaskingFormatter("%(levelname)s %(message)s")
    tok = "github_pat_" + "A1b2C3d4E5" * 3
    try:
        raise RuntimeError(f"auth failed password={tok}")
    except RuntimeError:
        import sys as _s
        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "token=%s", (tok,), _s.exc_info())
    out = f.format(rec)
    assert tok not in out and "***MASKED***" in out and out.startswith("ERROR")


def test_setup_logging_is_idempotent_and_masks(capsys):
    WB.setup_logging(); WB.setup_logging()
    mine = [h for h in logging.getLogger().handlers if isinstance(h, WB.MaskedStreamHandler)]
    assert len(mine) == 1
    logging.getLogger("wb-test").info("hello password=hunter2hunter2")
    err = capsys.readouterr().err
    assert "hunter2hunter2" not in err and "hello" in err


def write(p, n):
    p.write_bytes(b"x" * n)


def test_rotate_noop_below_cap_or_missing(tmp_path):
    p = tmp_path / "w.log"
    assert WB.rotate_log(p, 100, 3) is False          # missing
    write(p, 99)
    assert WB.rotate_log(p, 100, 3) is False and p.stat().st_size == 99


def test_rotate_copy_truncate_keeps_n_generations(tmp_path):
    p = tmp_path / "w.log"
    for gen in range(1, 6):
        p.write_bytes(f"gen{gen}".encode() * 40)
        assert WB.rotate_log(p, 100, 3) is True
        assert p.stat().st_size == 0                  # truncated in place: launchd keeps its open fd
    assert (tmp_path / "w.log.1").read_text().startswith("gen5")
    assert (tmp_path / "w.log.2").read_text().startswith("gen4")
    assert (tmp_path / "w.log.3").read_text().startswith("gen3")
    assert not (tmp_path / "w.log.4").exists()


def test_rotate_keep_zero_just_truncates(tmp_path):
    p = tmp_path / "w.log"; write(p, 500)
    assert WB.rotate_log(p, 100, 0) is True and p.stat().st_size == 0 and not (tmp_path / "w.log.1").exists()


def test_log_rotator_thread_rotates_and_stops(tmp_path):
    p = tmp_path / "w.log"; write(p, 500)
    r = WB.start_log_rotation({"file": str(p), "max_bytes": 100, "keep": 2, "check_s": 0.05})
    try:
        deadline = time.time() + 5
        while time.time() < deadline and p.stat().st_size:
            time.sleep(0.05)
        assert p.stat().st_size == 0 and (tmp_path / "w.log.1").exists()
    finally:
        r.stop()
    assert not r.is_alive()


def test_start_log_rotation_without_file_does_nothing():
    assert WB.start_log_rotation({"file": None, "max_bytes": 1, "keep": 1, "check_s": 1}) is None


def test_config_exposes_connect_and_log_settings_with_env_override(tmp_path):
    c = C.load(env={"CHIEF_LOG_FILE": str(tmp_path / "x.log")})
    assert c["worker"]["connect"] == CONN and c["worker"]["log"]["file"] == str(tmp_path / "x.log")
    assert c["worker"]["log"]["max_bytes"] >= 1_000_000 and c["worker"]["log"]["keep"] >= 1
    assert C.load(env={})["worker"]["log"]["file"] is None


@pytest.mark.parametrize("path,val", [(("worker", "connect", "initial_s"), 0), (("worker", "connect", "factor"), 0.5),
                                      (("worker", "connect", "max_s"), 1), (("worker", "log", "max_bytes"), 10),
                                      (("worker", "log", "keep"), -1)])
def test_config_rejects_unsafe_boot_settings(tmp_path, path, val):
    import yaml
    doc = {"worker": {"connect": {}, "log": {}}}
    doc["worker"][path[1]][path[2]] = val
    p = tmp_path / "o.yaml"; p.write_text(yaml.safe_dump(doc))
    with pytest.raises(C.ConfigError):
        C.load(path=p, env={})


def test_rotator_survives_an_os_error_and_logs_it(tmp_path, caplog):
    d = tmp_path / "isadir"; d.mkdir()          # stat() works, reading it as a file raises IsADirectoryError
    with caplog.at_level(logging.WARNING):
        r = WB.start_log_rotation({"file": str(d), "max_bytes": 1, "keep": 1, "check_s": 0.05})
        deadline = time.time() + 5
        while time.time() < deadline and "log rotation failed" not in caplog.text:
            time.sleep(0.05)
        alive = r.is_alive(); r.stop()
    assert alive and "log rotation failed" in caplog.text


def test_worker_main_stops_its_rotator_and_masks_when_temporal_never_answers(tmp_path, monkeypatch):
    from orchestrator import worker
    monkeypatch.setenv("CHIEF_LOG_FILE", str(tmp_path / "w.log")); monkeypatch.setenv("CHIEF_QUEUE", "it-never")
    stopped = []
    real = WB.start_log_rotation

    def spy(cfg=None):
        r = real(cfg); orig = r.stop
        r.stop = lambda: (stopped.append(1), orig())
        return r
    monkeypatch.setattr(WB, "start_log_rotation", spy)

    async def never(*a, **k):
        raise asyncio.CancelledError()
    monkeypatch.setattr(WB, "connect_with_retry", never)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.main())
    assert stopped == [1]


def test_reopen_std_makes_a_non_append_launchd_fd_append_so_truncation_never_leaves_a_hole(tmp_path):
    import os
    p = tmp_path / "w.log"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT)              # a writer WITHOUT O_APPEND (worst case for copy-truncate)
    os.write(fd, b"a" * 200)
    assert WB.rotate_log(p, 100, 1) is True and p.stat().st_size == 0
    assert WB.reopen_std(p, fds=[fd]) == [fd]               # same inode -> re-pointed at an O_APPEND descriptor
    os.write(fd, b"after")
    os.close(fd)
    assert p.read_bytes() == b"after"                       # no sparse NUL hole from the old offset


def test_reopen_std_leaves_unrelated_descriptors_alone(tmp_path):
    import os
    p = tmp_path / "w.log"; p.write_bytes(b"x")
    other = os.open(tmp_path / "other.log", os.O_WRONLY | os.O_CREAT)
    try:
        assert WB.reopen_std(p, fds=[other]) == []
        assert WB.reopen_std(tmp_path / "missing.log", fds=[other]) == []
        assert WB.reopen_std(p, fds=[987654]) == []         # not an open descriptor
    finally:
        os.close(other)


def test_rotator_reopens_std_after_each_rotation(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(WB, "reopen_std", lambda path, fds=(1, 2): seen.append(str(path)) or [])
    p = tmp_path / "w.log"; write(p, 500)
    r = WB.start_log_rotation({"file": str(p), "max_bytes": 100, "keep": 1, "check_s": 0.05})
    deadline = time.time() + 5
    while time.time() < deadline and len(seen) < 2:     # once at start, once after the rotation
        time.sleep(0.05)
    r.stop()
    assert seen and set(seen) == {str(p)} and len(seen) >= 2
