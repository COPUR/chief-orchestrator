"""MCP server intake (JSON-RPC 2.0, protocol 2025-06-18): stdio transport and streamable HTTP (POST, JSON responses) on a
loopback port. Tools: submit_work_item, refine_work_item, get_work_item_status, list_work_items, attach_design_ref.
Every call needs an authenticated identity (per-agent bearer token, stored only as a SHA-256 hash in the secret store) and
an RBAC role: intake.submit, intake.read or intake.admin. Default deny. Tokens are never logged and are masked in output."""
from __future__ import annotations
import hashlib, hmac, json, sys
from .. import config as C, hermes as H
from ..mask import mask
from . import model as M
from .core import Forbidden
from .store import StoreError

ROLES = ("intake.submit", "intake.read", "intake.admin")
ITEM_SCHEMA = {"type": "object", "properties": {
    "source_id": {"type": "string", "description": "your stable id for this request (idempotency)"},
    "title": {"type": "string"}, "description": {"type": "string"}, "family": {"type": "string"},
    "acceptance": {"type": "string", "description": "Gherkin feature text"},
    "kpis": {"type": "array", "items": {"type": "object", "properties": {"measure": {"type": "string"}, "op": {"type": "string"}, "target": {}}}},
    "design_refs": {"type": "array", "items": {"type": "string"}}, "links": {"type": "array", "items": {"type": "string"}},
    "priority": {"type": "string", "enum": list(M.PRIORITIES)}}, "required": ["source_id", "title"]}
