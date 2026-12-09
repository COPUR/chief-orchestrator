"""Jira Cloud REST v3 adapters (free tier). Source: JQL poll (POST /rest/api/3/search/jql, nextPageToken paging) and the
optional webhook receiver (HMAC-SHA256 `X-Hub-Signature: sha256=<hex>` with the webhook secret). Acceptance comes from a
Gherkin custom field, a ```gherkin / {code:gherkin} block in the description, or an attached .feature file (one small file,
size-capped). Sink: comment (ADF) and an optional configured transition. Never deletes or edits anything at the source."""
from __future__ import annotations
import base64, datetime as dt, hashlib, hmac, json, re
from .. import model as M
from ..ports import PollResult, SinkPort, SinkRefused, SourcePort, register_sink, register_source
from ... import config as C

FIELDS = ["summary", "description", "priority", "reporter", "labels", "status", "updated", "project", "attachment"]
PRIO = {"highest": "highest", "high": "high", "medium": "medium", "low": "low", "lowest": "lowest", "critical": "highest",
        "blocker": "highest", "major": "high", "minor": "low", "trivial": "lowest"}


def adf_to_text(node) -> str:
    """Atlassian Document Format to plain text; code blocks keep their language as a fenced block."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    t = node.get("type")
    if t == "text":
        return node.get("text", "")
    kids = "".join(adf_to_text(k) for k in node.get("content", []) or [])
    if t == "codeBlock":
        lang = (node.get("attrs") or {}).get("language") or ""
        return f"```{lang}\n{kids}\n```\n"
    if t in ("paragraph", "heading", "listItem"):
        return kids + "\n"
    if t == "hardBreak":
        return "\n"
    return kids


def adf_doc(text: str) -> dict:
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": l}]}
                                                     for l in text.splitlines() if l.strip()] or [{"type": "paragraph", "content": []}]}


class _JiraBase:
    def _base(self):
        o = self._jira_opts()
        if o["auth"] == "oauth":
            return f"https://api.atlassian.com/ex/jira/{o['cloud_id']}"
        return o["site"]

    def _jira_opts(self):
        return self.ctx.intake["sources"]["jira"]

    def _client(self):
        o, s = self._jira_opts(), self.ctx.secrets
        if o["auth"] == "oauth":
            hdr = {"Authorization": "Bearer " + s.require(o["token_secret"])}
        else:
            raw = f"{s.require(o['email_secret'])}:{s.require(o['token_secret'])}".encode()
            hdr = {"Authorization": "Basic " + base64.b64encode(raw).decode()}
        return self.ctx.http(self._base(), hdr)


@register_source("jira")
class JiraSource(_JiraBase, SourcePort):
    name = "jira"
    supports_poll = True
    supports_webhook = True

    def _jira_opts(self):
        return self.options

    def validate_options(self, o):
        if not (o.get("jql") or o.get("project_keys")):
            raise C.ConfigError("jira source needs jql or project_keys")

    def jql(self, cursor):
        o = self.options
        base = o["jql"] or f"project in ({', '.join(o['project_keys'])})"
        base = re.split(r"(?i)\s+order\s+by\s+", base)[0]
        if cursor:
            base = f"({base}) AND updated >= \"{cursor}\""
        return base + " ORDER BY updated ASC"

    def poll(self, cursor):
        cl, o = self._client(), self.options
        fields = FIELDS + [f for f in (o.get("acceptance_field"), o.get("kpi_field")) if f]
        items, token, newest = [], None, cursor
        for _ in range(int(o["max_pages"])):
            body = {"jql": self.jql(cursor), "fields": fields, "maxResults": int(o["max_results"])}
            if token:
                body["nextPageToken"] = token
            page = cl.request("POST", "/rest/api/3/search/jql", body=body)
            for issue in page.get("issues", []):
                items.append(self.to_item(issue, cl))
                up = (issue.get("fields") or {}).get("updated")
                if up:
                    stamp = dt.datetime.strptime(up[:19], "%Y-%m-%dT%H:%M:%S").strftime("%Y-%m-%d %H:%M")
                    newest = max(newest or stamp, stamp)
            token = page.get("nextPageToken")
            if not token or page.get("isLast", False):
                break
        return PollResult(items, newest)

    def _family(self, f):
        """An explicit label (chief:<FAMILY> / family:<FAMILY>) wins over the project's default family."""
        o = self.options
        for lab in f.get("labels") or []:
            for p in o.get("label_prefixes", []):
                if lab.lower().startswith(p):
                    return lab[len(p):].upper()
        return o.get("project_family", {}).get(((f.get("project") or {}).get("key")) or "")

    def _acceptance(self, f, desc, cl):
        af = self.options.get("acceptance_field")
        if af and f.get(af):
            v = f[af]
            text = adf_to_text(v) if isinstance(v, dict) else str(v)
            return M.extract_gherkin(text) or text
        g = M.extract_gherkin(desc)
        if g:
            return g
        for a in f.get("attachment") or []:
            if str(a.get("filename", "")).endswith(".feature") and cl is not None and int(a.get("size") or 0) <= 65536:
                raw = cl.request("GET", f"/rest/api/3/attachment/content/{int(a['id'])}", raw=True)
                return raw.decode("utf-8", "replace")
        return ""

    def to_item(self, issue, cl=None) -> M.WorkItem:
        f = issue.get("fields") or {}
        desc = adf_to_text(f.get("description"))
        kf = self.options.get("kpi_field")
        ktext = (adf_to_text(f[kf]) if isinstance(f.get(kf), dict) else str(f.get(kf) or "")) if kf else ""
        if ktext:
            kpis = M.parse_kpis(ktext) or M.parse_kpis("\n".join("KPI: " + l for l in ktext.splitlines() if l.strip()))
        else:
            kpis = M.parse_kpis(desc)
        rep = f.get("reporter") or {}
        key = issue["key"]
        return M.WorkItem(source="jira", source_id=key, title=str(f.get("summary") or "")[:200], description=desc[:20000],
                          family=self._family(f), acceptance=self._acceptance(f, desc, cl), kpis=kpis,
                          design_refs=M.figma_refs_in(desc), links=[f"{self.options['site'] or self._base()}/browse/{key}"],
                          priority=PRIO.get(str((f.get("priority") or {}).get("name", "medium")).lower(), "medium"),
                          requester={"source": "jira", "account_id": rep.get("accountId", ""), "display": rep.get("displayName", "")},
                          metadata={"issue_key": key, "project": (f.get("project") or {}).get("key"), "updated": f.get("updated"),
                                    "status": (f.get("status") or {}).get("name")})

    def verify_webhook(self, headers, body):
        secret = self.ctx.secrets.get(self.options["webhook_secret"])
        sig = {k.lower(): v for k, v in (headers or {}).items()}.get("x-hub-signature", "")
        if not secret or not sig.startswith("sha256="):
            return False
        want = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(want, sig[7:])

    def parse_webhook(self, body):
        d = json.loads(body)
        if d.get("webhookEvent") not in ("jira:issue_created", "jira:issue_updated") or not d.get("issue"):
            return []
        return [self.to_item(d["issue"], None)]


