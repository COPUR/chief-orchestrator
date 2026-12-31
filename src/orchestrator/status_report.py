"""All-family Telegram status report: per-family metadata and telemetry.

Runs from the independent systemd timer (orchestrator-status-report.timer, every
15 minutes) through deploy/vm/status-report/report.py. Deterministic, no LLM.

Root cause of the earlier PLT-only report: the deployed report.py hard-coded one
Kaneo project id (the PLT project) and a fixed seven-family service list, and it
never read the routing ledger, debt ledger or gate ledgers.

Sources (no new runtime dependency):
- family list: config registries (feed families, BA choreography refs, Kaneo
  expected owners, intake families, repo registry chiefs and gate_a_prefixes).
- Kaneo REST: card counts per family project (active / queued).
- Temporal: the board query of each chief-<FAMILY> workflow (queue depth).
- routing ledger (Postgres agent_economics.routing_ledger): model, effort,
  thinking, tier, rationale, cost per agent run.
- dispatch state (vm_dispatch idempotency records): run outcome, duration,
  tokens, PR url.
- Postgres debt ledger: open debt per family.
- Gate A verdicts and Gate B decision ledger: gate state and PR outcomes.

Missing values render as "eksik"; nothing is invented. Output is anonymized and
split into messages under Telegram's 4096-character limit.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.request
from typing import Any, Iterable, Mapping

from . import config as _cfg

TSI = dt.timezone(dt.timedelta(hours=3))
TELEGRAM_LIMIT = 4096
MISSING = "eksik"
MAX_RUN_LINES = 8
RUNTIME_VAR = pathlib.Path("/opt/agent-host/chief-orch-runtime/var")
STATE_DIR = pathlib.Path("/var/lib/agent-host/status-report")
KANEO_ENV = "/etc/agent-host/kaneo-linux-agent-bot.env"
TELEGRAM_ENV = "/etc/agent-host/telegram.env"
KANEO_API = "http://127.0.0.1:5173/api"
DAILY_HOURS = (9, 14, 22)

ACTIVE_STATUSES = {"in-progress", "in-review", "decision-needed", "blocked"}
QUEUED_STATUSES = {"to-do", "planned", "backlog"}

_PATH_RE = re.compile(r"(?:~|/(?:home|opt|Users|etc|var|tmp|srv|root|workspace))(?:/[^\s'\",;:)]*)+")
_GENERIC_PATH_RE = re.compile(r"(?<![\w:/])(?:/[A-Za-z0-9_.-]+){2,}/?")
_PRIVATE_WORDS_RE = re.compile(r"(?i)\b(?:" + "a" + "li" + r"|[c\u00e7]" + "opur" + r")\b")
_LOCATION_RE = re.compile(r"(?i)\b(?:istanbul|ankara|dubai|t[u\u00fc]rkiye|turkey|lima)\b")
_HOSTPORT_RE = re.compile(r"\b(?:\d{1,3}(?:\.\d{1,3}){3}|[a-zA-Z0-9-]+\.[a-zA-Z]{2,}):\d{2,5}\b")
_TOKEN_RE = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")


def anonymize(text: str) -> str:
    from .mask import mask

    out = mask(str(text or ""))
    out = _TOKEN_RE.sub("[gizli]", out)
    out = _PATH_RE.sub("[yol]", out)
    out = _GENERIC_PATH_RE.sub("[yol]", out)
    out = _HOSTPORT_RE.sub("[adres]", out)
    out = _PRIVATE_WORDS_RE.sub("[gizli]", out)
    out = _LOCATION_RE.sub("[gizli]", out)
    return out


# ---------------------------------------------------------------- families

def _norm(f: Any) -> str:
    return str(f or "").strip().upper()


def registered_families(
    *,
    config: Mapping[str, Any] | None = None,
    feed_env: Mapping[str, Any] | None = None,
    ba_refs_path: str | pathlib.Path | None = None,
) -> list[str]:
    """Union of every family/prefix named in the family and feed registries, sorted."""
    fams: set[str] = set()
    c = dict(config) if config is not None else _cfg.load()
    try:
        from . import chief_feed as CF

        fams.update(_norm(f) for f in CF.resolve_active_feed_families(feed_env))
        fams.update(_norm(f) for f in CF.ARCHITECTURE_FEED_FAMILIES)
        fams.update(_norm(f) for f in CF.CHIEF_FEED_FAMILIES)
    except Exception:  # noqa: BLE001
        pass
    refs = pathlib.Path(ba_refs_path) if ba_refs_path else _cfg.ROOT / "config/ba-choreography-refs.yaml"
    try:
        import yaml

        data = yaml.safe_load(refs.read_text(encoding="utf-8")) or {}
        fams.update(_norm(k) for k in (data.get("families") or {}))
    except Exception:  # noqa: BLE001
        pass
    for meta in ((c.get("kaneo") or {}).get("expected_owners") or {}).values():
        if isinstance(meta, dict) and meta.get("project"):
            fams.add(_norm(meta["project"]))
        elif isinstance(meta, str):
            fams.add(_norm(meta))
    for fam in ((c.get("intake") or {}).get("families") or {}):
        fams.add(_norm(fam))
    for repo in c.get("repos") or []:
        if isinstance(repo, dict):
            if repo.get("chief"):
                fams.add(_norm(repo["chief"]))
            for p in repo.get("gate_a_prefixes") or []:
                fams.add(_norm(p))
    return sorted(f for f in fams if f)


def family_projects(config: Mapping[str, Any] | None = None) -> dict[str, str]:
    """Family -> Kaneo project slug, from intake families and Kaneo expected owners."""
    c = dict(config) if config is not None else _cfg.load()
    out: dict[str, str] = {}
    for meta in ((c.get("kaneo") or {}).get("expected_owners") or {}).values():
        if isinstance(meta, dict) and meta.get("project"):
            out[_norm(meta["project"])] = _norm(meta["project"])
    for fam, meta in ((c.get("intake") or {}).get("families") or {}).items():
        if isinstance(meta, dict) and meta.get("kaneo_project"):
            out[_norm(fam)] = _norm(meta["kaneo_project"])
    # Card families whose cards live on a chief's project (prefix routing).
    out.setdefault("ELMS", "ELMS")
    if "LEND" in out or "ELMS" in out:
        out.setdefault("LEND", "ELMS")
    out.setdefault("CBDC", "ELMS")
    return out


def repo_family_map(config: Mapping[str, Any] | None = None) -> dict[str, str]:
    """Repo -> card family. A repo with exactly one registered card prefix maps to it."""
    c = dict(config) if config is not None else _cfg.load()
    out: dict[str, str] = {}
    for repo in c.get("repos") or []:
        if isinstance(repo, dict) and repo.get("repo"):
            prefixes = [_norm(p) for p in repo.get("gate_a_prefixes") or [] if p]
            fam = prefixes[0] if len(prefixes) == 1 else _norm(repo.get("chief"))
            if fam:
                out[str(repo["repo"]).strip().lower()] = fam
    return out


def family_of_card(card_key: Any, families: Iterable[str]) -> str | None:
    prefix = str(card_key or "").strip().upper().partition("-")[0]
    return prefix if prefix and prefix in set(families) else None


def kaneo_card_family(project_slug: str, title: str, labels: Iterable[str], families: Iterable[str]) -> str:
    """Card family of a Kaneo task: explicit [FAM] tag or FAM- title prefix, else project rules."""
    famset = set(families)
    t = str(title or "")
    m = re.match(r"\s*([A-Z][A-Z0-9]*(?:-BA)?)-", t)
    if m and m.group(1) in famset and m.group(1) not in ("LP",):
        return m.group(1)
    tags = set(re.findall(r"\[([A-Z][A-Z0-9-]*)\]", t.upper()))
    slug = _norm(project_slug)
    if slug == "ELMS":
        labs = {str(x).lower() for x in labels or []}
        if "CBDC" in tags or "CBDC" in t.upper() or any("enterprise-loan-management-system" in x for x in labs):
            return "CBDC" if "CBDC" in famset else slug
        if "LP" in tags or t.upper().startswith("LP-") or "LOANPAYMENT" in t.upper():
            return "LP" if "LP" in famset else slug
        return "ELMS" if "ELMS" in famset else "LEND"
    return slug


# ---------------------------------------------------------------- helpers

def parse_ts(raw: Any) -> dt.datetime | None:
    if raw is None:
        return None
    if isinstance(raw, dt.datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=dt.timezone.utc)
    s = str(raw).strip()
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def _v(x: Any) -> str:
    if x is None:
        return MISSING
    s = str(x).strip()
    return s if s and s.lower() not in ("none", "null", "unknown", "bilinmiyor", "?") else MISSING


def rationale_code(rationale: Any) -> str:
    s = str(rationale or "").strip()
    if not s:
        return MISSING
    return "R" + hashlib.sha256(s.encode("utf-8")).hexdigest()[:6]


def _fmt_dur(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return MISSING
    m, s = divmod(int(seconds), 60)
    if m >= 60:
        h, m = divmod(m, 60)
        return f"{h}sa{m:02d}dk"
    return f"{m}dk{s:02d}s" if m else f"{s}s"


def _fmt_time(ts: dt.datetime | None) -> str:
    return ts.astimezone(TSI).strftime("%d.%m %H:%M") if ts else MISSING


def _num(x: Any) -> float | None:
    try:
        return None if x is None or x == "" else float(x)
    except (TypeError, ValueError):
        return None


def _count(x: Any) -> int | None:
    if isinstance(x, list):
        return len(x)
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return int(x)
    return None


# ---------------------------------------------------------------- snapshot

def build_snapshot(
    *,
    families: list[str],
    boards: Mapping[str, Any],
    ledger_rows: list[Mapping[str, Any]] | None,
    dispatch_records: list[Mapping[str, Any]] | None,
    kaneo_counts: Mapping[str, Mapping[str, Any]] | None,
    open_debt: Mapping[str, int] | None,
    gate_a_verdicts: Mapping[str, Any] | None,
    gate_b_records: list[Mapping[str, Any]] | None,
    running_cards: Iterable[str] | None = None,
    repo_family: Mapping[str, str] | None = None,
    debt_rows: list[Mapping[str, Any]] | None = None,
    window_start: dt.datetime,
    now: dt.datetime,
    sources_missing: Iterable[str] = (),
    feed_facts: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pure aggregation of all sources into a per-family snapshot."""
    fams = [_norm(f) for f in families]
    famset = set(fams)
    repo_family = {k.lower(): _norm(v) for k, v in (repo_family or {}).items()}
    per: dict[str, dict[str, Any]] = {}
    for f in fams:
        per[f] = {
            "family": f, "active": None, "queued": None, "queue_depth": None, "board_state": "yok",
            "runs": [], "held_rows": [], "gate_a": None, "gate_b": None,
            "durations": [], "tokens": None, "cost": None,
            "open_debt": None, "prs_opened": set(), "prs_merged": set(), "prs_blocked": set(),
            "ci": {}, "errors": 0, "timeouts": 0, "last_activity": None, "running_now": [],
        }

    def fam_for(card: Any, fallback: Any = None) -> str | None:
        fb = _norm(fallback)
        # Architecture feeds (PLT-BA, BDAT-BA) work on PLT-prefixed cards: keep them apart.
        if fb.endswith("-BA") and fb in famset:
            return fb
        f = family_of_card(card, famset)
        # CBDC cards are stored on the shared ELMS board; trust the recorded CBDC family.
        if fb == "CBDC" and fb in famset and f == "ELMS":
            return fb
        if f:
            return f
        if fb == "LEND" and "ELMS" in famset and str(card or "").upper().startswith("ELMS-"):
            return "ELMS"
        return fb if fb in famset else None

    def touch(f: str | None, ts: dt.datetime | None) -> None:
        if f in per and ts and (per[f]["last_activity"] is None or ts > per[f]["last_activity"]):
            per[f]["last_activity"] = ts

    # Temporal boards: queue depth
    for f in fams:
        if f not in boards:
            continue
        b = boards.get(f)
        if not isinstance(b, dict):
            per[f]["board_state"] = "okunamadı"
            continue
        per[f]["board_state"] = "ok"
        per[f]["queue_depth"] = _count(b.get("queued"))
        running = b.get("running")
        if isinstance(running, list):
            for c in running:
                key = c.get("card_key") if isinstance(c, dict) else c
                cf = fam_for(key, f)
                if cf:
                    per[cf]["running_now"].append(str(key))

    for card in running_cards or []:
        cf = fam_for(card)
        if cf and str(card).upper() not in [x.upper() for x in per[cf]["running_now"]]:
            per[cf]["running_now"].append(str(card).upper())

    # Kaneo card counts
    if kaneo_counts is not None:
        for f in fams:
            kc = kaneo_counts.get(f)
            if kc is not None:
                per[f]["active"] = int(kc.get("active", 0))
                per[f]["queued"] = int(kc.get("queued", 0))

    # Feed facts: schedule presence, approved/Gate A/held orders, unconverted Kaneo cards
    for f in fams:
        ff = (feed_facts or {}).get(f) or {}
        for k in ("approved_waiting", "gate_a_pending", "held_orders", "feed_schedule"):
            if k in ff:
                per[f][k] = ff[k]
        kc = (kaneo_counts or {}).get(f) if kaneo_counts is not None else None
        if kc is not None and "ordered_cards" in ff:
            ordered = set(ff.get("ordered_cards") or set())
            per[f]["unconverted_cards"] = sum(1 for k in (kc.get("queued_keys") or []) if k.upper() not in ordered)
            dispatched = set(ff.get("dispatched_cards") or set())
            per[f]["done_still_queued"] = sorted(
                k.upper() for k in (kc.get("queued_keys") or []) if k.upper() in dispatched
            )

    # Dispatch outcomes by attempt key
    disp_by_attempt: dict[str, Mapping[str, Any]] = {}
    if dispatch_records is not None:
        for d in dispatch_records:
            if d.get("idempotent_replay"):
                continue
            ak = str(d.get("attempt_key") or "")
            if ak:
                disp_by_attempt[ak] = d
            ts = parse_ts(d.get("timestamp_tsi") or d.get("timestamp"))
            f = fam_for(d.get("card_key"), d.get("family"))
            touch(f, ts)
            if f and ts and ts >= window_start:
                st = str(d.get("status") or "").lower()
                if st == "timeout":
                    per[f]["timeouts"] += 1
                elif st in ("failed", "error", "agent_blocked"):
                    per[f]["errors"] += 1
                pr = d.get("pr_url") or ((d.get("result") or {}).get("structured_output") or {}).get("pr_url")
                m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", str(pr or ""))
                if m:
                    per[f]["prs_opened"].add(f"{m.group(1)}#{m.group(2)}")

    waited_cards: set[str] = set()
    try:
        from . import quota_budget as _qb_held
        _store = _qb_held.PgBudgetStore()
        waited_cards = set(_store.waiting_cards(window_minutes=24 * 60)) | set(_store.pace_waiting_cards(window_minutes=24 * 60))
        waited_cards |= _recent_pace_wait_cards()
    except Exception:  # noqa: BLE001
        waited_cards = set()

    # Routing ledger: one line per agent run
    if ledger_rows is not None:
        rows = []
        for row in ledger_rows:
            ts = parse_ts(row.get("dispatched_at") or row.get("recorded_at"))
            f = fam_for(row.get("card_key"), row.get("family"))
            if not f:
                continue
            touch(f, ts)
            if ts is None or ts < window_start:
                continue
            rows.append((ts, f, row))
        rows.sort(key=lambda x: x[0])
        for ts, f, row in rows:
            d = disp_by_attempt.get(str(row.get("attempt_key") or ""))
            res = (d or {}).get("result") or {}
            dur = _run_duration(d, res, ts)
            usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
            tokens = row.get("tokens")
            if tokens is None and usage.get("total_tokens") is not None:
                tokens = usage.get("total_tokens")
            refused = str(row.get("event") or "") == "routing_refused"
            status = "reddedildi" if refused else (_v((d or {}).get("status")) if d else "sonuç kaydı yok")
            err = str(res.get("error") or "")
            reason = ""
            if err:
                if "invalid model selection" in err:
                    reason = "geçersiz model seçimi"
                elif "conversation" in err and "not found" in err:
                    reason = "konuşma bulunamadı"
                elif "timeout" in err.lower():
                    reason = "zaman aşımı"
                else:
                    reason = re.sub(r"\s+", " ", err)[:40]
            rd = (d or {}).get("routing_decision") if isinstance((d or {}).get("routing_decision"), dict) else {}
            settings = []
            if rd.get("temperature") is not None:
                settings.append(f"temp {rd['temperature']}")
            if rd.get("max_output_tokens") is not None:
                settings.append(f"max_out {rd['max_output_tokens']}")
            run = {
                "card": _v(row.get("card_key")),
                "agent": _v(row.get("role")),
                "tier": _v(row.get("capability_tier") or row.get("tier")),
                "model": _v(row.get("resolved_model") or row.get("model")),
                "effort": _v(row.get("effort")),
                "thinking": _v(row.get("thinking_mode")),
                "thinking_budget": row.get("thinking_budget"),
                "settings": " ".join(settings),
                "rationale": rationale_code(row.get("rationale")),
                "status": status,
                "reason": reason,
                "duration_s": dur,
                "tokens": tokens,
                "cost": _num(row.get("estimated_cost")),
                "at": ts,
            }
            card_u = str(row.get("card_key") or "").strip().upper()
            running_cards = {str(c).split(":", 1)[0].strip().upper() for c in per[f]["running_now"]}
            if (d is None and not refused and dispatch_records is not None and card_u not in running_cards
                    and card_u in waited_cards):
                # Routing was recorded but no agent started (quota/pace wait, hold): not a run.
                per[f].setdefault("held_rows", []).append(run)
                continue
            per[f]["runs"].append(run)
            if dur is not None:
                per[f]["durations"].append(dur)
            if tokens is not None:
                per[f]["tokens"] = (per[f]["tokens"] or 0) + int(tokens)
            if run["cost"] is not None:
                per[f]["cost"] = (per[f]["cost"] or 0.0) + run["cost"]
            if refused:
                per[f]["errors"] += 1

    if debt_rows is not None:
        open_debt = {f: 0 for f in fams}
        seen_ids: set[str] = set()
        for r in debt_rows:
            did = str(r.get("debt_id") or "")
            if did and did in seen_ids:
                continue
            seen_ids.add(did)
            rf = _norm(r.get("family"))
            repo_l = str(r.get("repo") or "").lower()
            repo_f = repo_family.get(repo_l)
            card_f = family_of_card(r.get("card_key"), famset)
            if rf.endswith("-BA") and rf in famset:
                tgt = rf
            elif repo_f and repo_f != rf and repo_f in famset and not card_f:
                tgt = repo_f  # e.g. SmartDock / XBF repos recorded under their chief
            elif rf == "LEND" and (card_f == "ELMS" or "enhanced-loan-management" in repo_l):
                tgt = "ELMS" if "ELMS" in famset else rf
            elif rf == "LEND" and "loanpayment" in repo_l:
                tgt = "LP" if "LP" in famset else rf
            else:
                tgt = card_f or rf
            if tgt in open_debt:
                open_debt[tgt] += 1
    if open_debt is not None:
        for f in fams:
            per[f]["open_debt"] = int(open_debt.get(f, 0))

    if gate_a_verdicts is not None:
        for f in fams:
            per[f]["gate_a"] = {"negative": 0, "last": None, "statuses": {}}
        for rec in gate_a_verdicts.values():
            if not isinstance(rec, dict):
                continue
            f = fam_for(rec.get("card_key"), rec.get("family"))
            if f:
                ga = per[f]["gate_a"]
                ga["negative"] += 1
                s = str(rec.get("status") or "?")
                ga["statuses"][s] = ga["statuses"].get(s, 0) + 1
                ts = parse_ts(rec.get("recorded_at"))
                if ts and (ga["last"] is None or ts > ga["last"]):
                    ga["last"] = ts

    if gate_b_records is not None:
        for f in fams:
            per[f]["gate_b"] = {"merged": 0, "debt": 0, "blocked": 0, "held": 0, "other": 0, "last": None}
        latest: dict[str, tuple[dt.datetime | None, Mapping[str, Any]]] = {}
        for rec in gate_b_records:
            repo = str(rec.get("repo") or "")
            pr = rec.get("pr_number")
            if not repo or pr in (None, ""):
                continue
            ref = f"{repo}#{pr}"
            ts = parse_ts(rec.get("timestamp_utc"))
            f = family_of_card(rec.get("card_key"), famset) or repo_family.get(repo.lower())
            if f not in famset:
                f = None
            prev = latest.get(ref)
            if prev is None or (ts and (prev[0] is None or ts >= prev[0])):
                latest[ref] = (ts, rec)
            if f and ts and ts >= window_start and str(rec.get("status") or "").lower() == "merged":
                per[f]["prs_merged"].add(ref)
            touch(f, ts)
        for ref, (ts, rec) in latest.items():
            repo = ref.rsplit("#", 1)[0]
            f = family_of_card(rec.get("card_key"), famset) or repo_family.get(repo.lower())
            if f not in famset:
                continue
            st = str(rec.get("status") or "").lower()
            gb = per[f]["gate_b"]
            key = {"merged": "merged", "debt_recorded": "debt", "not_mergeable_skipped": "blocked",
                   "blocked": "blocked", "held": "held"}.get(st, "other")
            gb[key] += 1
            if ts and (gb["last"] is None or ts > gb["last"]):
                gb["last"] = ts
            if st == "merged":
                continue
            per[f]["prs_opened"].add(ref)
            if key in ("blocked", "held"):
                per[f]["prs_blocked"].add(ref)
            gates = rec.get("gates") if isinstance(rec.get("gates"), dict) else {}
            reasons = [str(x) for x in (rec.get("reasons") or [])]
            if gates.get("ci_green") is True:
                ci = "yeşil"
            elif "ci_failed" in reasons:
                ci = "kırmızı"
            elif "ci_pending" in reasons:
                ci = "bekliyor"
            elif gates.get("ci_green") is False:
                ci = "yeşil değil"
            else:
                ci = MISSING
            per[f]["ci"][ref] = ci

    for f in fams:
        p = per[f]
        for k in ("prs_opened", "prs_merged", "prs_blocked"):
            p[k] = sorted(p[k])
    return {
        "families": [per[f] for f in fams],
        "window_start": window_start,
        "now": now,
        "ledger_available": ledger_rows is not None,
        "sources_missing": sorted(set(sources_missing)),
    }


