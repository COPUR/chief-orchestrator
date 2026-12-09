"""Contract for the Docker socket proxy policy (design: docs/docker-socket-proxy.md). Written BEFORE the code, so these FAIL now
(no xfail, no skip). Interface: orchestrator.dockerproxy.policy.decide(role, method, target, headers=None, body_len=0) -> Decision."""
import pathlib, re, sys
ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))
import pytest
import importlib


class _Lazy:      # import at call time, so each test fails on its own (not one collection error) until the module exists
    def __getattr__(self, name):
        return getattr(importlib.import_module("orchestrator.dockerproxy.policy"), name)


P = _Lazy()

ID = "a" * 64
STEWARD_OK = [
    ("GET", "/_ping"), ("GET", "/version"), ("GET", "/images/json?all=0"), ("GET", f"/images/{ID}/json"), ("GET", "/containers/json?all=1"),
    ("GET", f"/containers/{ID}/json"), ("GET", "/system/df"), ("DELETE", f"/images/{ID}?noprune=0"), ("DELETE", f"/images/sha256:{ID}"),
    ("DELETE", f"/containers/{ID}?force=0&v=0"), ("DELETE", f"/containers/{ID}?v=0"), ("POST", "/build/prune?keep-storage=2000000000"),
    ("GET", f"/v1.43/images/json"), ("GET", f"/v1.47/containers/json?all=1"),
]
CVE_OK = [("GET", "/_ping"), ("GET", "/version"), ("GET", "/images/json"), ("GET", f"/images/{ID}/json"), ("GET", f"/images/{ID}/get"),
          ("GET", "/containers/json"), ("GET", "/v1.43/images/json")]
DENIED_FOR_BOTH = [
    ("POST", f"/containers/{ID}/exec"), ("POST", f"/exec/{ID}/start"), ("GET", f"/exec/{ID}/json"), ("POST", "/containers/create"),
    ("POST", f"/containers/{ID}/start"), ("POST", f"/containers/{ID}/stop"), ("POST", f"/containers/{ID}/kill"), ("POST", f"/containers/{ID}/restart"),
    ("POST", f"/containers/{ID}/update"), ("POST", f"/containers/{ID}/rename"), ("POST", f"/containers/{ID}/attach"), ("GET", f"/containers/{ID}/archive?path=/"),
    ("PUT", f"/containers/{ID}/archive?path=/"), ("GET", f"/containers/{ID}/export"), ("GET", f"/containers/{ID}/logs"), ("POST", "/images/create?fromImage=x"),
    ("POST", "/images/load"), ("POST", f"/images/{ID}/push"), ("POST", f"/images/{ID}/tag?repo=x"), ("POST", "/build"), ("POST", "/commit"),
    ("GET", "/volumes"), ("DELETE", "/volumes/pgdata"), ("POST", "/volumes/prune"), ("POST", "/volumes/create"), ("GET", "/networks"), ("POST", "/networks/create"),
    ("POST", "/system/prune"), ("POST", "/containers/prune"), ("POST", "/images/prune"), ("GET", "/events"), ("POST", "/auth"), ("POST", "/session"),
    ("GET", "/swarm"), ("GET", "/secrets"), ("GET", "/configs"), ("GET", "/services"), ("GET", "/nodes"), ("GET", "/plugins"), ("POST", "/grpc"), ("GET", "/info"),
    ("GET", "/"), ("GET", ""), ("GET", "/unknown/endpoint"),
]


@pytest.mark.parametrize("m,t", STEWARD_OK)
def test_steward_allowed(m, t):
    d = P.decide("steward", m, t); assert d.allow, d.reason


@pytest.mark.parametrize("m,t", CVE_OK)
def test_cve_scan_allowed(m, t):
    d = P.decide("cve-scan", m, t); assert d.allow, d.reason


@pytest.mark.parametrize("role", ["steward", "cve-scan"])
@pytest.mark.parametrize("m,t", DENIED_FOR_BOTH)
def test_everything_else_is_denied(role, m, t):
    d = P.decide(role, m, t); assert not d.allow and d.reason


@pytest.mark.parametrize("m,t", [("GET", "/system/df"), ("GET", f"/containers/{ID}/json"), ("DELETE", f"/images/{ID}"),
                                 ("DELETE", f"/containers/{ID}?v=0"), ("POST", "/build/prune?keep-storage=1")])
def test_cve_scan_is_read_only_and_cannot_use_steward_only_endpoints(m, t):
    assert not P.decide("cve-scan", m, t).allow


