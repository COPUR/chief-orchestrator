"""ORCH-51: Platform-agnostic sub-agent transcript sweep, 0-leak episode extraction, and economy-signals activities."""
from __future__ import annotations

import abc
import collections
import datetime as dt
import json
import os
import pathlib
import re
import sqlite3
import time

from .decision_llm import masking, rbac

_QUOTA_RE = re.compile(
    r"RESOURCE_EXHAUSTED|quota (?:exceeded|exhausted)|out of credits|insufficient credits|\b429\b",
    re.I,
)
_AUTH_RE = re.compile(r"\b40[13]\b|Bad credentials|unauthenticated|unauthorized", re.I)
_DECISION_RE = re.compile(r"DECISION NEEDED|awaiting (?:Lead|owner) decision|question for the Lead|ask the Lead", re.I)
_WAIT_RE = re.compile(r"waiting (?:for|on) (?:user |your )?(?:input|approval)|please confirm|please approve", re.I)
_CORP_HOST_RE = re.compile(r"\b[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.(?:internal|local|corp|lan)\b", re.I)

_FAMILY_KEYWORDS = (
    ("CBDC", ("CBDC", "DIGITAL DIRHAM")),
    ("LEND", ("LEND", "ELMS")),
    ("MSF", ("MSF", "MASRUF")),
    ("OPF", ("OPF",)),
    ("DEN", ("DEN",)),
    ("CON", ("CON ", "CON-", "CONSENT")),
    ("PLT", ("PLT", "ORCH", "COPUR AND EV")),
)


def family_from_title(title: str | None) -> str | None:
    up = str(title or "").upper() + " "
    for fam, keys in _FAMILY_KEYWORDS:
        if any(k in up for k in keys):
            return fam
    return None


def _parse_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    s = str(raw).strip().replace("Z", "+00:00")
    try:
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.timestamp()
    except ValueError:
        return None


def _anonymize_text(text: str) -> str:
    masked = masking.mask_text(str(text or ""))
    masked = _CORP_HOST_RE.sub("<HOST>", masked)
    return masked


def _anonymize_record(obj: dict) -> dict:
    out: dict = {}
    for k, v in obj.items():
        if isinstance(v, str):
            out[k] = _anonymize_text(v)
        elif isinstance(v, dict):
            out[k] = _anonymize_record(v)
        else:
            out[k] = v
    return out


class TranscriptSourcePort(abc.ABC):
    """OS/runtime adapter port for read-only enumeration and offset tail reading."""

    @abc.abstractmethod
    def list_conversations(self) -> list[dict]:
        ...

    @abc.abstractmethod
    def read_new_lines(self, conversation_id: str, start_offset: int, max_bytes: int, max_lines: int) -> tuple[list[tuple[int, str]], int]:
        ...


