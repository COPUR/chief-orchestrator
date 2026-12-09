"""Unit: Docker Engine API client over the unix socket (no CLI scraping), tested against a real local unix-socket HTTP server."""
import json, pathlib, socketserver, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator.steward import docker_api as D

SEEN = []


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, obj=None, raw=None):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        SEEN.append(("GET", self.path))
        if self.path == "/_ping":
            return self._send(200, raw=b"OK")
        if self.path.startswith("/images/json"):
            return self._send(200, [{"Id": "sha256:a", "Size": 5}])
        if self.path.startswith("/containers/json"):
            return self._send(200, [{"Id": "c1"}])
        if self.path == "/exec/e1/json":
            return self._send(200, {"ExitCode": 0})
        if self.path == "/containers/c1/json":
            return self._send(200, {"Id": "c1", "State": {"FinishedAt": "2026-12-01T00:00:00.5Z"}})
        if self.path == "/system/df":
            return self._send(200, {"BuildCache": []})
        return self._send(404, {"message": "no such thing"})

    def do_DELETE(self):
        SEEN.append(("DELETE", self.path))
        return self._send(409 if "busy" in self.path else 200, {"message": "conflict"} if "busy" in self.path else [])

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); body = self.rfile.read(n) if n else b""
        SEEN.append(("POST", self.path, body))
        if self.path.startswith("/build/prune"):
            return self._send(200, {"SpaceReclaimed": 123})
        if self.path.endswith("/exec"):
            return self._send(201, {"Id": "e1"})
        if self.path == "/exec/e1/start":
            frame = b"\x01\x00\x00\x00\x00\x00\x00\x05hello"
            return self._send(200, raw=frame)
        return self._send(404, {"message": "nope"})

    def do_HEAD(self): self._send(200, {})


class S(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


@pytest.fixture(scope="module")
def sock():
    d = tempfile.mkdtemp(prefix="dk", dir="/tmp"); p = f"{d}/d.sock"
    class Req(H):
        def address_string(self): return "local"
    srv = S(p, Req); t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    yield p
    srv.shutdown()


def test_reads(sock):
    api = D.DockerAPI(sock)
    assert api.ping() is True and api.images()[0]["Id"] == "sha256:a" and api.containers()[0]["Id"] == "c1"
    assert api.system_df() == {"BuildCache": []}
    assert ("GET", "/containers/json?all=1") in SEEN


def test_writes_use_api_verbs(sock):
    api = D.DockerAPI(sock)
    api.remove_image("sha256:a"); api.remove_container("c1")
    assert ("DELETE", "/images/sha256:a?noprune=0") in SEEN and ("DELETE", "/containers/c1?force=0&v=0") in SEEN
    assert api.prune_build_cache(2048)["SpaceReclaimed"] == 123
    assert any(s[0] == "POST" and s[1] == "/build/prune?keep-storage=2048" for s in SEEN)


def test_exec_run_collects_multiplexed_output(sock):
    r = D.DockerAPI(sock).exec_run("copur-runner-den", ["echo", "hello"])
    assert r["output"] == "hello" and r["exit"] == 0


def test_errors_raise_with_message(sock):
    with pytest.raises(D.DockerError, match="conflict"):
        D.DockerAPI(sock).remove_image("busy")


def test_volume_removal_does_not_exist_in_the_client():
    assert not hasattr(D.DockerAPI, "remove_volume")


def test_unreachable_socket():
    assert D.DockerAPI("/tmp/definitely-missing.sock").ping() is False


def test_ids_are_quoted():
    assert D._q("a/b c") == "a%2Fb%20c"


def test_inspect_container(sock):
    assert D.DockerAPI(sock).inspect_container("c1")["State"]["FinishedAt"].startswith("2026-12-01")
    assert ("GET", "/containers/c1/json") in SEEN
