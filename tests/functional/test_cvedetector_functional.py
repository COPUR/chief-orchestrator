"""Functional: real HTTP round trips against a local server that serves cvedetector's documented /api/v1 shapes."""
import http.server, json, pathlib, sys, threading, urllib.parse
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import cvedetector as cd

STABLE = {"total": 1, "items": [{"id": "CVE-1", "product": "redis", "severity": "high", "kev": False, "images": 1}]}
CANARY = {"total": 3, "items": [
    {"id": "CVE-1", "product": "redis", "severity": "high", "kev": False, "images": 1},
    {"id": "CVE-9", "product": "nginx", "severity": "critical", "kev": True, "images": 1},
    {"id": "CVE-8", "product": "nginx", "severity": "high", "kev": False, "images": 1}]}
SEEN = []


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urllib.parse.urlparse(self.path); q = urllib.parse.parse_qs(u.query)
        SEEN.append((self.command, u.path, q))
        if u.path == "/readyz":
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if u.path == "/api/v1/cves":
            body = STABLE if q.get("namespace") == ["stable"] else CANARY if q.get("namespace") == ["canary"] else {"nope": 1}
            data = json.dumps(body).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(data); return
        self.send_response(404); self.end_headers()


@pytest.fixture()
def server():
    SEEN.clear()
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=s.serve_forever, daemon=True); t.start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown(); s.server_close()


def cfg(url):
    return {"enabled": True, "base_url": url, "block_kev": True, "block_severities": ["critical"], "review_severities": ["high"]}


def test_fetch_is_get_only_with_min_severity_and_namespace(server):
    r = cd.fetch_cves(server, namespace="canary")
    assert r["status"] == "ok" and len(r["items"]) == 3
    assert all(m == "GET" for m, _, _ in SEEN)
    q = next(q for _, p, q in SEEN if p == "/api/v1/cves")
    assert q["namespace"] == ["canary"] and q["minSeverity"] == ["high"] and q["limit"] == ["500"]


def test_canary_gate_blocks_on_new_kev_and_critical_vs_stable(server):
    r = cd.canary_gate(cfg(server), "stable", "canary")
    assert not r["ok"] and {v["code"] for v in r["violations"]} == {"new_kev", "new_critical"}
    assert r["metrics"] == {"stable_total": 1, "canary_total": 3, "new_total": 2, "new_kev": 1, "new_critical": 1, "review": ["CVE-8"]}


def test_canary_gate_passes_when_canary_equals_stable(server):
    r = cd.canary_gate(cfg(server), "stable", "stable")
    assert r["ok"] and r["metrics"]["new_total"] == 0


def test_server_error_status_is_unreachable_not_pass(server):
    r = cd.fetch_cves(server + "/missing-prefix")
    assert r["status"] == "unreachable"


def test_malformed_payload_is_error(server):
    r = cd.fetch_cves(server, namespace="other")
    assert r["status"] == "error" and r["items"] == []
