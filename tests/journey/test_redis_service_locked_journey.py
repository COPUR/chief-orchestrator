"""Locked journey: VM Redis service. EL-authored; never edit, skip, xfail or weaken.

Public interface:
  deploy/redis/compose.redis.yml   image pinned exactly as IMAGE below (tag@sha256)
  deploy/redis/setup-redis.sh      idempotent; env REDIS_PROJECT (compose project AND container name),
                                   REDIS_PORT, REDIS_SECRET_DIR; writes <dir>/redis-password (mode 0600 or 0640,
                                   password only, never printed); returns 0 only once the container is healthy;
                                   must work without sudo when the dir is writable
  orchestrator.redis_health.check(url=str, password_file=str, timeout_s=float) -> {"ok": bool, "reason": str}
  docs/dependencies/redis.md       release-notes record for the image and the redis client
"""
import json, os, pathlib, socket, subprocess, sys, textwrap, threading, time, uuid

import pytest

ROOT = next(p for p in pathlib.Path(__file__).resolve().parents if (p / "src" / "orchestrator").is_dir())
SRC = str(ROOT / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
IMAGE = "redis:8.12.2-alpine@sha256:7c001f908c1ff6b7cb87fabf75dce17abea4de0f4a4a1e26d94a43a7c2a4ddb2"


def _docker(*args, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=300)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _resp(port, *commands):
    """Send inline Redis commands over a raw socket and return the raw reply text."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall("".join(c + "\r\n" for c in commands).encode())
        time.sleep(0.3)
        return s.recv(65536).decode(errors="replace")


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    script = ROOT / "deploy" / "redis" / "setup-redis.sh"
    assert script.is_file(), "deploy/redis/setup-redis.sh is missing"
    name, port = "t-redis-svc-" + uuid.uuid4().hex[:8], _free_port()
    secrets = tmp_path_factory.mktemp("secrets")
    env = dict(os.environ, REDIS_PROJECT=name, REDIS_PORT=str(port), REDIS_SECRET_DIR=str(secrets))

    def run():
        return subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=600)

    try:
        first = run()
        assert first.returncode == 0, first.stderr[-1500:]
        yield {"name": name, "port": port, "pw": secrets / "redis-password", "run": run, "first": first}
    finally:
        _docker("rm", "-f", name, check=False)
        for vol in _docker("volume", "ls", "-q", "--filter", "label=com.docker.compose.project=" + name,
                           check=False).stdout.split():
            _docker("volume", "rm", "-f", vol, check=False)


def _wait_healthy(name):
    for _ in range(120):
        state = _docker("inspect", "-f", "{{.State.Health.Status}}", name, check=False).stdout.strip()
        if state == "healthy":
            return
        time.sleep(0.5)
    pytest.fail("container never became healthy")


def test_setup_brings_up_healthy_pinned_container(service):
    _wait_healthy(service["name"])
    assert _docker("inspect", "-f", "{{.Config.Image}}", service["name"]).stdout.strip() == IMAGE
    assert IMAGE in (ROOT / "deploy" / "redis" / "compose.redis.yml").read_text()


def test_port_is_published_on_loopback_only(service):
    ports = json.loads(_docker("inspect", "-f", "{{json .HostConfig.PortBindings}}", service["name"]).stdout)
    bound = [(b["HostIp"], b["HostPort"]) for v in ports.values() for b in v]
    assert bound == [("127.0.0.1", str(service["port"]))]


def test_auth_is_required_and_secret_is_protected(service):
    assert "NOAUTH" in _resp(service["port"], "PING")
    password = service["pw"].read_text().strip()
    assert len(password) >= 24
    assert "+PONG" in _resp(service["port"], "AUTH " + password, "PING")
    assert service["pw"].stat().st_mode & 0o007 == 0
    assert password not in service["first"].stdout + service["first"].stderr
    assert password not in _docker("inspect", "-f", "{{json .Config.Cmd}}", service["name"]).stdout


def test_data_survives_a_restart(service):
    auth = "AUTH " + service["pw"].read_text().strip()
    assert "+OK" in _resp(service["port"], auth, "SET journey:persist kept")
    time.sleep(1.5)
    _docker("restart", service["name"])
    _wait_healthy(service["name"])
    assert "kept" in _resp(service["port"], auth, "GET journey:persist")


def test_rerun_is_idempotent(service):
    password = service["pw"].read_text()
    container = _docker("inspect", "-f", "{{.Id}}", service["name"]).stdout
    again = service["run"]()
    assert again.returncode == 0, again.stderr[-1500:]
    assert service["pw"].read_text() == password
    assert _docker("inspect", "-f", "{{.Id}}", service["name"]).stdout == container


def test_health_check_reports_up_then_down_without_leaking(service):
    from orchestrator.redis_health import check

    url = f"redis://127.0.0.1:{service['port']}/0"
    assert check(url=url, password_file=str(service["pw"]), timeout_s=3.0)["ok"] is True
    password = service["pw"].read_text().strip()
    _docker("stop", service["name"])
    try:
        started = time.monotonic()
        down = check(url=url, password_file=str(service["pw"]), timeout_s=1.0)
        assert down["ok"] is False and down["reason"]
        assert password not in down["reason"]
        assert time.monotonic() - started < 10
    finally:
        _docker("start", service["name"])
        _wait_healthy(service["name"])


def test_release_notes_record_matches_the_pins():
    pins = [l.strip() for l in (ROOT / "requirements.txt").read_text().splitlines() if l.startswith("redis==")]
    assert len(pins) == 1, "requirements.txt must pin redis== exactly once"
    record = (ROOT / "docs" / "dependencies" / "redis.md").read_text().lower()
    for needle in (IMAGE.split("@")[1], pins[0].split("==")[1], "breaking", "deprecat", "new feature", "adopt", "licen"):
        assert needle.lower() in record