TOOLS = {
    "submit_work_item": {"role": "intake.submit", "description": "Submit a work item. Without Gherkin acceptance and KPIs it is stored as needs_refinement and never dispatched.",
                         "inputSchema": ITEM_SCHEMA},
    "refine_work_item": {"role": "intake.submit", "description": "Change fields of a work item you submitted (admins: any).",
                         "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "patch": {"type": "object"}}, "required": ["id", "patch"]}},
    "get_work_item_status": {"role": "intake.read", "description": "Status, card link, problems and recent sink results of a work item.",
                             "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    "list_work_items": {"role": "intake.read", "description": "List work items (filter by source or status).",
                        "inputSchema": {"type": "object", "properties": {"source": {"type": "string"}, "status": {"type": "string"}, "limit": {"type": "integer"}}}},
    "attach_design_ref": {"role": "intake.submit", "description": "Attach a Figma file/frame URL to a work item you submitted.",
                          "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "url": {"type": "string"}}, "required": ["id", "url"]}},
}
HERMES_TOOLS = {
    "dispatch_to_hermes": {"role": "intake.submit", "description": "Dispatch a work order API-first to Hermes (bounded 24h GUI fallback only on API failure).",
                           "inputSchema": {"type": "object", "properties": {"work_id": {"type": "string"}, "chief": {"type": "string"}, "family": {"type": "string"}, "command": {"type": "string"}, "acceptance": {"type": "string"}, "kpis": {"type": "array"}}, "required": ["work_id", "chief", "family", "command", "acceptance", "kpis"]}},
    "list_hermes_orders": {"role": "intake.read", "description": "List Hermes work orders and current delivery receipts.",
                           "inputSchema": {"type": "object", "properties": {"chief": {"type": "string"}, "status": {"type": "string"}}}},
    "record_hermes_receipt": {"role": "intake.submit", "description": "Record a Hermes delivery receipt (delivered, failed, blocked, expired).",
                              "inputSchema": {"type": "object", "properties": {"work_id": {"type": "string"}, "status": {"type": "string"}, "detail": {"type": "string"}}, "required": ["work_id", "status"]}},
}
UNAUTHENTICATED, FORBIDDEN, INVALID = -32001, -32003, -32602


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class TokenRegistry:
    """{"agents": {"<agent>": {"sha256": "<hex>", "roles": [...]}}}; loaded from the secret store, hashes only."""
    def __init__(self, doc: dict | None):
        self.agents = {}
        for name, a in ((doc or {}).get("agents") or {}).items():
            roles = [r for r in a.get("roles", []) if r in ROLES]
            if len(str(a.get("sha256", ""))) == 64:
                self.agents[name] = {"sha256": a["sha256"], "roles": roles}

    def authenticate(self, token):
        if not token or not isinstance(token, str):
            return None
        h = token_hash(token); found = None
        for name, a in self.agents.items():           # constant-time compare against every entry
            if hmac.compare_digest(h, a["sha256"]):
                found = {"user": f"agent:{name}", "roles": a["roles"], "via": "mcp"}
        return found


def load_registry(ctx) -> TokenRegistry:
    raw = ctx.secrets.get(ctx.intake["mcp"]["token_registry_secret"])
    try:
        return TokenRegistry(json.loads(raw) if raw else None)
    except ValueError:
        return TokenRegistry(None)


def allowed(identity, tool, catalog=None) -> bool:
    spec = (catalog or TOOLS).get(tool)
    roles = set((identity or {}).get("roles") or [])
    return bool(spec) and (spec["role"] in roles or "intake.admin" in roles)


class McpServer:
    def __init__(self, c, service, audit=None, hermes=None):
        self.c, self.svc = c, service
        self.audit = audit or (lambda **kw: None)
        self._hermes = hermes

    def _catalog(self):
        return {**TOOLS, **HERMES_TOOLS} if self._hermes is not None else TOOLS

    def _hermes_bridge(self):
        return self._hermes or H.HermesBridge.from_config(self.c)

    def _ok(self, mid, result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def _err(self, mid, code, msg):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": mask(msg)[:500]}}

    def _tool_result(self, obj, is_error=False):
        return {"content": [{"type": "text", "text": mask(json.dumps(obj, default=str))}], "structuredContent": obj, "isError": is_error}

    def handle(self, msg, identity):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return self._err(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
        mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
        if "id" not in msg:                                   # notification: no response
            return None
        if method == "initialize":
            return self._ok(mid, {"protocolVersion": self.c["intake"]["mcp"]["protocol_version"],
                                  "capabilities": {"tools": {"listChanged": False}},
                                  "serverInfo": {"name": "chief-orchestrator-intake", "version": "1.0.0"}})
        if method == "ping":
            return self._ok(mid, {})
        if identity is None:
            return self._err(mid, UNAUTHENTICATED, "unauthenticated: a valid agent token is required")
        if method == "tools/list":
            cat = self._catalog()
            return self._ok(mid, {"tools": [{"name": n, "description": t["description"], "inputSchema": t["inputSchema"]}
                                            for n, t in cat.items() if allowed(identity, n, cat)]})
        if method != "tools/call":
            return self._err(mid, -32601, f"method not found: {method}")
        tool, args = params.get("name"), params.get("arguments") or {}
        full_cat = {**TOOLS, **HERMES_TOOLS}
        if tool not in full_cat:
            return self._err(mid, INVALID, f"unknown tool {tool!r}")
        if not allowed(identity, tool, full_cat):
            self.audit(event="mcp_deny", actor=identity.get("user"), tool=tool)
            return self._err(mid, FORBIDDEN, f"forbidden: {tool} needs role {full_cat[tool]['role']}")
        self.audit(event="mcp_allow", actor=identity.get("user"), tool=tool)
        try:
            return self._ok(mid, self._tool_result(getattr(self, "t_" + tool)(args, identity)))
        except (M.ValidationError, StoreError, Forbidden, H.HermesError, ValueError, TypeError) as e:
            return self._ok(mid, self._tool_result({"error": f"{type(e).__name__}: {e}"}, is_error=True))

    def t_submit_work_item(self, a, ident):
        if not isinstance(a, dict):
            raise ValueError("arguments must be an object")
        item = {k: a[k] for k in ("title", "description", "family", "acceptance", "kpis", "design_refs", "links", "priority") if k in a}
        agent = ident["user"].split(":", 1)[-1]
        item.update(source="mcp", source_id=f"{agent}-{a.get('source_id', '')}", requester={"source": "mcp", "agent": agent})
        return self.svc.submit(item, ident)

    def t_refine_work_item(self, a, ident):
        if not isinstance(a.get("patch"), dict):
            raise ValueError("patch must be an object")
        return self.svc.refine(str(a.get("id", "")), a["patch"], ident)

    def t_get_work_item_status(self, a, ident):
        return self.svc.status(str(a.get("id", "")))

    def t_list_work_items(self, a, ident):
        return {"items": self.svc.list(source=a.get("source"), status=a.get("status"), limit=int(a.get("limit") or 50))}

    def t_attach_design_ref(self, a, ident):
        return self.svc.attach_design_ref(str(a.get("id", "")), str(a.get("url", "")), ident)

    def t_dispatch_to_hermes(self, a, ident):
        return self._hermes_bridge().dispatch(a, actor=ident.get("user", "mcp"))

    def t_list_hermes_orders(self, a, ident):
        return {"orders": self._hermes_bridge().list_orders(chief=a.get("chief"), status=a.get("status"))}

    def t_record_hermes_receipt(self, a, ident):
        return self._hermes_bridge().record_receipt(
            str(a.get("work_id") or ""),
            str(a.get("status") or ""),
            detail=str(a.get("detail") or ""),
            actor=ident.get("user", "hermes"),
        )


def serve_stdio(server: McpServer, identity, stdin=None, stdout=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            resp = server.handle(msg, identity)
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n"); stdout.flush()


def main(argv=None, stdin=None, stdout=None, env=None, starter=None):
    """stdio entry: identity from the env var named in config (intake.mcp.stdio_token_env), checked against the registry."""
    from .core import IntakeService, context
    c = C.cfg()
    ctx = context(c, env=env)
    token = C.env_secret(c["intake"]["mcp"]["stdio_token_env"], env)
    identity = load_registry(ctx).authenticate(token)
    svc = IntakeService(c, ctx.store, starter=starter)
    serve_stdio(McpServer(c, svc, audit=lambda **kw: ctx.store.audit(**kw)), identity, stdin, stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
