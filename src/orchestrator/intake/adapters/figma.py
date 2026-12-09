"""Figma REST adapters (free API). Source: poll file comments and versions. A top-level, unresolved comment carrying the
command tag (`#chief <FAMILY> <title>`) or a frame whose Dev Mode status is READY_FOR_DEV becomes a WorkItem with design
refs and frame metadata (name, node id, image export URL from GET /v1/images: a URL only, nothing is downloaded). Optional
webhook (Webhooks V2: the payload's `passcode` must equal the configured passcode). Sink: status replies as comments;
reports: the design-status section only. Never deletes or resolves anything in Figma."""
from __future__ import annotations
import hmac, json, re
from .. import model as M
from ..ports import PollResult, SinkPort, SinkRefused, SourcePort, register_sink, register_source
from ... import config as C

API = "https://api.figma.com"


def design_url(file_key, node_id=None):
    return f"https://www.figma.com/design/{file_key}" + (f"?node-id={node_id.replace(':', '-')}" if node_id else "")


class _FigmaBase:
    def _fopts(self):
        return self.ctx.intake["sources"]["figma"]

    def _client(self):
        o = self._fopts()
        tok = self.ctx.secrets.require(o["token_secret"])
        hdr = {"Authorization": "Bearer " + tok} if o["auth"] == "oauth" else {"X-Figma-Token": tok}
        return self.ctx.http(API, hdr)


@register_source("figma")
class FigmaSource(_FigmaBase, SourcePort):
    name = "figma"
    supports_poll = True
    supports_webhook = True

    def _fopts(self):
        return self.options

    def validate_options(self, o):
        if not (o.get("file_keys") or o.get("team_id")):
            raise C.ConfigError("figma source needs file_keys or team_id")

    def files(self, cl):
        keys = list(self.options["file_keys"])
        if self.options.get("team_id"):
            for p in cl.request("GET", f"/v1/teams/{self.options['team_id']}/projects").get("projects", []):
                keys += [f["key"] for f in cl.request("GET", f"/v1/projects/{p['id']}/files").get("files", [])]
        return list(dict.fromkeys(keys))

    def _family(self, file_key, token=None):
        fams = self.ctx.intake["families"]
        if token and token.upper() in fams:
            return token.upper()
        return self.options["file_family"].get(file_key) or (self.options["family_default"] or None)

    def comment_item(self, file_key, c, file_name="") -> M.WorkItem | None:
        tag = self.options["command_tag"]
        msg = c.get("message") or ""
        m = re.search(re.escape(tag) + r"(?:\s+([A-Za-z][A-Za-z0-9]{1,15}))?[ \t]*([^\n]*)", msg)
        if not m or c.get("resolved_at") or c.get("parent_id"):
            return None
        fam = self._family(file_key, m.group(1))
        title = m.group(2).strip() if (m.group(1) and m.group(1).upper() == fam) else (" ".join(x for x in (m.group(1), m.group(2)) if x).strip())
        node = ((c.get("client_meta") or {}).get("node_id"))
        user = c.get("user") or {}
        return M.WorkItem(source="figma", source_id=f"{file_key}:comment:{c['id']}", title=(title or f"Design request on {file_name or file_key}")[:200],
                          description=msg[:20000], family=fam, acceptance=M.extract_gherkin(msg), kpis=M.parse_kpis(msg),
                          design_refs=[M.figma_ref(design_url(file_key, node), name=file_name or None)],
                          requester={"source": "figma", "user_id": user.get("id", ""), "handle": user.get("handle", "")},
                          metadata={"file_key": file_key, "comment_id": c["id"], "node_id": node, "created_at": c.get("created_at")})

    def frame_item(self, file_key, node, version, image_url=None, file_name="") -> M.WorkItem:
        nid = node["id"]
        return M.WorkItem(source="figma", source_id=f"{file_key}:node:{nid}", title=f"Ready for dev: {node.get('name') or nid}"[:200],
                          description=f"Frame {node.get('name') or nid} in {file_name or file_key} is marked Ready for dev (version {version}).",
                          family=self._family(file_key),
                          design_refs=[M.figma_ref(design_url(file_key, nid), name=node.get("name"), image_url=image_url,
                                                   status="READY_FOR_DEV", version=version)],
                          metadata={"file_key": file_key, "node_id": nid, "version": version, "frame": node.get("name")})

    def _ready_nodes(self, node, depth=0):
        if (node.get("devStatus") or {}).get("type") == "READY_FOR_DEV":
            yield node
        for k in node.get("children") or []:
            yield from self._ready_nodes(k, depth + 1)

    def poll(self, cursor):
        cl = self._client()
        cur = json.loads(cursor) if isinstance(cursor, str) and cursor else (cursor or {})
        cc, vv = dict(cur.get("comments", {})), dict(cur.get("versions", {}))
        items = []
        for fk in self.files(cl):
            comments = cl.request("GET", f"/v1/files/{fk}/comments").get("comments", [])
            last = cc.get(fk, "")
            for c in sorted(comments, key=lambda x: x.get("created_at", "")):
                if c.get("created_at", "") > last:
                    it = self.comment_item(fk, c)
                    if it:
                        items.append(it)
                    cc[fk] = max(cc.get(fk, ""), c.get("created_at", ""))
            if not self.options["ready_for_dev"]:
                continue
            versions = cl.request("GET", f"/v1/files/{fk}/versions").get("versions", [])
            newest = versions[0]["id"] if versions else None
            if newest and newest != vv.get(fk):
                doc = cl.request("GET", f"/v1/files/{fk}", query={"depth": int(self.options["file_depth"])})
                ready = list(self._ready_nodes(doc.get("document") or {}))
                imgs = {}
                if ready:
                    imgs = cl.request("GET", f"/v1/images/{fk}", query={"ids": ",".join(n["id"] for n in ready), "format": "png"}).get("images") or {}
                items += [self.frame_item(fk, n, newest, imgs.get(n["id"]), doc.get("name", "")) for n in ready]
                vv[fk] = newest
        return PollResult(items, json.dumps({"comments": cc, "versions": vv}, sort_keys=True))

    def verify_webhook(self, headers, body):
        secret = self.ctx.secrets.get(self.options["webhook_passcode_secret"])
        try:
            pc = str(json.loads(body).get("passcode", ""))
        except ValueError:
            return False
        return bool(secret) and hmac.compare_digest(pc.encode(), secret.encode())

    def parse_webhook(self, body):
        d = json.loads(body)
        fk, ev = d.get("file_key"), d.get("event_type")
        if not fk:
            return []
        if ev == "FILE_COMMENT":
            text = "".join(x.get("text", "") for x in d.get("comment") or [])
            it = self.comment_item(fk, {"id": d.get("comment_id"), "message": text, "user": d.get("triggered_by") or {},
                                        "created_at": d.get("timestamp")}, d.get("file_name", ""))
            return [it] if it else []
        if ev == "DEV_MODE_STATUS_UPDATE" and d.get("status") == "READY_FOR_DEV" and d.get("node_id"):
            return [self.frame_item(fk, {"id": d["node_id"], "name": d.get("node_name")}, d.get("version_id") or d.get("timestamp"),
                                    None, d.get("file_name", ""))]
        return []


