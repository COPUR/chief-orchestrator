"""Chat intake: turns a conversation into a draft WorkItem. It asks follow-up questions until title, family, a linted
Gherkin acceptance and KPIs are present, shows the draft, and submits ONLY on an explicit confirm. The refiner sits behind
an adapter: the default TemplateRefiner is deterministic and makes no external call; OllamaRefiner (local model, loopback
only) is off by default. No paid API, no Vertex/ADC, no Gemini key."""
from __future__ import annotations
import re, secrets, threading, time
from . import gherkin_lint, model as M

FIELD = re.compile(r"^\s*(title|family|description|priority|kpi|kpis|figma|design)\s*:\s*(.*)$", re.I)
GHERKIN_TEMPLATE = ("Feature: <what>\n  Scenario: <behaviour>\n    Given <context>\n    When <action>\n    Then <observable outcome>")


class TemplateRefiner:
    name = "template"

    def extract(self, draft: dict, message: str, awaiting: str | None, families) -> dict:
        d = dict(draft); text = message.strip()
        g = M.extract_gherkin(text)
        if g:
            d["acceptance"] = g
        kp = M.parse_kpis(text)
        consumed = bool(g) or bool(kp)
        for line in text.splitlines():
            m = FIELD.match(line)
            if not m:
                continue
            k, v = m.group(1).lower(), m.group(2).strip()
            consumed = True
            if k == "title":
                d["title"] = v[:200]
            elif k == "family":
                d["family"] = v.upper()
            elif k == "description":
                d["description"] = v
            elif k == "priority":
                d["priority"] = v.lower()
            elif k in ("figma", "design"):
                d.setdefault("design_refs", []).extend(r["url"] for r in M.figma_refs_in(v))
        if kp:
            d["kpis"] = [k.to_dict() for k in kp]
        if not consumed and awaiting:
            if awaiting == "title":
                d["title"] = text.splitlines()[0][:200]
            elif awaiting == "family" and text.split():
                d["family"] = text.split()[0].upper()
            elif awaiting == "kpis":
                ks = []
                for l in text.splitlines():
                    try:
                        ks.append(M.parse_kpi(l.strip(" -*")).to_dict())
                    except M.ValidationError:
                        pass
                if ks:
                    d["kpis"] = ks
        refs = [r["url"] for r in M.figma_refs_in(text)]
        if refs:
            d["design_refs"] = list(dict.fromkeys(d.get("design_refs", []) + refs))
        return d


class OllamaRefiner(TemplateRefiner):
    """Optional local-model refiner (Ollama /api/chat on a loopback URL). Falls back to the template on any failure."""
    name = "ollama"
    PROMPT = ("Extract a work item from the user's message as JSON with optional keys title, family, acceptance (Gherkin), "
              "kpis (list of {measure, op, target}). Only use what the user wrote; never invent values.")

    def __init__(self, client, model):
        self.client, self.model, self.fallbacks = client, model, 0

    def extract(self, draft, message, awaiting, families):
        d = super().extract(draft, message, awaiting, families)
        try:
            import json
            r = self.client.request("POST", "/api/chat", body={"model": self.model, "stream": False, "format": "json",
                                                               "messages": [{"role": "system", "content": self.PROMPT},
                                                                            {"role": "user", "content": message}]})
            got = json.loads((r.get("message") or {}).get("content") or "{}")
            for k in ("title", "family", "acceptance"):
                if isinstance(got.get(k), str) and got[k].strip() and not d.get(k):
                    d[k] = got[k].strip()
            if isinstance(got.get("kpis"), list) and not d.get("kpis"):
                ks = []
                for k in got["kpis"]:
                    try:
                        ks.append(M.parse_kpi(k).to_dict())
                    except M.ValidationError:
                        pass
                d["kpis"] = ks or d.get("kpis", [])
        except Exception:
            self.fallbacks += 1
        return d


