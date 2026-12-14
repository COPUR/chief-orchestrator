"""Chief gateway MCP server (JSON-RPC 2.0 over stdio, protocol from config), sibling of the intake MCP server.

Tools: register_chief, heartbeat, deregister, list_chiefs (read-only), next_work, report_progress, complete_work.
AuthN: a per-chief bearer token, stored only as a SHA-256 hash in the vault secret chiefs.token_registry_secret; the token
reaches this process through the vault entry named by $CHIEF_GATEWAY_TOKEN_SECRET (or $CHIEF_GATEWAY_TOKEN).
RBAC (default deny): chief.self may register, heartbeat, deregister and pull work only for ITSELF and its own family;
orchestrator.admin may manage any chief. Progress and completion are signalled back to the card's CardWorkflow.
Tokens are never logged and every output is masked."""
from __future__ import annotations
import asyncio, hashlib, hmac, json, sys, threading
from .. import config as C
from ..mask import mask
from .registry import RegistryError, from_config

ROLES = ("chief.self", "orchestrator.admin")
UNAUTHENTICATED, FORBIDDEN, INVALID = -32001, -32003, -32602
_ID = {"chief_id": {"type": "string", "description": "your chief id (defaults to the token's chief)"}}
_AI_MODELS_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"provider": {"type": "string"}, "model": {"type": "string"}, "version": {"type": "string"}},
        "required": ["provider", "model", "version"],
    },
}
TOOLS = {
    "register_chief": {"description": "Register (or re-register) this chief: family, task queue, capabilities/skills, Kaneo user, identity reference and AI models.",
                       "inputSchema": {"type": "object", "properties": {**_ID, "family": {"type": "string"}, "task_queue": {"type": "string"},
                                       "capabilities": {"type": "array", "items": {"type": "string"}}, "kaneo_user": {"type": "string"},
                                       "identity_ref": {"type": "string", "description": "vault reference such as keychain:chief.den.orch-token"},
                                       "entity_type": {"type": "string", "enum": ["chief", "agent"]}, "ai_models": _AI_MODELS_SCHEMA},
                                       "required": ["family", "task_queue", "kaneo_user", "identity_ref"]}},
    "heartbeat": {"description": "Keep this chief live (optionally refreshing active AI models). Missing heartbeats beyond the TTL return its cards to the queue.",
                  "inputSchema": {"type": "object", "properties": {**_ID, "ai_models": _AI_MODELS_SCHEMA}}},
    "deregister": {"description": "Take this chief out of dispatch (kept on record).", "inputSchema": {"type": "object", "properties": dict(_ID)}},
    "list_chiefs": {"description": "Read-only list of registered chiefs, their health and optional live AI inventory.",
                    "inputSchema": {"type": "object", "properties": {"family": {"type": "string"}, "include_ai_inventory": {"type": "boolean"},
                                    "include_deregistered": {"type": "boolean"},
                                    "limit": {"type": "integer", "minimum": 1},
                                    "offset": {"type": "integer", "minimum": 0}}}},
    "next_work": {"description": "Pull the next card dispatched to you, or none.",
                  "inputSchema": {"type": "object", "properties": {"family": {"type": "string"}}, "required": ["family"]}},
    "report_progress": {"description": "Report progress on a card you are working on (signalled to its CardWorkflow).",
                        "inputSchema": {"type": "object", "properties": {"card_key": {"type": "string"}, "note": {"type": "string"}, "pr": {"type": "integer"}},
                                        "required": ["card_key", "note"]}},
    "complete_work": {"description": "Complete a card: give the pull request number (or a note when there is nothing to merge).",
                      "inputSchema": {"type": "object", "properties": {"card_key": {"type": "string"}, "pr": {"type": "integer"}, "note": {"type": "string"}},
                                      "required": ["card_key"]}},
}
PUBLIC_FIELDS = ("chief_id", "family", "entity_type", "task_queue", "capabilities", "ai_models", "status", "healthy",
                 "heartbeat_age_s", "last_heartbeat_at", "registered_at")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class TokenRegistry:
    """{"chiefs": {"<chief_id>": {"sha256": "<hex>", "roles": [...], "family": "DEN"}}}: hashes only, from the vault."""
    def __init__(self, doc):
        self.chiefs = {}
        for cid, a in ((doc or {}).get("chiefs") or {}).items():
            if not isinstance(a, dict) or len(str(a.get("sha256", ""))) != 64:
                continue
            self.chiefs[cid] = {"sha256": a["sha256"], "roles": [r for r in a.get("roles", []) if r in ROLES], "family": str(a.get("family", ""))}

    def authenticate(self, token):
        if not token or not isinstance(token, str):
            return None
        h, found = token_hash(token), None
        for cid, a in self.chiefs.items():                          # constant-time compare against every entry
            if hmac.compare_digest(h, a["sha256"]):
                found = {"user": f"chief:{cid}", "chief_id": cid, "family": a["family"], "roles": a["roles"], "via": "mcp"}
        return found