@register_sink("figma")
class FigmaSink(_FigmaBase, SinkPort):
    name = "figma"
    accepts = ("status", "report")
    options_defaults = {"file_key": ""}

    def render(self, payload):
        if payload["type"] == "status":
            it = payload["item"]; md = it.get("metadata") or {}
            if it["source"] != "figma":
                raise SinkRefused("figma status sink only writes back to Figma-originated items")
            body = {"message": f"[chief-orchestrator] status: {payload['status']}" + "".join(
                f"\n{k}: {v}" for k, v in sorted((payload.get("detail") or {}).items()) if k in ("pr", "ci", "card", "problems"))}
            if md.get("comment_id"):
                body["comment_id"] = str(md["comment_id"])
            elif md.get("node_id"):
                body["client_meta"] = {"node_id": md["node_id"], "node_offset": {"x": 0, "y": 0}}
            return {"target": md.get("file_key"), "body": body}
        from ...reports import render as R
        return {"target": self.options.get("file_key") or None, "body": {"message": R.design_status_text(payload["report"])}}

    def deliver(self, payload, rendered):
        fk = rendered["target"]
        if not fk or not re.match(r"^[A-Za-z0-9]{10,64}$", fk):
            raise SinkRefused(f"figma sink: no valid file key ({fk!r})")
        res = self._client().request("POST", f"/v1/files/{fk}/comments", body=rendered["body"])
        return {"action": "commented", "comment_id": res.get("id")}