# ---------------------------------------------------------------- render

def _n(x: Any) -> str:
    return MISSING if x is None else str(x)


def _is_quiet(p: Mapping[str, Any]) -> bool:
    return not p["runs"] and not p["running_now"] and not p["prs_merged"] and not p["errors"] and not p["timeouts"]


def _quota_waiting_family(family: str) -> bool:
    try:
        from . import quota_budget as _qb
        return bool(_qb.PgBudgetStore().waiting_cards(family=str(family or ""), window_minutes=90))
    except Exception:
        return False


def collect_feed_facts(families: list[str], schedules: set[str] | None) -> dict[str, dict[str, Any]]:
    """Per family: feed schedule presence, approved orders waiting, Gate A drafts, held orders, unconverted cards."""
    import hashlib

    out: dict[str, dict[str, Any]] = {f: {} for f in families}
    try:
        env_cfg = _cfg.chief_feed_env()
        od = pathlib.Path(env_cfg["orders_dir"])
        ap = pathlib.Path(env_cfg["approvals_path"])
    except Exception:  # noqa: BLE001
        return out
    approvals: dict[str, Any] = {}
    try:
        approvals = json.loads(ap.read_text(encoding="utf-8")) if ap.is_file() else {}
    except Exception:  # noqa: BLE001
        approvals = {}
    approved_shas = {str(v.get("order_sha256", "")).lower() for v in approvals.values() if isinstance(v, dict)}
    ledger_seen: set[str] = set()
    try:
        from . import chief_feed as CF

        ledger_seen = set(CF.DurableFeedLedger(env_cfg["ledger_path"]).seen_card_keys())
    except Exception:  # noqa: BLE001
        ledger_seen = set()
    idem_cards: set[str] = set()
    try:
        d = _read_json(RUNTIME_VAR / "vm_dispatch" / "idempotency.json")
        vals = d.values() if isinstance(d, dict) else d
        for v in vals or []:
            if isinstance(v, dict) and v.get("card_key"):
                idem_cards.add(str(v["card_key"]).upper())
        if isinstance(d, dict):
            for k in d:
                idem_cards.add(str(k).split(":", 1)[0].upper())
    except Exception:  # noqa: BLE001
        pass
    famset = set(families)
    ordered_cards: set[str] = set()
    stats = {f: {"approved_waiting": 0, "gate_a_pending": 0, "held_orders": 0} for f in families}
    if od.is_dir():
        for f in od.rglob("*.md"):
            try:
                raw = f.read_bytes()
            except OSError:
                continue
            t = raw.decode("utf-8", errors="replace")
            cm = re.search(r"(?im)^\s*Card:\s*([A-Za-z][A-Za-z0-9]*-\d+)", t)
            if not cm:
                continue
            card = cm.group(1).upper()
            ordered_cards.add(card)
            if f.parent != od or f.name.endswith(".card.md") or f.name.startswith("._"):
                continue
            fm = re.search(r"(?im)^Family:\s*(\S+)", t)
            prefix = card.partition("-")[0]
            fam = prefix if prefix in famset else _norm(fm.group(1) if fm else prefix)
            if prefix == "ELMS" and fm and _norm(fm.group(1)) == "CBDC" and "CBDC" in famset:
                fam = "CBDC"
            if fam not in stats:
                continue
            sha = hashlib.sha256(raw).hexdigest().lower()
            if sha not in approved_shas:
                stats[fam]["gate_a_pending"] += 1
                continue
            if card in ledger_seen or card in idem_cards:
                continue
            from . import chief_feed as CF

            try:
                held = CF._order_text_is_held(t, tuple(env_cfg["order_hold_prefixes"])) or CF._approval_record_is_held(
                    approvals, card_key=card, sha=sha, phrases=tuple(env_cfg["approval_hold_phrases"])
                )
            except Exception:  # noqa: BLE001
                held = False
            if held:
                stats[fam]["held_orders"] += 1
            else:
                stats[fam]["approved_waiting"] += 1
    for f in families:
        out[f].update(stats[f])
        out[f]["ordered_cards"] = ordered_cards
        out[f]["dispatched_cards"] = ledger_seen | idem_cards
        if schedules is not None:
            out[f]["feed_schedule"] = f"chief-feed-{f.lower()}" in schedules
    return out