class FileTranscriptSourceAdapter(TranscriptSourcePort):
    """Read-only filesystem/SQLite adapter over Antigravity conversation summaries + logs."""

    def __init__(self, summaries_db: str | pathlib.Path, brain_dir: str | pathlib.Path) -> None:
        self._db = pathlib.Path(summaries_db)
        self._brain = pathlib.Path(brain_dir)

    def list_conversations(self) -> list[dict]:
        out: list[dict] = []
        if self._db.exists():
            con = sqlite3.connect(f"file:{self._db}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            try:
                cur = con.execute(
                    "SELECT conversation_id, parent_conversation_id, title, summary, updated_at FROM conversation_summaries"
                )
                for row in cur:
                    cid = str(row["conversation_id"])
                    tpath = self._brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
                    mtime = tpath.stat().st_mtime if tpath.exists() else None
                    out.append({
                        "conversation_id": cid,
                        "parent_conversation_id": row["parent_conversation_id"],
                        "title": str(row["title"] or ""),
                        "summary": str(row["summary"] or ""),
                        "updated_at": str(row["updated_at"] or ""),
                        "mtime": mtime,
                    })
            finally:
                con.close()
        return out

    def read_new_lines(
        self, conversation_id: str, start_offset: int, max_bytes: int, max_lines: int
    ) -> tuple[list[tuple[int, str]], int]:
        if not conversation_id or "/" in conversation_id or ".." in conversation_id:
            raise ValueError(f"unsafe conversation_id {conversation_id!r}")
        fp = self._brain / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
        if not fp.exists():
            return [], start_offset
        size = fp.stat().st_size
        pos = min(max(0, int(start_offset)), size)
        if pos >= size:
            return [], size
        rows: list[tuple[int, str]] = []
        with fp.open("rb") as fh:
            seek_pos = max(pos, size - int(max_bytes))
            fh.seek(seek_pos)
            cur_pos = seek_pos
            while len(rows) < int(max_lines):
                raw_line = fh.readline()
                if not raw_line:
                    break
                line_off = cur_pos
                cur_pos += len(raw_line)
                txt = raw_line.decode("utf-8", errors="replace").strip()
                if txt:
                    rows.append((line_off, txt))
            next_off = fh.tell()
        return rows, next_off


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _resolve_parent_chiefs(rows: list[dict]) -> dict[str, str]:
    by_id = {r["conversation_id"]: r for r in rows}
    mapping: dict[str, str] = {}
    for r in rows:
        cid = r["conversation_id"]
        pid = r.get("parent_conversation_id")
        fam = None
        if pid and pid in by_id:
            fam = family_from_title(by_id[pid].get("title"))
        if not fam:
            fam = family_from_title(r.get("title"))
        mapping[cid] = fam or "UNKNOWN"
    return mapping


def _extract_flags(rows: list[dict], *, repeated_thr: int, stall_minutes: int, now_ts: float, chief: str, open_cards: dict | None, conv: dict) -> list[str]:
    flags: set[str] = set()
    err_counts: collections.Counter[str] = collections.Counter()
    last_ts = _parse_ts(conv.get("updated_at")) or conv.get("mtime")
    for _, line in rows:
        try:
            obj = json.loads(line)
        except ValueError:
            obj = {"text": line}
        txt = " ".join(str(obj.get(k) or "") for k in ("text", "error", "decision_asked", "message"))
        if _QUOTA_RE.search(txt):
            flags.add("quota_429")
        if _AUTH_RE.search(txt):
            flags.add("auth_401_403")
        if _DECISION_RE.search(txt):
            flags.add("decision_needed")
        if _WAIT_RE.search(txt):
            flags.add("waiting_on_input")
        err_val = str(obj.get("error") or "").strip()
        if err_val:
            err_counts[err_val[:120]] += 1
        row_ts = _parse_ts(obj.get("ts"))
        if row_ts is not None and (last_ts is None or row_ts > last_ts):
            last_ts = row_ts

    if any(c >= repeated_thr for c in err_counts.values()):
        flags.add("repeated_tool_error")

    is_sub = bool(conv.get("parent_conversation_id"))
    unfinished = str(conv.get("summary") or "").lower() not in ("done", "completed", "closed")
    has_open = bool((open_cards or {}).get(chief))
    if is_sub and unfinished and has_open and last_ts is not None and (now_ts - last_ts) >= (stall_minutes * 60):
        flags.add("stall_30m")

    return sorted(flags)


def subagent_sweep_activity(
    cfg: dict,
    *,
    actor: dict | None,
    source: TranscriptSourcePort,
    now_ts: float | None = None,
    open_cards_by_chief: dict[str, list[str]] | None = None,
) -> dict:
    """Bounded, read-only incremental sub-agent transcript sweep & 0-leak episode extraction."""
    rbac.require_role(actor, "pipeline.collect")
    t0 = time.monotonic()
    sw = cfg["subagent_sweep"]
    ib = sw["io_budget"]
    state_p = pathlib.Path(sw["state_file"])
    ds_dir = pathlib.Path(sw["dataset_dir"])
    locked_eval_p = pathlib.Path(cfg["decision_llm"]["eval"]["set_file"]).resolve()
    if (ds_dir / "episodes-v1.jsonl").resolve() == locked_eval_p:
        raise ValueError("dataset output cannot target locked_eval")

    state = json.loads(state_p.read_text(encoding="utf-8")) if state_p.exists() else {"offsets": {}, "dedupe": []}
    offsets: dict[str, int] = dict(state.get("offsets") or {})
    dedupe: set[str] = set(state.get("dedupe") or [])

    convs = source.list_conversations()
    parent_map = _resolve_parent_chiefs(convs)
    now_val = float(now_ts if now_ts is not None else time.time())
    reads = 1
    new_lines_read = 0
    flags_by_conv: dict[str, list[str]] = {}
    arena_alerts: list[dict] = []
    escalations: list[dict] = []
    new_episodes: list[dict] = []
    leak_count = 0

    for conv in convs:
        cid = conv["conversation_id"]
        if reads >= int(ib["max_reads"]):
            break
        reads += 1
        lines, next_off = source.read_new_lines(
            cid, offsets.get(cid, 0), int(sw["tail_bytes"]), int(sw["max_tail_lines"])
        )
        offsets[cid] = next_off
        new_lines_read += len(lines)
        chief = parent_map.get(cid, "UNKNOWN")
        c_flags = _extract_flags(
            lines,
            repeated_thr=int(sw["repeated_error_threshold"]),
            stall_minutes=int(sw["stall_minutes"]),
            now_ts=now_val,
            chief=chief,
            open_cards=open_cards_by_chief,
            conv=conv,
        )
        if c_flags:
            flags_by_conv[cid] = c_flags
            arena_alerts.append({"conversation_id": cid, "chief": chief, "flags": c_flags})
            if any(f in ("quota_429", "auth_401_403", "decision_needed", "stall_30m") for f in c_flags):
                escalations.append({"conversation_id": cid, "chief": chief, "flags": c_flags})

        for off, raw_txt in lines:
            dkey = f"{cid}:{off}"
            if dkey in dedupe:
                continue
            try:
                obj = json.loads(raw_txt)
            except ValueError:
                continue
            if obj.get("decision_asked") or obj.get("decision_made"):
                ep = _anonymize_record({
                    "conversation_id": cid,
                    "line_offset": off,
                    "chief": chief,
                    "decision_asked": str(obj.get("decision_asked") or ""),
                    "decision_made": str(obj.get("decision_made") or ""),
                    "outcome": str(obj.get("outcome") or ""),
                })
                findings = masking.scan_text(json.dumps(ep, sort_keys=True))
                if findings:
                    leak_count += len(findings)
                    raise ValueError(f"anonymization leak scan non-zero: {len(findings)}")
                new_episodes.append(ep)
                dedupe.add(dkey)

    ds_dir.mkdir(parents=True, exist_ok=True)
    ds_file = ds_dir / "episodes-v1.jsonl"
    existing_ds = ds_file.read_text(encoding="utf-8") if ds_file.exists() else ""
    if new_episodes:
        appended = "\n".join(json.dumps(ep, sort_keys=True) for ep in new_episodes) + "\n"
        _atomic_write_text(ds_file, existing_ds + appended)
    _atomic_write_text(state_p, json.dumps({"offsets": offsets, "dedupe": sorted(dedupe)}, sort_keys=True))

    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "status": "ok",
        "conversations_scanned": len(convs),
        "new_lines_read": new_lines_read,
        "flags_by_conv": flags_by_conv,
        "parent_chief_map": parent_map,
        "arena_alerts": arena_alerts,
        "escalations": escalations,
        "episodes_added": len(new_episodes),
        "leak_count": leak_count,
        "io_usage": {"reads": reads, "writes": 2 if new_episodes else 1, "latency_ms": latency_ms},
    }


