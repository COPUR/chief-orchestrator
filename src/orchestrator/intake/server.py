"""Intake HTTP endpoint (loopback): verified webhooks (POST /webhooks/<source>), the MCP streamable-HTTP transport
(POST <intake.mcp.http_path>, bearer token, JSON responses) and GET /healthz. Every entry point authenticates: webhooks
by the source's signature or passcode, MCP by an agent token plus RBAC. Request bodies are size-capped; nothing is logged."""
from __future__ import annotations
import json, pathlib, re, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .. import hermes as H, verify_gate as VG
from ..chiefs import registry as CR
from ..mask import mask

LOOPBACK_ORIGIN = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$")


class IntakeHttp:
    def __init__(self, c, service, sources: dict, mcp_server, registry, hermes=None, chief_registry=None, verify_gate=None):
        self.c, self.svc, self.sources, self.mcp, self.registry = c, service, sources, mcp_server, registry
        self._hermes, self._chiefs, self._vgate = hermes, chief_registry, verify_gate

    def hermes(self):
        return self._hermes or H.HermesBridge.from_config(self.c)

    def chief_registry(self):
        return self._chiefs or CR.from_config(self.c)

    def verify_gate(self):
        return self._vgate or VG.VerificationGate.from_config(self.c)

    def _auth_role(self, headers, role: str):
        h = {k.lower(): v for k, v in headers.items()}
        origin = h.get("origin")
        if origin and not LOOPBACK_ORIGIN.match(origin):
            return None, (403, {"error": "origin not allowed"})
        auth = h.get("authorization", "")
        identity = self.registry.authenticate(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
        if identity is None:
            return None, (401, {"error": "unauthenticated: a valid agent token is required"})
        roles = set(identity.get("roles") or [])
        if role not in roles and "intake.admin" not in roles:
            self.svc.store.audit("http_rbac_deny", actor=identity.get("user"), required=role)
            return None, (403, {"error": f"forbidden: role {role} required"})
        return identity, None

    def api_get(self, path: str, headers):
        _, err = self._auth_role(headers, "intake.read")
        if err is not None:
            return err
        if path == "/api/chiefs/health":
            return 200, {"chiefs": self.chief_registry().list()}
        if path == "/api/verification/summary":
            root = self.c.get("root") or str(pathlib.Path(__file__).resolve().parents[3])
            kpi_file = (self.c.get("reports") or {}).get("kpi_file")
            return 200, self.verify_gate().summary(root, kpi_file)
        if path == "/api/hermes/orders":
            return 200, {"orders": self.hermes().list_orders()}
        m = re.match(r"^/api/hermes/orders/([A-Za-z0-9][A-Za-z0-9_.-]{0,63})$", path)
        if m:
            rec = self.hermes().get_order(m.group(1))
            return (200, {"order": rec}) if rec else (404, {"error": "order not found"})
        return 404, {"error": "not found"}

    def api_post(self, path: str, headers, body: bytes):
        ident, err = self._auth_role(headers, "intake.submit")
        if err is not None:
            return err
        try:
            payload = json.loads(body)
        except ValueError:
            return 400, {"error": "invalid json body"}
        if not isinstance(payload, dict):
            return 400, {"error": "json object required"}
        if path == "/api/hermes/dispatch":
            try:
                rec = self.hermes().dispatch(payload, actor=ident["user"])
                return 202, {"order": rec}
            except H.HermesError as e:
                return 422, {"error": str(e)}
        if path == "/api/hermes/receipts":
            try:
                rec = self.hermes().record_receipt(
                    str(payload.get("work_id") or ""),
                    str(payload.get("status") or ""),
                    detail=str(payload.get("detail") or ""),
                    actor=ident["user"],
                )
                return 200, {"receipt": rec}
            except H.HermesError as e:
                code = 404 if "unknown work_id" in str(e) else 422
                return code, {"error": str(e)}
        return 404, {"error": "not found"}

    def webhook(self, source, headers, body):
        src = self.sources.get(source)
        if src is None or not src.supports_webhook:
            return 404, {"error": "no such webhook"}
        if not src.verify_webhook(headers, body):
            self.svc.store.audit("webhook_rejected", source=source)
            return 401, {"error": "signature verification failed"}
        try:
            items = src.parse_webhook(body)
        except (ValueError, KeyError, TypeError) as e:
            return 400, {"error": f"bad payload: {type(e).__name__}"}
        res = [self.svc.submit(it, {"user": f"webhook:{source}", "roles": [], "via": "webhook"}) for it in items]
        return 202, {"accepted": [{"id": r["id"], "status": r["status"], "outcome": r["outcome"]} for r in res]}

    def mcp_call(self, headers, body):
        h = {k.lower(): v for k, v in headers.items()}
        origin = h.get("origin")
        if origin and not LOOPBACK_ORIGIN.match(origin):
            return 403, {"error": "origin not allowed"}
        auth = h.get("authorization", "")
        identity = self.registry.authenticate(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
        try:
            msg = json.loads(body)
        except ValueError:
            return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if isinstance(msg, list):
            return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "batching is not supported"}}
        if identity is None and isinstance(msg, dict) and msg.get("method") not in ("initialize", "ping") and "id" in msg:
            return 401, self.mcp._err(msg.get("id"), -32001, "unauthenticated: a valid agent token is required")
        resp = self.mcp.handle(msg, identity)
        return (202, None) if resp is None else (200, resp)


def _mask_obj(v):
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, str):
        return mask(v)
    if isinstance(v, dict):
        return {k: _mask_obj(val) for k, val in v.items()}
    if isinstance(v, (list, tuple)):
        return [_mask_obj(x) for x in v]
    return mask(str(v))


def handler(app: IntakeHttp):
    max_body = app.c["intake"]["http"]["max_body"]; mcp_path = app.c["intake"]["mcp"]["http_path"]

    class H(BaseHTTPRequestHandler):
        server_version = "ChiefIntake"
        sys_version = ""

        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = b"" if obj is None else json.dumps(_mask_obj(obj)).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store"); self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers(); self.wfile.write(body)

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/healthz":
                return self._send(200, {"ok": True})
            if path == mcp_path:
                return self._send(405, {"error": "SSE stream not offered; POST JSON-RPC messages"})
            if path.startswith("/api/"):
                hdrs = {k: v for k, v in self.headers.items()}
                return self._send(*app.api_get(path, hdrs))
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > max_body:
                return self._send(413 if n > max_body else 400, {"error": "body required and capped"})
            body = self.rfile.read(n)
            path = urllib.parse.urlparse(self.path).path
            hdrs = {k: v for k, v in self.headers.items()}
            if path == mcp_path:
                return self._send(*app.mcp_call(hdrs, body))
            if path.startswith("/api/hermes/"):
                return self._send(*app.api_post(path, hdrs, body))
            m = re.match(r"^/webhooks/([a-z][a-z0-9_-]{0,40})$", path)
            if m:
                return self._send(*app.webhook(m.group(1), hdrs, body))
            return self._send(404, {"error": "not found"})
    return H


def make_server(c, app: IntakeHttp, port=None):
    h = c["intake"]["http"]
    srv = ThreadingHTTPServer((h["host"], h["port"] if port is None else port), handler(app))
    srv.daemon_threads = True
    return srv
