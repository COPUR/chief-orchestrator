"""Intake HTTP endpoint (loopback): verified webhooks (POST /webhooks/<source>), the MCP streamable-HTTP transport
(POST <intake.mcp.http_path>, bearer token, JSON responses) and GET /healthz. Every entry point authenticates: webhooks
by the source's signature or passcode, MCP by an agent token plus RBAC. Request bodies are size-capped; nothing is logged."""
from __future__ import annotations
import json, re, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ..mask import mask

LOOPBACK_ORIGIN = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$")


class IntakeHttp:
    def __init__(self, c, service, sources: dict, mcp_server, registry):
        self.c, self.svc, self.sources, self.mcp, self.registry = c, service, sources, mcp_server, registry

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


def handler(app: IntakeHttp):
    max_body = app.c["intake"]["http"]["max_body"]; mcp_path = app.c["intake"]["mcp"]["http_path"]

    class H(BaseHTTPRequestHandler):
        server_version = "ChiefIntake"
        sys_version = ""

        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = b"" if obj is None else mask(json.dumps(obj, default=str)).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store"); self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers(); self.wfile.write(body)

        def do_GET(self):
            if urllib.parse.urlparse(self.path).path == "/healthz":
                return self._send(200, {"ok": True})
            if urllib.parse.urlparse(self.path).path == mcp_path:
                return self._send(405, {"error": "SSE stream not offered; POST JSON-RPC messages"})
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