def _run_duration(d: Mapping[str, Any] | None, res: Mapping[str, Any], started: dt.datetime | None) -> float | None:
    """Wall-clock duration of one agent run.

    agy's duration_seconds is the age of the (family-reused) conversation, not the run, so a run that
    took minutes can show hours. Prefer dispatch start -> result file modification time.
    """
    reported = _num(res.get("duration_seconds"))
    wall: float | None = None
    path = str((d or {}).get("result_path") or "")
    if path and started is not None:
        try:
            end = dt.datetime.fromtimestamp(pathlib.Path(path).stat().st_mtime, tz=dt.timezone.utc)
            st = started if started.tzinfo else started.replace(tzinfo=dt.timezone.utc)
            delta = (end - st).total_seconds()
            if 0 < delta <= 6 * 3600:
                wall = delta
        except OSError:
            wall = None
    if wall is not None:
        if reported is None or reported > wall + 60:
            return wall
        return reported
    if reported is not None and reported > 6 * 3600:
        return None
    return reported


def _idle(p: Mapping[str, Any]) -> str:
    if p["running_now"]:
        return "hayır"
    if p["runs"]:
        return "hayır"
    if p["queue_depth"]:
        return "hayır"
    reasons: list[str] = []
    if p.get("feed_schedule") is False:
        reasons.append("besleme zamanlaması yok")
    if p.get("feed_reason"):
        reasons.append(str(p["feed_reason"]))
    approved = p.get("approved_waiting")
    gate_a = p.get("gate_a_pending")
    held = p.get("held_orders")
    queued = p.get("queued")
    unconverted = p.get("unconverted_cards")
    if approved:
        if _quota_waiting_family(str(p.get("family") or "")):
            reasons.append(f"kota bekliyor ({approved} onaylı sipariş)")
        else:
            reasons.append(f"{approved} onaylı sipariş dispatch bekliyor")
    elif _quota_waiting_family(str(p.get("family") or "")):
        reasons.append("kota bekliyor")
    if gate_a:
        reasons.append(f"Gate A bekliyor ({gate_a} sipariş)")
    if held:
        reasons.append(f"engelli ({held} sipariş)")
    done_queued = p.get("done_still_queued") or []
    if done_queued:
        reasons.append(f"iş çalıştı, Kaneo durumu güncellenmedi ({', '.join(done_queued[:4])})")
    if unconverted:
        reasons.append(f"kart var, sipariş yok ({unconverted})")
    elif unconverted is None and queued and not done_queued:
        reasons.append(f"kart var, sipariş yok ({queued})")
    if reasons:
        return "evet (" + "; ".join(reasons) + ")"
    if p["queue_depth"] is None and p["board_state"] not in ("yok",):
        return MISSING
    if queued is None and "queued" in p and p.get("family") not in ("PLT-BA", "BDAT-BA"):
        return MISSING
    return "evet (kuyruk boş)"


