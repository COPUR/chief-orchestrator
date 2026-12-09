"""Local adapters: chat and MCP sources (push-only: items arrive through the authenticated chat endpoint or MCP tools),
the store status sink (chat / MCP requesters read status from the intake store), and the report sinks that only write
local files: markdown/HTML, JSON for a dashboard, and e-mail DRAFTS (.eml files; nothing is ever sent, there is no SMTP)."""
from __future__ import annotations
import datetime as dt, email.message, email.utils, json, pathlib, re
from ..ports import PollResult, SinkPort, SinkRefused, SourcePort, register_sink, register_source
from ... import config as C


class _PushOnly(SourcePort):
    supports_poll = False

    def poll(self, cursor):
        return PollResult([], cursor)


@register_source("chat")
class ChatSource(_PushOnly):
    name = "chat"


@register_source("mcp")
class McpSource(_PushOnly):
    name = "mcp"


@register_sink("store")
class StoreStatusSink(SinkPort):
    """Status for chat/MCP requesters lives in the intake store record (they poll get_work_item_status or the GUI)."""
    name = "store"
    accepts = ("status",)
    local_only = True

    def render(self, payload):
        return {"target": payload["item"]["id"], "body": {"status": payload["status"], "detail": payload.get("detail") or {}}}

    def deliver(self, payload, rendered):
        if self.ctx.store is None:
            raise SinkRefused("store sink needs the intake store")
        self.ctx.store.update(rendered["target"], sink={"sink": self.instance, **rendered["body"]})
        return {"action": "recorded"}


def _report_name(rep, ext):
    stamp = re.sub(r"[^0-9T]", "", rep["generated_at"])[:15]
    return f"{rep['audience']}-{stamp}.{ext}"


class _FileReportSink(SinkPort):
    accepts = ("report",)
    local_only = True
    subdir = ""

    def _dir(self):
        d = pathlib.Path(C.reports(self.ctx.config)["dir"]) / self.subdir
        d.mkdir(parents=True, exist_ok=True)
        return d


@register_sink("file")
class FileReportSink(_FileReportSink):
    name = "file"
    options_defaults = {"formats": ["md", "html"]}

    def validate_options(self, o):
        if not o["formats"] or not set(o["formats"]) <= {"md", "html"}:
            raise C.ConfigError("file sink formats must be a non-empty subset of md, html")

    def render(self, payload):
        from ...reports import render as R
        rep = payload["report"]
        bodies = {"md": R.to_markdown(rep), "html": R.to_html(rep)}
        return {"target": [_report_name(rep, f) for f in self.options["formats"]], "body": bodies["md"],
                "files": {_report_name(rep, f): bodies[f] for f in self.options["formats"]}}

    def deliver(self, payload, rendered):
        d = self._dir(); out = []
        for name, body in rendered["files"].items():
            p = d / name
            p.write_text(body); out.append(str(p))
        return {"action": "written", "files": out}


@register_sink("json")
class JsonReportSink(_FileReportSink):
    name = "json"
    subdir = "json"

    def render(self, payload):
        rep = payload["report"]
        return {"target": _report_name(rep, "json"), "body": json.dumps(rep, indent=1, sort_keys=True, default=str)}

    def deliver(self, payload, rendered):
        d = self._dir()
        p = d / rendered["target"]; p.write_text(rendered["body"])
        latest = d / f"{payload['report']['audience']}-latest.json"; latest.write_text(rendered["body"])
        return {"action": "written", "files": [str(p), str(latest)]}


@register_sink("email-draft")
class EmailDraftSink(_FileReportSink):
    """Creates an RFC 5322 draft file for a human to review and send from their own mail client. Never sends."""
    name = "email-draft"
    subdir = "drafts"
    options_defaults = {"to": [], "from_name": ""}

    def validate_options(self, o):
        if not o["to"] or not all(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", a) for a in o["to"]):
            raise C.ConfigError("email-draft sink needs valid recipient addresses in `to`")

    def render(self, payload):
        from ...reports import render as R
        rep = payload["report"]
        return {"target": list(self.options["to"]), "subject": R.subject(rep), "body": R.to_text(rep), "html": R.to_html(rep)}

    def deliver(self, payload, rendered):
        m = email.message.EmailMessage()
        m["To"] = ", ".join(rendered["target"]); m["Subject"] = rendered["subject"]
        m["Date"] = email.utils.formatdate(localtime=True); m["X-Unsent"] = "1"
        if self.options.get("from_name"):
            m["From"] = self.options["from_name"]
        m.set_content(rendered["body"]); m.add_alternative(rendered["html"], subtype="html")
        p = self._dir() / _report_name(payload["report"], "eml")
        p.write_bytes(bytes(m))
        return {"action": "draft_created", "files": [str(p)], "sent": False}