def test_cve_scan_never_mutates():
    for m in ("POST", "PUT", "DELETE", "PATCH"):
        for t in ("/images/json", "/containers/json", f"/images/{ID}/json", "/_ping"):
            assert not P.decide("cve-scan", m, t).allow


def test_image_export_is_cve_scan_only():
    assert not P.decide("steward", "GET", f"/images/{ID}/get").allow


@pytest.mark.parametrize("t", [f"/containers/{ID}", f"/containers/{ID}?v=1", f"/containers/{ID}?force=1&v=0", f"/containers/{ID}?v=0&force=true",
                               f"/containers/{ID}?v=0&v=1", f"/containers/{ID}?link=1&v=0"])
def test_container_delete_requires_v0_and_no_force_or_link(t):
    assert not P.decide("steward", "DELETE", t).allow


@pytest.mark.parametrize("t", [f"/images/{ID}?force=1", f"/images/{ID}?force=true", "/images/ubuntu:latest?force=1", f"/images/{ID}?noprune=0&noprune=1"])
def test_image_delete_never_forced(t):
    assert not P.decide("steward", "DELETE", t).allow


@pytest.mark.parametrize("t", ["/build/prune", "/build/prune?all=1", "/build/prune?keep-storage=abc", "/build/prune?keep-storage=-1",
                               "/build/prune?keep-storage=1&keep-storage=2"])
def test_build_prune_needs_one_numeric_keep_storage(t):
    assert not P.decide("steward", "POST", t).allow


@pytest.mark.parametrize("t", ["//images/json", "/images//json", "/images/../volumes", f"/containers/{ID}/../../volumes", "/images/%2e%2e/volumes",
                               "/images%2fjson", "/images/json%00", "/images/json\r\nX: y", "http://evil/images/json", "images/json", "/images/json#x",
                               "/v1.43/../volumes", "/v9/images/json", "/vx.1/images/json"])
def test_path_hygiene(t):
    assert not P.decide("steward", "GET", t).allow


@pytest.mark.parametrize("m", ["get", "Get", "HEAD", "OPTIONS", "TRACE", "CONNECT", "PATCH", ""])
def test_odd_methods_are_denied(m):
    assert not P.decide("steward", m, "/images/json").allow


@pytest.mark.parametrize("role", ["", "root", "admin", "Steward", "steward ", None, "cve_scan"])
def test_unknown_roles_are_denied(role):
    d = P.decide(role, "GET", "/_ping"); assert not d.allow and "role" in d.reason


@pytest.mark.parametrize("h", [{"Connection": "Upgrade"}, {"Upgrade": "tcp"}, {"connection": "keep-alive, upgrade"}, {"Transfer-Encoding": "chunked"}])
def test_hijack_upgrade_and_chunked_are_denied(h):
    assert not P.decide("steward", "GET", "/images/json", headers=h).allow


def test_body_size_limit():
    assert P.decide("steward", "POST", "/build/prune?keep-storage=1", body_len=1024).allow
    assert not P.decide("steward", "POST", "/build/prune?keep-storage=1", body_len=65 * 1024).allow


def test_deny_reason_never_echoes_secret_looking_input():
    d = P.decide("steward", "GET", "/images/json?token=ghp_" + "a" * 36)
    assert "ghp_" not in d.reason


def test_one_socket_per_role_and_no_shared_default():
    assert set(P.SOCKETS) == {"steward", "cve-scan"} and len(set(P.SOCKETS.values())) == 2
    assert all(p.startswith("/run/docker-proxy/") and p.endswith(".sock") for p in P.SOCKETS.values())


def test_steward_client_only_uses_allowed_endpoints():
    """Every endpoint the steward's DockerAPI calls must pass the proxy for role steward. Fails today on exec (the DinD prune and
    runner clean must move to the runner post-job hook in proxy mode); see docs/docker-socket-proxy.md."""
    src = (ROOT / "src/orchestrator/steward/docker_api.py").read_text()
    calls = re.findall(r'_req\("(GET|POST|DELETE)",\s*f?"([^"]+)"', src)
    assert len(calls) >= 8
    bad = []
    for m, t in calls:
        t = re.sub(r"\{[^}]*\}", "a" * 64, t).replace("1 if all else 0", "1").replace("1 if force else 0", "0")
        t = t.replace("/containers/" + "a" * 64 + "?force=0&v=0", "/containers/" + "a" * 64 + "?force=0&v=0")
        if not P.decide("steward", m, t).allow:
            bad.append((m, t))
    assert bad == []