def economy_signals_activity(
    cfg: dict,
    *,
    actor: dict | None,
    source: TranscriptSourcePort,
    computer_metrics: dict | None = None,
    ci_metrics: dict | None = None,
) -> dict:
    """Compute prompt, CI, agent, and computer economy signals per chief."""
    rbac.require_role(actor, "pipeline.collect")
    sw = cfg["subagent_sweep"]
    convs = source.list_conversations()
    parent_map = _resolve_parent_chiefs(convs)

    per_chief: dict[str, dict] = {}
    for conv in convs:
        cid = conv["conversation_id"]
        chief = parent_map.get(cid, "UNKNOWN")
        slot = per_chief.setdefault(
            chief,
            {
                "prompt_economy": {"total_chars": 0, "messages": 0},
                "ci_economy": dict((ci_metrics or {}).get(chief) or {"reruns": 0, "push_churn": 0, "red_loops": 0, "actions_minutes": 0}),
                "agent_economy": {"subagents": 0, "looping_subagents": 0, "rework": 0},
            },
        )
        lines, _ = source.read_new_lines(cid, 0, int(sw["tail_bytes"]), int(sw["max_tail_lines"]))
        slot["prompt_economy"]["messages"] += len(lines)
        slot["prompt_economy"]["total_chars"] += sum(len(t) for _, t in lines)
        if conv.get("parent_conversation_id"):
            slot["agent_economy"]["subagents"] += 1
            fl = _extract_flags(lines, repeated_thr=int(sw["repeated_error_threshold"]), stall_minutes=int(sw["stall_minutes"]), now_ts=time.time(), chief=chief, open_cards=None, conv=conv)
            if "repeated_tool_error" in fl:
                slot["agent_economy"]["looping_subagents"] += 1

    cm = dict(computer_metrics or {"load1": 2.0, "swap_used_gb": 0.0, "freeable_gib": 16.0, "slot_busy": False})
    heavy_allowed = (
        float(cm.get("load1", 0.0)) <= 20.0
        and float(cm.get("swap_used_gb", 0.0)) < 10.0
        and float(cm.get("freeable_gib", 0.0)) >= 10.0
        and not bool(cm.get("slot_busy", False))
    )
    payload = {
        "per_chief": per_chief,
        "computer_economy": {**cm, "heavy_work_allowed": heavy_allowed},
    }
    _atomic_write_text(pathlib.Path(sw["economy_file"]), json.dumps(payload, sort_keys=True))
    return payload


def advise_nudge_with_economy(cfg: dict, *, chief: str, economy: dict, wants_heavy: bool = False) -> dict:
    """Decision helper consulting economy signals before sending nudges/heavy orders."""
    reasons: list[str] = []
    comp = economy.get("computer_economy") or {}
    ch = (economy.get("per_chief") or {}).get(chief) or {}
    ag = ch.get("agent_economy") or {}
    ci = ch.get("ci_economy") or {}
    looping = int(ag.get("looping_subagents", 0)) > 0
    if wants_heavy and not comp.get("heavy_work_allowed", True):
        reasons.append("computer_loaded")
    if looping:
        reasons.append("agent_looping")
    if int(ci.get("reruns", 0)) >= 3:
        reasons.append("batch_ci")

    if "computer_loaded" in reasons and "agent_looping" in reasons:
        action = "defer_and_skip_nudge"
    elif "computer_loaded" in reasons:
        action = "defer_heavy"
    elif "agent_looping" in reasons:
        action = "skip_nudge"
    else:
        action = "proceed"
    return {"chief": chief, "action": action, "reasons": reasons}