def render_family(p: Mapping[str, Any], now: dt.datetime) -> list[str]:
    f = p["family"]
    last = p["last_activity"]
    idle_s = _idle(p)
    if _is_quiet(p):
        return [f"{f}: sessiz | kart aktif {_n(p['active'])} kuyruk {_n(p['queued'])} | borç {_n(p['open_debt'])}"
                f" | son {_fmt_time(last)} | boşta {idle_s}"]
    lines = [f"== {f} =="]
    run_now = f" | şu an çalışan: {', '.join(p['running_now'][:4])}" if p["running_now"] else ""
    qd = "şef kuyruğu yok" if p["board_state"] == "yok" else _n(p["queue_depth"])
    lines.append(f"kart: aktif {_n(p['active'])} | kuyruk {_n(p['queued'])} | kuyruk derinliği {qd}{run_now}")
    ga, gb = p["gate_a"], p["gate_b"]
    ga_s = MISSING if ga is None else (f"olumsuz {ga['negative']}" + (f" (son {_fmt_time(ga['last'])})" if ga["last"] else ""))
    gb_s = MISSING if gb is None else (f"merge {gb['merged']} borçlu {gb['debt']} engelli {gb['blocked']} bekletilen {gb['held']}"
                                       + (f" (son {_fmt_time(gb['last'])})" if gb["last"] else ""))
    lines.append(f"GateA: {ga_s} | GateB: {gb_s}")
    if p["runs"]:
        lines.append(f"ajan çalışması: {len(p['runs'])}")
        for r in p["runs"][:MAX_RUN_LINES]:
            tb = r["thinking_budget"] if r["thinking_budget"] is not None else MISSING
            extra = []
            if r["tokens"] is not None:
                extra.append(f"tok {r['tokens']}")
            if r["cost"] is not None:
                extra.append(f"maliyet {r['cost']:.3f}")
            if r["settings"]:
                extra.append(r["settings"])
            lines.append(
                f" • {r['card']} {r['agent']} | {r['tier']} | {r['model']} | efor {r['effort']} | "
                f"think {r['thinking']}:{tb} | {r['rationale']} | {_fmt_dur(r['duration_s'])} | {r['status']}" + (f" ({r['reason']})" if r.get("reason") else "")
                + (" | " + " | ".join(extra) if extra else "")
            )
        if len(p["runs"]) > MAX_RUN_LINES:
            lines.append(f" • … +{len(p['runs']) - MAX_RUN_LINES} çalışma")
    else:
        lines.append("ajan çalışması: 0" if p.get("_ledger_available", True) else f"ajan çalışması: {MISSING} (ledger)")
    held_rows = p.get("held_rows") or []
    if held_rows:
        held_s = ", ".join(f"{h['card']} {h['tier']}" for h in held_rows[:6])
        lines.append(f"başlatılmayan/bekletilen yönlendirme: {len(held_rows)} ({held_s})")
    durs = p["durations"]
    dur_s = f"ort {_fmt_dur(sum(durs) / len(durs))}, maks {_fmt_dur(max(durs))}" if durs else MISSING
    cost = MISSING if p["cost"] is None else f"{p['cost']:.3f}"
    lines.append(f"süre: {dur_s} | tok toplam: {_n(p['tokens'])} | maliyet: {cost} | açık borç: {_n(p['open_debt'])}")
    ci = p["ci"]
    ci_s = ", ".join(f"{k.rsplit('/', 1)[-1]} {v}" for k, v in sorted(ci.items())[:5]) or "-"
    if len(ci) > 5:
        ci_s += f", +{len(ci) - 5}"
    lines.append(f"PR (Gate B): izlenen {len(p['prs_opened'])} | pencerede merge {len(p['prs_merged'])} | engelli {len(p['prs_blocked'])} | CI: {ci_s}")
    lines.append(f"hata {p['errors']} | zaman aşımı {p['timeouts']} | son etkinlik {_fmt_time(last)} | boşta {idle_s}")
    return lines



