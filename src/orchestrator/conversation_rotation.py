"""Bounded chief conversations. Domain policy and ports; no Temporal or storage imports."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Protocol

DEFAULT_CONTEXT_LIMIT = 100_000
MAX_SUMMARY_CHARS = 4_000
WRITE_TOOLS = frozenset({"write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "write_to_file"})


class RotationError(RuntimeError):
    """The handoff could not be stored durably; dispatch must not discard the old conversation."""


@dataclass(frozen=True)
class ConversationState:
    context_tokens: int | None
    exists: bool


@dataclass
class Handoff:
    family: str
    old_conversation: str
    context_tokens: int
    summary: str
    delivered: bool = False
    new_conversation: str = ""
    workflow_id: str = ""
    run_id: str = ""


@dataclass(frozen=True)
class RotationPlan:
    conversation_id: str | None
    fresh: bool = False
    summary: str = ""
    old_conversation: str = ""
    context_tokens: int = 0


class ConversationPort(Protocol):
    def current(self, family: str) -> str: ...
    def retired(self, family: str) -> str: ...
    def retire(self, family: str, conversation: str) -> None: ...
    def measure(self, conversation: str) -> ConversationState: ...
    def records(self, conversation: str) -> Iterable[Mapping[str, Any]]: ...


class HandoffStore(Protocol):
    def load(self, family: str) -> Handoff | None: ...
    def save(self, handoff: Handoff) -> None: ...
    def delivered(self, family: str, new_conversation: str) -> None: ...


def decode(value: Any) -> Any:
    if isinstance(value, str):
        s = value.strip()
        if s[:1] in ('"', "[", "{"):
            try:
                return json.loads(s)
            except ValueError:
                pass
    return value


def compact(value: Any, limit: int) -> str:
    s = re.sub(r"\s+", " ", str(value or "")).strip()
    return s if len(s) <= limit else s[: max(0, limit - 1)].rstrip() + "…"


def _job_identity(content: str) -> dict[str, str]:
    head = content.split("Your isolated Git workspace is", 1)[0]
    job = {"order": "", "card": "", "repository": "", "branch": ""}
    m = re.search(r"read\s+(\S+\.md)\s+and execute it", head)
    if m:
        job["order"] = m.group(1).rsplit("/", 1)[-1]
    for field, key in (("Card", "card"), ("Repository", "repository"), ("Branch", "branch")):
        m = re.search(rf"(?m)^{field}:[ \t]*([^\r\n]+)", head)
        if m:
            job[key] = compact(m.group(1), 180)
    m = re.search(r"Your isolated Git workspace is .*?\(branch ([^)]+)\)", content)
    if m and not job["branch"]:
        job["branch"] = compact(m.group(1), 180)
    if not job["order"] and not job["card"]:
        job["order"] = compact(head.replace("<USER_REQUEST>", ""), 180)
    return job


def build_summary(
    records: Iterable[Mapping[str, Any]],
    *,
    card_key: str = "",
    previous: Handoff | None = None,
    limit: int = MAX_SUMMARY_CHARS,
) -> str:
    """Extract bounded, useful state without another model call."""
    jobs: list[dict[str, Any]] = []
    job: dict[str, Any] | None = None

    def new_job(info: dict[str, str]) -> dict[str, Any]:
        return {**info, "steps": [], "files": [], "links": [], "commands": [], "note": "", "result": ""}

    for rec in records:
        kind = rec.get("type")
        if kind == "USER_INPUT":
            job = new_job(_job_identity(str(rec.get("content") or "")))
            jobs.append(job)
            # Keep bounded memory while retaining jobs relevant to the next card.
            if len(jobs) > 30:
                drop = next(
                    (i for i, j in enumerate(jobs[:-1]) if not (card_key and _matches(j, card_key))),
                    0,
                )
                jobs.pop(drop)
            continue
        if kind not in ("PLANNER_RESPONSE", "CHECKPOINT"):
            continue
        if job is None:
            job = new_job({"order": "", "card": "", "repository": "", "branch": ""})
            jobs.append(job)
        content = rec.get("content")
        if isinstance(content, str) and content.strip():
            job["note"] = compact(content, 500)
        for tc in rec.get("tool_calls") or []:
            if not isinstance(tc, Mapping):
                continue
            name = str(tc.get("name") or "")
            args = tc.get("args") or {}
            if not isinstance(args, Mapping):
                continue
            if name in WRITE_TOOLS:
                path = str(decode(args.get("Path") or args.get("TargetFile") or args.get("path") or ""))
                m = re.search(r"/agy-workspaces/[^/]+/run-[^/]+/[^/]+/(.+)$", path)
                if m:
                    path = m.group(1)
                if path:
                    _remember(job["files"], compact(path, 140), 12)
            elif name == "update_steps":
                steps = decode(args.get("steps"))
                if isinstance(steps, list):
                    rendered = []
                    for s in steps:
                        if isinstance(s, Mapping):
                            rendered.append(f"{compact(s.get('status'), 20)}: {compact(s.get('title'), 120)}")
                    job["steps"] = rendered[:12]
            elif name == "finish":
                parts = [str(decode(args.get(k) or "")) for k in ("status", "pr_url", "summary", "blocked_reason")]
                job["result"] = compact(" | ".join(p for p in parts if p), 700)
            elif name == "run_command":
                command = str(decode(args.get("CommandLine") or ""))
                for link in re.findall(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+", command):
                    _remember(job["links"], link, 6)
                if re.search(r"\bgit\s+(?:commit|push|checkout|switch|branch)\b|\bpr\s+create\b", command):
                    branch = re.findall(r"\b(?:feat|fix|chore|docs|refactor|test)/[\w./-]+", command)
                    desc = str(decode(args.get("toolSummary") or "")) or " ".join(
                        re.findall(r"\bgit\s+(?:commit|push|checkout|switch|branch)\b|\bpr\s+create\b", command)[:3]
                    )
                    _remember(job["commands"], compact(desc + (" " + " ".join(branch[:3]) if branch else ""), 180), 5)

    matching = [j for j in reversed(jobs) if card_key and _matches(j, card_key)][:1]
    selected = list(matching)
    for j in reversed(jobs):
        if len(selected) >= 4:
            break
        if not any(j is s for s in selected):
            selected.append(j)

    header = (
        "Handoff from the previous conversation (background only; the current order takes precedence). "
        "Verify current repository state before continuing unfinished work."
    )
    blocks: list[str] = []
    for i, j in enumerate(selected):
        title = j["card"] or j["order"] or "previous work"
        lines = [f"- Previous job: {title}"]
        if j["repository"] or j["branch"]:
            lines.append(f"  Repository/branch: {j['repository']} {j['branch']}".rstrip())
        if j["result"]:
            lines.append(f"  Result: {j['result']}")
        elif j["note"]:
            lines.append(f"  Last status: {j['note']}")
        if i < 2:
            unfinished = [s for s in j["steps"] if not s.startswith("done:")]
            done = [s for s in j["steps"] if s.startswith("done:")]
            if unfinished:
                lines.append("  Remaining: " + compact("; ".join(unfinished), 550))
            if done:
                lines.append("  Completed: " + compact("; ".join(done[-6:]), 350))
            if j["files"]:
                lines.append("  Files changed: " + compact(", ".join(j["files"]), 400))
            if j["commands"]:
                lines.append("  Git actions: " + compact("; ".join(j["commands"]), 350))
        if j["links"]:
            lines.append("  Pull requests: " + ", ".join(j["links"]))
        blocks.append("\n".join(lines))

    # Preserve earlier continuity only for the same unfinished card.
    if previous and card_key and card_key.upper() in previous.summary.upper() and not matching:
        relevant = [b for b in previous.summary.split("\n- Previous job:") if card_key.upper() in b.upper()]
        if relevant:
            blocks.append("- Earlier handoff: " + compact(relevant[0], 700))

    out = header
    for block in blocks:
        remaining = limit - len(out) - 1
        if remaining < 80:
            break
        if len(block) > remaining:
            block = block[: remaining - 1].rstrip() + "…"
        out += "\n" + block
    if not blocks:
        out += "\n- No earlier job details were available; use the current order and repository history."
    return out[:limit]


def _matches(job: Mapping[str, Any], card: str) -> bool:
    normal = lambda s: re.sub(r"[^a-z0-9]+", "-", str(s).lower())
    c = normal(card).strip("-")
    if normal(job.get("card") or "").strip("-") == c:
        return True
    order = normal(job.get("order") or "").strip("-")
    return bool(c and re.search(r"(?:^|-)" + re.escape(c) + r"(?:-|$)", order))


def _remember(items: list[str], value: str, limit: int) -> None:
    if value in items:
        items.remove(value)
    items.append(value)
    del items[:-limit]


def context_of(rec: Mapping[str, Any]) -> int:
    try:
        return sum(max(0, int(rec.get(k) or 0)) for k in ("input_tokens", "cache_read_tokens", "output_tokens"))
    except (TypeError, ValueError):
        return 0


class RotationService:
    def __init__(self, conversations: ConversationPort, store: HandoffStore, *, limit: int = DEFAULT_CONTEXT_LIMIT, sanitize=None):
        if limit <= 0:
            raise ValueError("conversation context limit must be positive")
        self.conversations = conversations
        self.store = store
        self.limit = int(limit)
        self.sanitize = sanitize or (lambda s: s)

    def prepare(
        self,
        family: str,
        *,
        conversation_id: str | None = None,
        card_key: str = "",
        workflow_id: str = "",
        run_id: str = "",
    ) -> RotationPlan:
        stored = self.conversations.current(family)
        current = str(conversation_id or stored or "")
        try:
            previous = self.store.load(family)
            if previous and not previous.delivered:
                if stored and stored != previous.old_conversation:
                    self.store.delivered(family, stored)
                    previous.delivered = True
                    previous.new_conversation = stored
                elif not current or current == previous.old_conversation:
                    # Retry a handoff whose replacement conversation was never saved.
                    if stored == previous.old_conversation:
                        self.conversations.retire(family, stored)
                    return RotationPlan(None, True, previous.summary, previous.old_conversation, previous.context_tokens)

            manual = False
            if not current:
                retired = self.conversations.retired(family)
                if retired and previous is None:
                    current = retired
                    manual = True
                elif retired and previous is not None and retired != previous.old_conversation and retired == previous.new_conversation:
                    current = retired
                    manual = True
            if not current:
                return RotationPlan(None, False)

            # An explicit caller must not resume a conversation that was already rotated away.
            if previous and current == previous.old_conversation and conversation_id:
                return RotationPlan(None, True, previous.summary, previous.old_conversation, previous.context_tokens)

            state = self.conversations.measure(current)
            size = state.context_tokens
            if not manual and size is not None and size <= self.limit:
                return RotationPlan(conversation_id)
            if not manual and state.exists and size is None:
                # Existing transcript with no usage record yet: retain it.
                return RotationPlan(conversation_id)

            summary = build_summary(self.conversations.records(current), card_key=card_key, previous=previous)
            summary = str(self.sanitize(summary))[:MAX_SUMMARY_CHARS]
            handoff = Handoff(
                family=family,
                old_conversation=current,
                context_tokens=int(size or 0),
                summary=summary,
                workflow_id=workflow_id,
                run_id=run_id,
            )
            self.store.save(handoff)  # durable before the active pointer changes
            self.conversations.retire(family, current)
            return RotationPlan(None, True, summary, current, int(size or 0))
        except RotationError:
            raise
        except Exception as exc:
            raise RotationError(f"conversation rotation failed for {family}: {type(exc).__name__}: {exc}") from exc

    def complete(self, family: str, plan: RotationPlan, new_conversation: str | None) -> None:
        if plan.fresh and new_conversation and new_conversation != plan.old_conversation:
            self.store.delivered(family, str(new_conversation))