def missing(draft: dict, families) -> list:
    out = []
    if not draft.get("title"):
        out.append("title")
    if (draft.get("family") or "").upper() not in families:
        out.append("family")
    if not gherkin_lint.lint(draft.get("acceptance", ""))["ok"]:
        out.append("acceptance")
    if not M.check_kpis(draft.get("kpis") or [])["ok"]:
        out.append("kpis")
    return out


def question(field, draft, families) -> str:
    if field == "title":
        return "What should this work item be called? (one line)"
    if field == "family":
        return f"Which product family is it for? One of: {', '.join(sorted(families))}."
    if field == "acceptance":
        errs = gherkin_lint.lint(draft.get("acceptance", ""))["errors"] if draft.get("acceptance") else []
        return ("Please give the Gherkin acceptance scenarios" + (f" (problems: {'; '.join(errs)})" if errs else "") +
                f", for example:\n{GHERKIN_TEMPLATE}")
    return "Which success KPIs prove it is done? One per line as `measure op target`, e.g. `coverage >= 85`."


class ChatSessions:
    def __init__(self, service, refiner=None, families=None, ttl_s=7200, max_turns=40, clock=time.time):
        self.svc, self.refiner = service, refiner or TemplateRefiner()
        self.families = families if families is not None else service.families
        self.ttl, self.max_turns, self.clock = ttl_s, max_turns, clock
        self._d, self._l = {}, threading.Lock()

    def _get(self, sid, user):
        with self._l:
            s = self._d.get(sid or "")
            if s and (s["exp"] < self.clock() or s["user"] != user):
                if s["exp"] < self.clock():
                    self._d.pop(sid, None)
                s = None
            if s is None:
                sid = secrets.token_urlsafe(18)
                s = {"id": sid, "user": user, "draft": {}, "awaiting": None, "turns": 0, "submitted": None}
                self._d[sid] = s
            s["exp"] = self.clock() + self.ttl
            return s

    def view(self, s, reply):
        miss = missing(s["draft"], self.families)
        return {"session": s["id"], "reply": reply, "draft": s["draft"], "missing": miss, "complete": not miss,
                "lint": gherkin_lint.lint(s["draft"].get("acceptance", "")) if s["draft"].get("acceptance") else None,
                "submitted": s["submitted"]}

    def turn(self, sid, user, message: str) -> dict:
        s = self._get(sid, user)
        s["turns"] += 1
        if s["turns"] > self.max_turns:
            return self.view(s, "This conversation is too long; please start a new one.")
        if not isinstance(message, str) or not message.strip() or len(message) > 20000:
            return self.view(s, "Please write a message (up to 20000 characters).")
        s["draft"] = self.refiner.extract(s["draft"], message, s["awaiting"], self.families)
        miss = missing(s["draft"], self.families)
        s["awaiting"] = miss[0] if miss else None
        reply = question(miss[0], s["draft"], self.families) if miss else \
            "The draft is complete. Review it below and press Confirm to submit it; nothing is submitted until you confirm."
        return self.view(s, reply)

    def confirm(self, sid, user, confirm, identity) -> dict:
        if confirm is not True:
            raise PermissionError("explicit confirmation required (confirm: true)")
        s = self._get(sid, user)
        miss = missing(s["draft"], self.families)
        if miss:
            return {**self.view(s, "The draft is not complete yet: " + ", ".join(miss)), "submitted": None}
        d = s["draft"]
        item = M.WorkItem(source="chat", source_id=f"chat-{s['id'][:16]}", title=d["title"], description=d.get("description", ""),
                          family=d["family"], acceptance=d["acceptance"], kpis=d["kpis"], design_refs=d.get("design_refs", []),
                          priority=d.get("priority", "medium"), requester={"source": "chat", "user": user})
        res = self.svc.submit(item, identity)
        s["submitted"] = res
        return self.view(s, f"Submitted as {res['id']} ({res['status']}).")
