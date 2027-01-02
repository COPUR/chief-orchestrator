"""Filesystem and Postgres adapters for chief conversation rotation."""
from __future__ import annotations

import json
import os
import pathlib
import re
from typing import Any, Iterator, Mapping

from .conversation_rotation import Handoff, ConversationState, RotationService, context_of


class FileConversations:
    def __init__(self, state_dir: pathlib.Path, brain_dir: pathlib.Path):
        self.state_dir = pathlib.Path(state_dir)
        self.brain_dir = pathlib.Path(brain_dir)

    def _pointer(self, family: str) -> pathlib.Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", family):
            raise ValueError("invalid family")
        return self.state_dir / f"{family}.conversation"

    def current(self, family: str) -> str:
        try:
            return self._pointer(family).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return ""

    def _backups(self, family: str) -> list[pathlib.Path]:
        p = self._pointer(family)
        if not p.parent.is_dir():
            return []
        found = []
        for kind in ("bloated-context", "stale-workspace"):
            found.extend(p.parent.glob(f"{p.name}.{kind}-*"))
        return sorted(found, key=lambda x: (x.stat().st_mtime, x.name))

    def retired(self, family: str) -> str:
        backups = self._backups(family)
        if not backups:
            return ""
        return backups[-1].read_text(encoding="utf-8").strip()

    def retire(self, family: str, conversation: str) -> None:
        p = self._pointer(family)
        if p.is_file() and p.read_text(encoding="utf-8").strip() == conversation:
            p.unlink()
    def _transcript(self, conversation: str) -> pathlib.Path | None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", conversation or ""):
            return None
        return self.brain_dir / conversation / ".system_generated" / "logs" / "transcript.jsonl"

    def measure(self, conversation: str) -> ConversationState:
        p = self._transcript(conversation)
        if p is None or not p.is_file():
            return ConversationState(None, False)
        with p.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            tail = b""
            while pos > 0:
                n = min(65536, pos)
                pos -= n
                fh.seek(pos)
                data = fh.read(n) + tail
                lines = data.split(b"\n")
                tail = lines[0]
                for line in reversed(lines[1:]):
                    size = self._size(line)
                    if size:
                        return ConversationState(size, True)
            size = self._size(tail)
            return ConversationState(size or None, True)

    @staticmethod
    def _size(line: bytes) -> int:
        try:
            rec = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            return 0
        if isinstance(rec, dict) and rec.get("type") == "PLANNER_RESPONSE":
            return context_of(rec)
        return 0

    def records(self, conversation: str) -> Iterator[Mapping[str, Any]]:
        p = self._transcript(conversation)
        if p is None or not p.is_file():
            return
        with p.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("type") in ("USER_INPUT", "PLANNER_RESPONSE", "CHECKPOINT"):
                    yield rec


class PgHandoffStore:
    def __init__(self, db: Any = None):
        if db is None:
            from .quota_governor import PgQuotaStore

            db = PgQuotaStore()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", db.schema):
            raise ValueError("invalid schema")
        self.db = db
        self.table = f"{db.schema}.chief_conversation_handoffs"

    def load(self, family: str) -> Handoff | None:
        out = self.db._psql(
            f"SELECT row_to_json(h) FROM (SELECT family, old_conversation, context_tokens, summary, "
            f"delivered, new_conversation, workflow_id, run_id FROM {self.table} WHERE family=:'family') h;",
            variables={"family": family},
        ).strip()
        if not out:
            return None
        return Handoff(**json.loads(out))

    def save(self, h: Handoff) -> None:
        self.db._psql(
            f"""INSERT INTO {self.table}
                (family, old_conversation, context_tokens, summary, delivered, new_conversation, workflow_id, run_id, updated_at)
                VALUES (:'family', :'old', :'size'::bigint, :'summary', false, '', :'wf', :'run', now())
                ON CONFLICT (family) DO UPDATE SET
                  old_conversation=excluded.old_conversation,
                  context_tokens=excluded.context_tokens,
                  summary=excluded.summary,
                  delivered=false,
                  new_conversation='',
                  workflow_id=excluded.workflow_id,
                  run_id=excluded.run_id,
                  updated_at=now();""",
            variables={
                "family": h.family,
                "old": h.old_conversation,
                "size": str(h.context_tokens),
                "summary": h.summary.replace("\x00", ""),
                "wf": h.workflow_id,
                "run": h.run_id,
            },
        )

    def delivered(self, family: str, new_conversation: str) -> None:
        self.db._psql(
            f"UPDATE {self.table} SET delivered=true, new_conversation=:'new', updated_at=now() WHERE family=:'family';",
            variables={"family": family, "new": new_conversation},
        )


def production_service(env: Mapping[str, str], options: Mapping[str, Any] | None = None, *, secret: str | None = None) -> RotationService:
    from .mask import mask

    home = pathlib.Path(env.get("HOME") or str(pathlib.Path.home()))
    root = pathlib.Path(env.get("GROK_HANDOVER") or str(home / "grok-handover"))
    opts = dict(options or {})
    limit = int(opts.get("max_context_tokens") or 100_000)

    def sanitize(text: str) -> str:
        text = mask(text)
        if secret:
            text = text.replace(secret, "***MASKED***")
        return text

    return RotationService(
        FileConversations(root / "state" / "agy-chiefs", home / ".gemini" / "antigravity-cli" / "brain"),
        PgHandoffStore(),
        limit=limit,
        sanitize=sanitize,
    )
