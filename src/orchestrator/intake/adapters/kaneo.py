"""Kaneo adapters. Source: cards of configured projects in configured statuses, read either through the READ-ONLY SQL path
(via=sql, default_transaction_read_only=on) or through the Kaneo API with the orchestrator's allowlisted client (via=api,
GET of the project's cards only). Sink: status write-back as a Kaneo comment through the widened client (the owner, 9 Dec 2026
15:31) while kaneo.writes_enabled is true; otherwise refused, and in dry run only recorded."""
from __future__ import annotations
import re
from .. import model as M
from ..ports import PollResult, SinkPort, SinkRefused, SourcePort, register_sink, register_source
from ...mask import mask
from ... import config as C

SEP, RS = "\x1f", "\x1e"


def kaneo_client(c):
    from ...kaneo_assign import KaneoClient
    return KaneoClient(c)


def _q(v):
    return "'" + re.sub(r"[^A-Za-z0-9_-]", "", str(v)) + "'"


@register_source("kaneo")
class KaneoSource(SourcePort):
    name = "kaneo"
    supports_poll = True
    options_defaults = {"projects": [], "statuses": ["to-do"], "pg_container": "agent-squads-postgres-1", "poll_interval_s": 300, "via": "sql"}

    def validate_options(self, o):
        if not o["projects"]:
            raise C.ConfigError("kaneo source needs at least one project")

    def _sql(self):
        o = self.options
        return ("select t.id, t.number, t.title, t.status, coalesce(t.description,''), p.slug from task t "
                "join project p on p.id=t.project_id "
                f"where p.slug in ({','.join(_q(x) for x in o['projects'])}) and t.status in ({','.join(_q(x) for x in o['statuses'])}) "
                f"order by t.number limit {int(self.ctx.intake['poll']['max_items'])}")

    def rows(self):
        if self.options.get("via") == "api":
            kc = kaneo_client(self.ctx.config)
            out = []
            for slug in self.options["projects"]:
                for t in kc.list_tasks(slug, self.options["statuses"]):
                    out.append([t["id"], str(t["number"]), t["title"], t["status"], t["description"], t["slug"]])
            return out[:int(self.ctx.intake["poll"]["max_items"])]
        cmd = ["docker", "exec", "-i", self.options["pg_container"], "sh", "-c",
               'PGOPTIONS="-c default_transaction_read_only=on" psql -U "$POSTGRES_USER" -d kaneo -At -F "\x1f" -R "\x1e" -c "$0"', self._sql()]
        r = self.ctx.run(cmd, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"kaneo read failed: {mask(r.stderr or '')[-200:]}")
        # -R \x1e: records are \x1e-separated, so multi-line descriptions stay in one row
        return [rec.strip("\n").split(SEP) for rec in r.stdout.split(RS) if rec.strip()]

    def to_item(self, row) -> M.WorkItem:
        tid, number, title, status, desc, slug = (row + [""] * 6)[:6]
        fam = next((f for f, v in self.ctx.intake["families"].items() if str(v.get("kaneo_project", "")).lower() == slug.lower()), None)
        return M.WorkItem(source="kaneo", source_id=f"{slug}-{number}", title=title[:200], description=desc[:20000], family=fam,
                          kaneo_project=slug, acceptance=M.extract_gherkin(desc), kpis=M.parse_kpis(desc),
                          design_refs=M.figma_refs_in(desc), metadata={"card_key": f"{slug}-{number}", "task_id": tid, "status": status})

    def poll(self, cursor):
        return PollResult([self.to_item(r) for r in self.rows()], cursor)


@register_sink("kaneo")
class KaneoSink(SinkPort):
    name = "kaneo"
    accepts = ("status", "report")
    options_defaults = {"card_key": ""}

    def render(self, payload):
        if payload["type"] == "status":
            it = payload["item"]
            target = it.get("metadata", {}).get("card_key") or payload.get("card_key")
            body = f"[chief-orchestrator] {it['id']} status: {payload['status']}" + "".join(f"\n{k}: {v}" for k, v in sorted((payload.get("detail") or {}).items()))
        else:
            from ...reports import render as R
            target, body = self.options.get("card_key") or None, R.to_markdown(payload["report"])
        return {"target": target, "body": body, "operation": "comment"}

    def deliver(self, payload, rendered):
        c = self.ctx.config
        task_id = ((payload.get("item") or {}).get("metadata") or {}).get("task_id")
        if c["kaneo"].get("writes_enabled") is True and task_id:
            r = kaneo_client(c).comment(task_id, rendered["body"], dry_run=False)
            return {"action": r["result"], "card": r.get("card")}
        if c["kaneo"].get("writes_enabled") is True:
            raise SinkRefused("Kaneo write-back needs the card's task id")
        raise SinkRefused("Kaneo is assign-only for the orchestrator: commenting or creating a report card is not an allowlisted "
                          "operation (needs the owner's approval to extend feature/kaneo-assign-only)")