def load_tokens(secrets, name) -> TokenRegistry:
    raw = secrets.get(name)
    try:
        return TokenRegistry(json.loads(raw) if raw else None)
    except ValueError:
        return TokenRegistry(None)


class Forbidden(PermissionError):
    pass


class ChiefGateway:
    def __init__(self, c, registry, signal=None, audit=None):
        self.c, self.reg = c, registry
        self.signal = signal or (lambda wid, kind, payload: {"ok": False, "reason": "no signaller"})
        self.audit = audit or (lambda **kw: None)
        self.families = {str(r.get("chief") or "").upper(): r for r in c.get("repos", []) if r.get("chief")}

    # ---------------------------------------------------------------- JSON-RPC
    def _ok(self, mid, result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def _err(self, mid, code, msg):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": mask(msg)[:500]}}

    def _tool_result(self, obj, is_error=False):
        return {"content": [{"type": "text", "text": mask(json.dumps(obj, default=str))}],
                "structuredContent": json.loads(mask(json.dumps(obj, default=str))), "isError": is_error}

    @staticmethod
    def roles(identity):
        return set((identity or {}).get("roles") or []) & set(ROLES)

    def handle(self, msg, identity):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return self._err(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
        mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
        if "id" not in msg:
            return None
        if method == "initialize":
            return self._ok(mid, {"protocolVersion": self.c["chiefs"]["protocol_version"], "capabilities": {"tools": {"listChanged": False}},
                                  "serverInfo": {"name": "chief-orchestrator-gateway", "version": "1.0.0"}})
        if method == "ping":
            return self._ok(mid, {})
        if identity is None:
            return self._err(mid, UNAUTHENTICATED, "unauthenticated: a valid chief token is required")
        if method == "tools/list":
            tools = [{"name": n, "description": t["description"], "inputSchema": t["inputSchema"]} for n, t in TOOLS.items()] if self.roles(identity) else []
            return self._ok(mid, {"tools": tools})
        if method != "tools/call":
            return self._err(mid, -32601, f"method not found: {method}")
        tool, args = params.get("name"), params.get("arguments") or {}
        if tool not in TOOLS:
            return self._err(mid, INVALID, f"unknown tool {tool!r}")
        if not isinstance(args, dict):
            return self._err(mid, INVALID, "arguments must be an object")
        try:
            self._authorize(identity, tool, args)
        except Forbidden as e:
            self.audit(event="chief_deny", actor=identity.get("user"), tool=tool, detail=str(e)[:200])
            return self._err(mid, FORBIDDEN, f"forbidden: {e}")
        self.audit(event="chief_allow", actor=identity.get("user"), tool=tool)
        try:
            return self._ok(mid, self._tool_result(getattr(self, "t_" + tool)(args, identity)))
        except (RegistryError, ValueError, TypeError, KeyError) as e:
            return self._ok(mid, self._tool_result({"error": f"{type(e).__name__}: {e}"}, is_error=True))

    # ---------------------------------------------------------------- RBAC: default deny, chief.self only on itself
    def _authorize(self, identity, tool, args):
        roles = self.roles(identity)
        if "orchestrator.admin" in roles:
            return
        if "chief.self" not in roles:
            raise Forbidden(f"{tool} needs role chief.self or orchestrator.admin")
        if args.get("chief_id", identity["chief_id"]) != identity["chief_id"]:
            raise Forbidden("chief.self may act only on itself")
        fam = args.get("family")
        if fam is not None and str(fam) != identity["family"]:
            raise Forbidden("chief.self may act only on its own family")
        if tool == "list_chiefs" and args.get("include_ai_inventory") and fam is None:
            raise Forbidden("chief.self must scope ai_inventory to its own family")

    def _target(self, a, ident):
        return a.get("chief_id") or ident["chief_id"]

    # ---------------------------------------------------------------- tools
    def t_register_chief(self, a, ident):
        fam = str(a.get("family", ""))
        if fam not in self.families:
            raise ValueError(f"family {fam} has no configured repo; ask the orchestrator admin to add it to the config")
        etype = a["entity_type"] if "entity_type" in a else "chief"
        return self.reg.register(self._target(a, ident), fam, a.get("task_queue"), a.get("capabilities") or [], a.get("kaneo_user"),
                                 a.get("identity_ref"), by=ident["user"], ai_models=a.get("ai_models"), entity_type=etype)

    def t_heartbeat(self, a, ident):
        return self._public(self.reg.heartbeat(self._target(a, ident), by=ident["user"], ai_models=a.get("ai_models")))

    def t_deregister(self, a, ident):
        return self._public(self.reg.deregister(self._target(a, ident), by=ident["user"]))

    def t_list_chiefs(self, a, ident):
        offset = a.get("offset", 0)
        ai_cfg = (self.c.get("chiefs") or {}).get("ai_inventory") or {}
        ai_enabled = self.reg.ai_inventory_enabled and bool(ai_cfg.get("enabled", True))
        include_inv = bool(a.get("include_ai_inventory", False))
        chiefs_page, inv, total, eff_limit = self.reg.list_and_inventory(
            family=a.get("family"),
            include_deregistered=bool(a.get("include_deregistered", False)),
            include_ai_inventory=include_inv,
            limit=a.get("limit"),
            offset=offset,
            ai_enabled=ai_enabled,
        )
        res = {
            "chiefs": [self._public(r) for r in chiefs_page],
            "total": total,
            "limit": eff_limit,
            "offset": offset,
            "has_more": (offset + len(chiefs_page)) < total,
        }
        if include_inv:
            res["ai_inventory"] = inv
        return res

    def t_next_work(self, a, ident):
        cid = ident["chief_id"] if "orchestrator.admin" not in self.roles(ident) else a.get("chief_id", ident["chief_id"])
        if not self.reg.healthy(cid):
            return {"work": None, "reason": "not live: register_chief or send a heartbeat first"}
        return {"work": self.reg.next_work(cid)}

    def _own_work(self, a, ident):
        cid = ident["chief_id"]
        w = self.reg.work_for(cid, str(a.get("card_key", "")))
        if w is None:
            raise ValueError(f"card {a.get('card_key')!r} is not dispatched to {cid}")
        return cid, w

    def t_report_progress(self, a, ident):
        cid, w = self._own_work(a, ident)
        payload = {"note": str(a.get("note", ""))[:2000], "chief_id": cid}
        if a.get("pr") is not None:
            payload["pr"] = int(a["pr"])
        return {"card_key": w["card_key"], "signalled": self.signal(w["workflow_id"], "progress", payload)}

    def t_complete_work(self, a, ident):
        if a.get("pr") is None and not a.get("note"):
            raise ValueError("complete_work needs pr or note")
        cid, w = self._own_work(a, ident)
        payload = {**({"pr": int(a["pr"])} if a.get("pr") is not None else {}), "note": str(a.get("note", ""))[:2000], "chief_id": cid}
        res = self.signal(w["workflow_id"], "complete", payload)
        self.reg.finish_work(cid, w["card_key"], "completed")
        return {"card_key": w["card_key"], "state": "completed", "signalled": res}

    @staticmethod
    def _public(rec):
        return {k: rec[k] for k in PUBLIC_FIELDS if k in rec}


class TemporalSignaller:
    """progress -> signal `progress`; complete -> update `chief_report` (validated by the workflow)."""
    def __init__(self, connect):
        self.connect, self._loop, self._lock = connect, None, threading.Lock()

    def _lp(self):
        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                threading.Thread(target=self._loop.run_forever, daemon=True, name="chief-gateway-temporal").start()
            return self._loop

    def __call__(self, wid, kind, payload):
        async def go():
            h = (await self.connect()).get_workflow_handle(wid)
            if kind == "complete":
                r = await h.execute_update("chief_report", payload)
                return {"ok": True, "accepted": bool(r.get("accepted"))}
            await h.signal(kind, payload)
            return {"ok": True}
        return asyncio.run_coroutine_threadsafe(go(), self._lp()).result(timeout=30)


def identity_from_env(c, env=None):
    from ..intake.vault import SecretReader
    sec = SecretReader(C.intake(c), env=env)
    ch = c["chiefs"]
    token = C.env_secret(ch["token_env"], env)
    name = C.env_secret(ch["token_secret_env"], env)
    if not token and name:
        try:
            token = sec.get(name)
        except Exception:
            token = None
    return load_tokens(sec, ch["token_registry_secret"]).authenticate(token)


def serve_stdio(gw, identity, stdin, stdout):
    for line in stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            resp = gw.handle(msg, identity)
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n"); stdout.flush()


def build(c, env=None, signal=None):
    from ..intake.store import IntakeStore
    from ..client import connect
    st = IntakeStore(C.intake(c)["store_dir"])
    return ChiefGateway(c, from_config(c), signal=signal or TemporalSignaller(connect), audit=lambda **kw: st.audit(**kw))


def main(argv=None, stdin=None, stdout=None, env=None, signal=None):
    import os
    e = dict(os.environ) if env is None else env
    c = C.load(env=e)
    gw = build(c, env=e, signal=signal)
    serve_stdio(gw, identity_from_env(c, e), stdin or sys.stdin, stdout or sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