def watchdog_kills(window_start: dt.datetime, now: dt.datetime, path: pathlib.Path | None = None) -> list[dict[str, Any]]:
    """Session-watchdog kills inside the report window (var/session_watchdog/kills.jsonl)."""
    p = path or (pathlib.Path(__file__).resolve().parents[2] / "var" / "session_watchdog" / "kills.jsonl")
    out: list[dict[str, Any]] = []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        ts = parse_ts(rec.get("ts"))
        if ts is not None and window_start <= ts <= now:
            out.append(rec)
    return out


def watchdog_kill_lines(kills: list[Mapping[str, Any]]) -> list[str]:
    if not kills:
        return []
    lines = [f"Oturum bekçisi sonlandırma: {len(kills)}"]
    for k in kills[:10]:
        lines.append(
            f" • {k.get('card_key') or k.get('family')} | {k.get('tier') or '?'} | {k.get('model') or '?'} | "
            f"tok {k.get('tokens') if k.get('tokens') is not None else '?'} | neden {k.get('reason') or '?'}"
            + (f" | {k.get('follow_up')}" if k.get("follow_up") else "")
        )
    return lines


def render_report(snapshot: Mapping[str, Any], *, kind: str = "15dk", header_lines: Iterable[str] = ()) -> list[str]:
    now = snapshot["now"]
    ws = snapshot["window_start"]
    fams = snapshot["families"]
    title = {"15dk": "Durum raporu (15 dk)", "daily": "Günlük özet"}.get(kind, "Durum raporu")
    head = [f"{title} | {now.astimezone(TSI).strftime('%d.%m.%Y %H:%M')} TSİ | pencere "
            f"{ws.astimezone(TSI).strftime('%H:%M')}–{now.astimezone(TSI).strftime('%H:%M')}",
            f"Aileler: {len(fams)} ({', '.join(p['family'] for p in fams)})"]
    head.extend(header_lines)
    paused = snapshot.get("paused_feeds")
    if paused:
        head.append(f"Beslemeler duraklatıldı (dağıtım/drain): {len(paused)} ({', '.join(paused)})")
    if snapshot.get("sources_missing"):
        head.append("Kaynak eksik: " + ", ".join(snapshot["sources_missing"]))
    head.extend(watchdog_kill_lines(list(snapshot.get("watchdog_kills") or [])))

    combos: dict[tuple[str, str], int] = {}
    total_runs = 0
    for p in fams:
        for r in p["runs"]:
            total_runs += 1
            k = (r["model"], r["effort"])
            combos[k] = combos.get(k, 0) + 1
    if snapshot.get("ledger_available", True):
        combo_s = ", ".join(f"{m}/{e}: {n}" for (m, e), n in sorted(combos.items())) or "yok"
        head.append(f"Pencerede ajan çalışması: {total_runs} | model/efor: {combo_s}")
    else:
        head.append(f"Pencerede ajan çalışması: {MISSING} (ledger okunamadı)")

    blocks: list[list[str]] = []
    quiet: list[str] = []
    for p in fams:
        p = dict(p)
        p["_ledger_available"] = snapshot.get("ledger_available", True)
        if _is_quiet(p):
            quiet.extend(render_family(p, now))
        else:
            blocks.append(render_family(p, now))
    lines = list(head)
    for b in blocks:
        lines.append("")
        lines.extend(b)
    if quiet:
        lines.append("")
        lines.append("== sessiz aileler ==")
        lines.extend(quiet)
    return split_messages([anonymize(x) for x in lines])


