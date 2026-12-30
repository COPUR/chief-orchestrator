"""Shared intake test fixtures: a config overlay in tmp (real loader + validation), an adapter context wired to fakes,
secrets in a tmp secrets dir (never the keychain), canonical Gherkin and KPIs."""
from __future__ import annotations
import copy, json, pathlib, sys
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from orchestrator import config as C  # noqa: E402
from orchestrator.intake import core as IC, httpclient as H, ports, vault as S, store as ST  # noqa: E402

FX = ROOT / "tests/fixtures/intake"
GHERKIN = ("Feature: Payment status\n  Scenario: a paid invoice shows as paid\n    Given an invoice of 10 EUR\n"
           "    When the payment is captured\n    Then the invoice status is paid\n")
KPIS = [{"measure": "coverage", "op": ">=", "target": 85}]
JIRA_SITE = ("https://c" + "opur-test.atlassian.net")
FIGMA_FILE = "FIGMAFAKEFILE0000000"


def fixture(name):
    return json.loads((FX / name).read_text())


def merge(a, b):
    out = copy.deepcopy(a)
    for k, v in (b or {}).items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def make_cfg(tmp_path, overrides=None, env=None):
    base = yaml.safe_load((ROOT / "config/orchestrator.yaml").read_text())
    tmp = pathlib.Path(tmp_path)
    over = merge({"intake": {"store_dir": str(tmp / "intake"), "secrets": {"dir": str(tmp / "secrets"), "keychain": False}},
                  "reports": {"dir": str(tmp / "reports"), "kpi_file": str(tmp / "kpi.json"), "sweep_file": str(tmp / "sweep.jsonl"),
                              "junit_file": str(tmp / "junit.xml"), "steward_audit": str(tmp / "steward.jsonl")},
                  "release": {"store": "file", "file_dir": str(tmp / "events"), "var_dir": str(tmp / "rv")},
                  "paths": {"var_dir": str(tmp / "var")}}, overrides or {})
    p = tmp / "orchestrator.test.yaml"
    combined = merge(base, over)
    if "repos" in (overrides or {}) and "ev_pnc" not in (overrides or {}):
        combined.pop("ev_pnc", None)
    p.write_text(yaml.safe_dump(combined))
    return C.load(path=p, env=env or {})


def put_secret(tmp_path, name, value):
    d = pathlib.Path(tmp_path) / "secrets"; d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(value)


def make_ctx(tmp_path, c, opener=None, run=None, base_override=None):
    i = C.intake(c)
    opts = {**i["http_client"], "backoff_base_s": 0.001, "backoff_max_s": 0.002}

    def http(base, headers):
        return H.JsonClient(base_override or base, headers, opts, **({"opener": opener} if opener else {}), sleep=lambda s: None)
    return ports.AdapterContext(config=c, intake=i, secrets=S.SecretReader(i, env={}), http=http,
                                run=run or (lambda *a, **k: (_ for _ in ()).throw(AssertionError("no subprocess expected"))),
                                store=ST.IntakeStore(i["store_dir"]))


def jira_cfg(tmp_path, **extra):
    put_secret(tmp_path, "chief.orch.jira-email", "bot@example.invalid")
    put_secret(tmp_path, "chief.orch.jira-api-token", "SENTINEL-NOT-A-REAL-CREDENTIAL")
    put_secret(tmp_path, "chief.orch.jira-webhook-secret", "whsec-test-only")
    return make_cfg(tmp_path, merge({"intake": {"sources": {"jira": {"enabled": True, "site": JIRA_SITE, "project_keys": ["PAY"],
                                                                     "acceptance_field": "customfield_10050", "project_family": {"PAY": "DEN"}}},
                                                "sinks": {"jira-status": {"enabled": True, "transitions": {"handed_off": "In Progress"}},
                                                          "report-jira": {"enabled": True, "issue_key": "PAY-1"}}}}, extra))


def figma_cfg(tmp_path, **extra):
    put_secret(tmp_path, "chief.orch.figma-token", "SENTINEL-NOT-A-REAL-CREDENTIAL")
    put_secret(tmp_path, "chief.orch.figma-webhook-passcode", "passcode-test-only")
    return make_cfg(tmp_path, merge({"intake": {"sources": {"figma": {"enabled": True, "file_keys": [FIGMA_FILE], "file_family": {FIGMA_FILE: "OPF"}}},
                                                "sinks": {"figma-status": {"enabled": True}, "report-figma": {"enabled": True, "file_key": FIGMA_FILE}}}}, extra))


def service(c, ctx, starter=None):
    return IC.IntakeService(c, ctx.store, starter=starter)


class FakeServer:
    """A local fake HTTP API (real sockets, loopback, port 0) serving recorded fixtures and recording every request."""
    def __init__(self, routes):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.routes, self.calls = routes, []
        fs = self

        class Hd(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                import urllib.parse
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                u = urllib.parse.urlparse(self.path)
                fs.calls.append({"method": self.command, "path": u.path, "query": u.query, "headers": dict(self.headers), "body": body})
                for (m, prefix), resp in fs.routes.items():
                    if m == self.command and u.path.startswith(prefix):
                        status, obj = resp(fs.calls[-1]) if callable(resp) else resp
                        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                        self.send_response(status)
                        if status == 429:
                            self.send_header("Retry-After", "0")
                        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
                        return
                self.send_response(404); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")
            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _do

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Hd)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def methods(self):
        return [(c["method"], c["path"]) for c in self.calls]

    def close(self):
        self.srv.shutdown(); self.srv.server_close()