@register_sink("jira")
class JiraSink(_JiraBase, SinkPort):
    name = "jira"
    accepts = ("status", "report")
    options_defaults = {"transitions": {}, "issue_key": ""}

    def render(self, payload):
        if payload["type"] == "status":
            it = payload["item"]
            if it["source"] != "jira":
                raise SinkRefused("jira status sink only writes back to Jira-originated items")
            d = payload.get("detail") or {}
            text = f"[chief-orchestrator] status: {payload['status']}" + "".join(f"\n{k}: {d[k]}" for k in ("pr", "ci", "card", "problems") if d.get(k))
            return {"target": it["source_id"], "body": text, "transition": self.options["transitions"].get(payload["status"])}
        from ...reports import render as R
        return {"target": self.options.get("issue_key") or None, "body": R.to_text(payload["report"]), "transition": None}

    def deliver(self, payload, rendered):
        key = rendered["target"]
        if not key or not re.match(r"^[A-Z][A-Z0-9_]{1,9}-\d+$", key):
            raise SinkRefused(f"jira sink: no valid issue key ({key!r})")
        cl = self._client()
        res = cl.request("POST", f"/rest/api/3/issue/{key}/comment", body={"body": adf_doc(rendered["body"])})
        out = {"action": "commented", "comment_id": res.get("id")}
        if rendered.get("transition"):
            ts = cl.request("GET", f"/rest/api/3/issue/{key}/transitions").get("transitions", [])
            tid = next((t["id"] for t in ts if t.get("name") == rendered["transition"]), None)
            if tid:
                cl.request("POST", f"/rest/api/3/issue/{key}/transitions", body={"transition": {"id": tid}})
                out["transition"] = rendered["transition"]
            else:
                out["transition_missing"] = rendered["transition"]
        return out