def split_messages(lines: list[str], limit: int = TELEGRAM_LIMIT - 32) -> list[str]:
    parts: list[str] = []
    cur = ""
    for ln in lines:
        while len(ln) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(ln[:limit])
            ln = ln[limit:]
        cand = ln if not cur else cur + "\n" + ln
        if len(cand) > limit:
            parts.append(cur)
            cur = ln
        else:
            cur = cand
    if cur:
        parts.append(cur)
    if len(parts) > 1:
        parts = [f"({i + 1}/{len(parts)})\n{p}" for i, p in enumerate(parts)]
    return parts


# ---------------------------------------------------------------- collection (live sources)

def _read_json(path: pathlib.Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _kaneo_key() -> str:
    try:
        txt = subprocess.run(["sudo", "-n", "cat", KANEO_ENV], capture_output=True, text=True, timeout=5).stdout
    except Exception:  # noqa: BLE001
        return ""
    for line in txt.splitlines():
        if line.strip().startswith("KANEO_API_KEY="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _kget(path: str, key: str) -> Any:
    req = urllib.request.Request(KANEO_API + path, headers={"x-api-key": key})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


def collect_kaneo(families: list[str], config: Mapping[str, Any]) -> dict[str, dict[str, int]] | None:
    key = _kaneo_key()
    if not key:
        return None
    slug_to_id: dict[str, str] = {}
    for pid, meta in ((config.get("kaneo") or {}).get("expected_owners") or {}).items():
        slug = meta.get("project") if isinstance(meta, dict) else meta
        if slug:
            slug_to_id.setdefault(_norm(slug), pid)
    try:
        for ws in _kget("/workspace", key) or []:
            for pr in _kget(f"/project?workspaceId={ws['id']}", key) or []:
                slug_to_id.setdefault(_norm(pr.get("slug")), pr.get("id"))
    except Exception:  # noqa: BLE001
        pass
    fam_proj = family_projects(config)
    tasks_by_project: dict[str, list[dict]] = {}

    def tasks(pid: str) -> list[dict]:
        if pid in tasks_by_project:
            return tasks_by_project[pid]
        out: dict[str, dict] = {}
        page = 1
        while True:
            d = _kget(f"/task/tasks/{pid}?page={page}&limit=100", key)
            dd = d.get("data") or {}
            for c in dd.get("columns") or []:
                for t in c.get("tasks") or []:
                    out[t["id"]] = t
            for k in ("plannedTasks",):
                for t in dd.get(k) or []:
                    out[t["id"]] = t
            if page >= (d.get("pagination") or {}).get("totalPages", 1) or page > 20:
                break
            page += 1
        tasks_by_project[pid] = list(out.values())
        return tasks_by_project[pid]

    counts: dict[str, dict[str, int]] = {}
    for f in families:
        slug = fam_proj.get(f)
        if f in ("PLT-BA", "BDAT-BA"):
            continue  # architecture feeds work on PLT cards; no separate Kaneo project
        pid = slug_to_id.get(slug or f)
        if not pid:
            continue
        try:
            ts = tasks(pid)
        except Exception:  # noqa: BLE001
            continue
        c: dict[str, Any] = {"active": 0, "queued": 0, "queued_keys": []}
        for t in ts:
            labels = [x.get("name") if isinstance(x, dict) else str(x) for x in (t.get("labels") or [])]
            if kaneo_card_family(slug or f, t.get("title") or "", labels, families) != f:
                continue
            st = str(t.get("status") or "")
            if st in ACTIVE_STATUSES:
                c["active"] += 1
            elif st in QUEUED_STATUSES:
                c["queued"] += 1
                if t.get("number") is not None:
                    c["queued_keys"].append(f"{slug or f}-{int(t['number'])}")
        counts[f] = c
    return counts


def running_dispatch_cards() -> list[str]:
    out = []
    try:
        p = subprocess.run(["pgrep", "-af", "agy_dispatch.sh"], capture_output=True, text=True, timeout=10)
    except Exception:  # noqa: BLE001
        return out
    for line in p.stdout.splitlines():
        toks = line.split()
        if "pgrep" in line:
            continue
        for i, t in enumerate(toks):
            if t.endswith("agy_dispatch.sh") and len(toks) > i + 2:
                order = toks[i + 2]
                m = re.search(r"(?:^|/)([a-z][a-z0-9]*-\d+)-[0-9a-f]{6,}\.md$", order, re.I)
                card = m.group(1).upper() if m else None
                if not card:
                    try:
                        mm = re.search(r"(?:^|[\s|(\[])Card:\s*([A-Za-z][A-Za-z0-9]*-\d+)\b",
                                       pathlib.Path(order).read_text(errors="replace")[:20000], re.M)
                        card = mm.group(1).upper() if mm else None
                    except OSError:
                        card = None
                out.append(card or toks[i + 1].upper())
                break
    return out


def services_line() -> str:
    units = []
    try:
        p = subprocess.run(["systemctl", "list-units", "--type=service", "--all", "--no-legend", "--plain",
                            "chief-orch*"], capture_output=True, text=True, timeout=10)
        for line in p.stdout.splitlines():
            parts = line.split()
            if parts and parts[0].startswith("chief-orch"):
                units.append((parts[0], parts[2] if len(parts) > 2 else "?"))
    except Exception:  # noqa: BLE001
        return "Servisler: eksik"
    if not units:
        return "Servisler: eksik"
    down = [u.replace(".service", "") for u, st in units if st != "active"]
    s = f"Servisler: {len(units) - len(down)}/{len(units)} orkestratör servisi ayakta"
    return s + (f". Çalışmayan: {', '.join(down)}" if down else ".")


async def collect_live(*, window_minutes: int, now: dt.datetime | None = None) -> dict[str, Any]:
    import asyncio

    now = now or dt.datetime.now(dt.timezone.utc)
    window_start = now - dt.timedelta(minutes=window_minutes)
    c = _cfg.load()
    fams = registered_families(config=c)
    missing: list[str] = []

    boards: dict[str, Any] = {}
    try:
        from .client import connect

        cli = await connect()
        for f in fams:
            try:
                boards[f] = await asyncio.wait_for(cli.get_workflow_handle(f"chief-{f}").query("board"), timeout=8)
            except Exception:  # noqa: BLE001
                pass  # family without its own chief workflow: board stays absent
    except Exception:  # noqa: BLE001
        missing.append("temporal")

    ledger_rows = None
    try:
        from .agent_economics_ledger import PgAgentEconomicsLedger

        since = min(window_start, now - dt.timedelta(hours=48))
        ledger_rows = await asyncio.to_thread(PgAgentEconomicsLedger().read_all, since=since)
    except Exception:  # noqa: BLE001
        missing.append("routing_ledger")

    dispatch_records = None
    try:
        d = _read_json(RUNTIME_VAR / "vm_dispatch" / "idempotency.json")
        dispatch_records = list(d.values()) if isinstance(d, dict) else list(d)
    except Exception:  # noqa: BLE001
        missing.append("dispatch_state")

    kaneo = None
    try:
        kaneo = await asyncio.to_thread(collect_kaneo, fams, c)
    except Exception:  # noqa: BLE001
        kaneo = None
    if kaneo is None:
        missing.append("kaneo")

    open_debt = None
    debt_rows = None
    try:
        from . import debt_escalation as DE

        store = DE.open_debt_store(c)
        debt_rows = []
        for f in fams:
            debt_rows.extend(await asyncio.to_thread(store.open_debt_for, family=f))
    except Exception:  # noqa: BLE001
        open_debt = None
        missing.append("debt_ledger")

    gate_a = None
    try:
        p = pathlib.Path(_cfg.chief_feed_env()["gate_a_verdicts_path"])
        gate_a = _read_json(p) if p.is_file() else {}
    except Exception:  # noqa: BLE001
        missing.append("gate_a")

    gate_b = None
    try:
        from .gate_b_prod import GateBProductionLedger

        gate_b = GateBProductionLedger(pathlib.Path(_cfg.gate_b_prod_env()["ledger_path"])).read_all()
    except Exception:  # noqa: BLE001
        missing.append("gate_b")

    schedules: set[str] | None = None
    paused_feeds: list[str] = []
    try:
        from .client import connect as _connect

        cli2 = await _connect()
        schedules = set()
        paused_feeds = []
        async for sch in await cli2.list_schedules():
            schedules.add(str(sch.id))
            if str(sch.id).startswith("chief-feed-"):
                try:
                    desc = await cli2.get_schedule_handle(str(sch.id)).describe()
                    if desc.schedule.state.paused:
                        paused_feeds.append(str(sch.id))
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        schedules = None
    feed_facts = collect_feed_facts(fams, schedules)

    snap = build_snapshot(
        feed_facts=feed_facts,
        families=fams, boards=boards, ledger_rows=ledger_rows, dispatch_records=dispatch_records,
        kaneo_counts=kaneo, open_debt=open_debt, debt_rows=debt_rows, gate_a_verdicts=gate_a, gate_b_records=gate_b,
        running_cards=running_dispatch_cards(), repo_family=repo_family_map(c),
        window_start=window_start, now=now, sources_missing=missing,
    )
    if isinstance(snap, dict):
        snap["paused_feeds"] = sorted(paused_feeds) if schedules is not None else None
        try:
            snap["watchdog_kills"] = watchdog_kills(window_start, now)
        except Exception:
            snap["watchdog_kills"] = []
    return snap


def daily_window_minutes(now: dt.datetime) -> int:
    """Daily summary window: since the previous summary slot (09:00, 14:00, 22:00 TSİ)."""
    local = now.astimezone(TSI)
    cur = local.replace(second=0, microsecond=0)
    prev = None
    for day_off in (0, 1):
        day = (cur - dt.timedelta(days=day_off)).date()
        for h in sorted(DAILY_HOURS, reverse=True):
            cand = dt.datetime.combine(day, dt.time(h, 0), tzinfo=TSI)
            if cand < cur - dt.timedelta(minutes=5):
                prev = cand
                break
        if prev:
            break
    return max(15, int((cur - prev).total_seconds() // 60)) if prev else 720


def is_daily_slot(now: dt.datetime) -> bool:
    local = now.astimezone(TSI)
    return local.hour in DAILY_HOURS and local.minute < 15


def _telegram_creds() -> tuple[str, str]:
    """Credentials from the unit's EnvironmentFile (process env) or the env file itself."""
    env = os.environ
    token = str(env.get("TELEGRAM_BOT_TOKEN", "")).strip()
    chat = str(env.get("TELEGRAM_ALLOWED_CHAT_ID") or env.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        try:
            from .health_monitor import read_env_file

            e = read_env_file(TELEGRAM_ENV)
            token = token or e.get("TELEGRAM_BOT_TOKEN", "")
            chat = chat or e.get("TELEGRAM_ALLOWED_CHAT_ID") or e.get("TELEGRAM_CHAT_ID", "")
        except Exception:  # noqa: BLE001
            pass
    return token, chat


def main(argv: list[str] | None = None) -> int:
    """CLI: status report [--daily] [--dry-run] [--force] [--window-minutes N]."""
    import argparse
    import asyncio

    ap = argparse.ArgumentParser()
    ap.add_argument("--daily", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--window-minutes", type=int, default=None)
    a = ap.parse_args(argv)
    now = dt.datetime.now(dt.timezone.utc)
    local = now.astimezone(TSI)
    if not a.dry_run and not a.force and not (7 <= local.hour <= 23):
        print("outside 07:00-23:59 TSİ window; not sending")
        return 0
    daily = a.daily or is_daily_slot(now)
    kind = "daily" if daily else "15dk"
    window = a.window_minutes or (daily_window_minutes(now) if daily else 15)
    snap = asyncio.run(collect_live(window_minutes=window, now=now))
    from . import quota_governor as _qg
    parts = render_report(
        snap,
        kind=kind,
        header_lines=[services_line(), _qg.render_quota_window_status(window_minutes=window, now_utc=now)],
    )
    if a.dry_run:
        print("\n\n".join(parts))
        print(f"--- {len(parts)} message(s), families={len(snap['families'])}")
        return 0
    from . import telegram_send as TS

    token, chat = _telegram_creds()
    all_ok = True
    ids = []
    for part in parts:
        res = TS.deliver(token, chat, part, state_dir=STATE_DIR, source="status-report")
        all_ok = all_ok and bool(res.get("ok"))
        ids.append(res.get("message_id"))
        if not res.get("ok"):
            print(f"telegram ok=False error={res.get('error')} consecutive={res.get('consecutive_failures')} "
                  f"alert={json.dumps(res.get('alert'))}")
            break
    if all_ok:
        print(f"telegram ok=True message_id={ids[-1]} parts={len(parts)} ids={ids}")
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            sf = STATE_DIR / "state.json"
            st = json.loads(sf.read_text()) if sf.exists() else {}
            st["last_report_at"] = local.isoformat(timespec="seconds")
            st["last_message_id"] = ids[-1]
            sf.write_text(json.dumps(st))
        except Exception:  # noqa: BLE001
            pass
        return 0
    return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
