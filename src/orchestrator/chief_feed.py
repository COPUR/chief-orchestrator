"""Native Temporal never-idle ChiefFeedWorkflow schedule and BA MVP-iteration child workflow.

Trace: PLT-264 (plt/203_native_never_idle_feed_and_ba_fallback.feature),
       PLT-267 (plt/205_chief_feed_real_dispatch_and_ba_backlog.feature).
"""

from __future__ import annotations

from datetime import timedelta
import hashlib
import json
import pathlib
import re
import subprocess
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy, SearchAttributeKey

with workflow.unsafe.imports_passed_through():
    import asyncio
    import inspect
    import os
    import time
    import urllib.error
    import urllib.request
    import yaml
    from temporalio.client import Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec, ScheduleOverlapPolicy, SchedulePolicy, ScheduleSpec, ScheduleState
    from . import client as _client_mod
    from . import config as _cfg_mod
    from . import vm_dispatch as _vmd_mod
    from .mask import mask as _mask_text

TEMPORAL_NAMESPACE = "agentops"
CHIEF_FEED_FAMILIES: tuple[str, ...] = (
    "PLT",
    "DEN",
    "CON",
    "OPF",
    "MSF",
    "LEND",
    "PLT-BA",
    "BDAT-BA",
)

ARCHITECTURE_FEED_FAMILIES: tuple[str, ...] = ("PLT-BA", "BDAT-BA")

# Card families whose orders carry the host chief in "Family:" (e.g. AOUI orders say Family: PLT).
CARD_PREFIX_FEED_FAMILIES: frozenset[str] = frozenset({"ORCH", "AOUI", "SMD", "XBF", "ELMS", "LP"})
# Maximum host chief queue length that still lets a delegated card family enqueue its turn.
DELEGATED_HOST_QUEUE_LIMIT = 4

FEED_IDLE_SA = SearchAttributeKey.for_bool("FeedIdle")
FEED_NEXT_CARD_SA = SearchAttributeKey.for_keyword("FeedNextCard")
FEED_BRANCH_SA = SearchAttributeKey.for_keyword("FeedBranch")

_RUNTIME_HOOKS: dict[str, Any] = {}


def set_chief_feed_runtime_hooks(
    *,
    board_querier: Callable[[str], Any] | None = None,
    signaller: Callable[[str, str, dict[str, Any]], Any] | None = None,
    kaneo_creator: Callable[..., dict[str, Any]] | None = None,
    debt_store: Any = None,
) -> dict[str, Any]:
    """Install optional runtime hooks (used by worker boot and tests)."""
    if board_querier is not None:
        _RUNTIME_HOOKS["board_querier"] = board_querier
    if signaller is not None:
        _RUNTIME_HOOKS["signaller"] = signaller
    if kaneo_creator is not None:
        _RUNTIME_HOOKS["kaneo_creator"] = kaneo_creator
    if debt_store is not None:
        _RUNTIME_HOOKS["debt_store"] = debt_store
    return dict(_RUNTIME_HOOKS)


def _resolve_debt_store(debt_store: Any = None) -> tuple[Any, bool]:
    """Return (debt_store, explicit_flag) from argument, worker-installed hook, or loaded CHIEF_CONFIG."""
    if debt_store is not None:
        return debt_store, True
    if _RUNTIME_HOOKS.get("debt_store") is not None:
        return _RUNTIME_HOOKS["debt_store"], True
    from . import debt_escalation as _de
    return _de.open_debt_store(), False


_PR_STATE_CACHE: dict[str, tuple[float, dict[int, str]]] = {}
_PR_STATE_TTL_S = 600.0


def _repo_pr_states(repo: str) -> dict[int, str]:
    """One cached 'gh pr list --state all' per repository (open/closed/merged by number)."""
    now = time.monotonic()
    hit = _PR_STATE_CACHE.get(repo)
    if hit is not None and now - hit[0] < _PR_STATE_TTL_S:
        return hit[1]
    env = dict(os.environ)
    if not env.get("GH_TOKEN"):
        tok_script = pathlib.Path("/opt/agent-host/bin/gh-app-token.sh")
        if tok_script.is_file():
            tok_proc = subprocess.run([str(tok_script)], capture_output=True, text=True, timeout=15, shell=False, check=False)
            if tok_proc.returncode == 0 and tok_proc.stdout.strip():
                env["GH_TOKEN"] = tok_proc.stdout.strip()
    states: dict[int, str] = {}
    proc = subprocess.run(
        ["gh", "pr", "list", "-R", str(repo), "--state", "all", "--limit", "1000", "--json", "number,state"],
        capture_output=True, text=True, timeout=30, shell=False, check=False, env=env,
    )
    if proc.returncode == 0:
        for item in json.loads(proc.stdout or "[]"):
            if isinstance(item, dict) and item.get("number") is not None:
                states[int(item["number"])] = str(item.get("state") or "").strip().lower()
    _PR_STATE_CACHE[repo] = (now, states)
    return states


def _pr_state_lookup(repo: str, number: int) -> str | None:
    """Return 'open' | 'closed' | 'merged' for a PR, or None when unknown (unknown is never stale)."""
    hook = _RUNTIME_HOOKS.get("pr_state_lookup")
    if hook is not None:
        return hook(repo, number)
    try:
        return _repo_pr_states(str(repo)).get(int(number))
    except Exception:
        return None


def _select_dispatch_debt(
    open_debts: list[dict[str, Any]],
    *,
    pr_state: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Cap open debt for one dispatch to the highest-severity real, non-stale items."""
    from . import debt_escalation as _de

    if not open_debts:
        return [], {"attached": [], "escalating_ids": [], "deferred_count": 0, "stale_count": 0}
    lookup = pr_state if pr_state is not None else _pr_state_lookup
    try:
        limit = _de.debt_attach_limit()
    except Exception:
        limit = _de.DEFAULT_DEBT_ATTACH_LIMIT
    sel = _de.select_debt_for_dispatch(open_debts, limit=limit, pr_state=lookup)
    return list(sel["attached"]), sel


def _read_open_debts(family: str, repo: str | None = None, *, debt_store: Any = None) -> list[dict[str, Any]]:
    store, explicit = _resolve_debt_store(debt_store)
    fam_u = str(family or "").strip().upper()
    repo_s = str(repo or "").strip() or None
    try:
        return list(store.open_debt_for(family=fam_u, repo=repo_s))
    except Exception as exc:
        if explicit or _cfg_mod.has_explicit_config():
            raise
        import logging
        logging.getLogger("orchestrator.chief_feed").warning(
            "debt_store read skipped for family=%s: %s", fam_u, _mask_text(str(exc))
        )
        return []


def get_chief_feed_runtime_hooks() -> dict[str, Any]:
    """Return a copy of currently installed ChiefFeed runtime hooks."""
    return dict(_RUNTIME_HOOKS)


def clear_chief_feed_runtime_hooks() -> None:
    """Clear all ChiefFeed runtime hooks."""
    _RUNTIME_HOOKS.clear()


def family_namespace(family: str) -> str:
    """Map family slug to its dedicated fam-* Temporal namespace."""
    return f"fam-{str(family or '').strip().lower()}"


def build_chief_feed_schedule_specs(
    *,
    interval_s: int = 300,
    paused: bool = False,
    namespace: str = TEMPORAL_NAMESPACE,
    families: tuple[str, ...] = CHIEF_FEED_FAMILIES,
) -> dict[str, dict[str, Any]]:
    """Build native Temporal Schedule specs for every chief family."""
    specs: dict[str, dict[str, Any]] = {}
    for fam in families:
        specs[fam] = {
            "schedule_id": f"chief-feed-{fam.lower()}",
            "workflow_id": f"/plt/orchestrator/chief-feed/v01/{fam}",
            "namespace": namespace,
            "family_namespace": family_namespace(fam),
            "family": fam,
            "interval_s": int(interval_s),
            "paused": bool(paused),
            "task_queue": _feed_task_queue(fam),
        }
    return specs


def _feed_task_queue(family: str) -> str:
    from . import kaneo_backlog as _kb

    return _kb.feed_task_queue(family)


def resolve_active_feed_families(env_cfg: Mapping[str, Any] | None = None) -> tuple[str, ...]:
    """Return config-derived active feed families, including the architecture chiefs by default."""
    cfg_data = dict(env_cfg) if env_cfg is not None else _cfg_mod.chief_feed_env()
    raw = cfg_data.get("active_families") or ("PLT", "DEN", "CON", "OPF", "MSF", "LEND", "CBDC")
    active = [str(f).strip().upper() for f in raw if str(f).strip()]
    # An explicit family list remains authoritative; defaults also serve the two architecture chiefs.
    services_architecture = not cfg_data.get("active_families_explicit", False) and bool(cfg_data.get("include_architecture_feeds", not cfg_data.get("active_families")))
    if services_architecture:
        active.extend(f for f in ARCHITECTURE_FEED_FAMILIES if f not in active)
    # Card families without their own chief get their own schedule on the host chief's queue.
    from . import kaneo_backlog as _kb

    if not cfg_data.get("active_families_explicit", False):
        active.extend(f for f in _kb.CARD_FEED_FAMILIES if f not in active)
    return tuple(active)


async def ensure_chief_feed_schedules(
    client: Any,
    *,
    interval_s: int | None = None,
    paused: bool | None = None,
    families: tuple[str, ...] | None = None,
) -> Any:
    """Create missing native Temporal Schedules for configured chief families (idempotent, preserves existing paused state)."""
    env_cfg = _cfg_mod.chief_feed_env()
    iv = int(interval_s if interval_s is not None else env_cfg["interval_s"])
    has_describe = hasattr(client, "get_schedule_handle")
    target_fams = families if families is not None else (resolve_active_feed_families(env_cfg) if has_describe else CHIEF_FEED_FAMILIES)
    initial_paused = {str(f).strip().upper() for f in (env_cfg.get("initial_paused_families") or ())}
    specs = build_chief_feed_schedule_specs(interval_s=iv, paused=bool(paused) if paused is not None else False, families=target_fams)
    created: list[str] = []
    existing_untouched: list[str] = []
    for fam, sp in specs.items():
        sid = sp["schedule_id"]
        if has_describe:
            try:
                await client.get_schedule_handle(sid).describe()
                existing_untouched.append(sid)
                continue
            except Exception:
                pass
        is_paused = bool(paused) if paused is not None else (fam.upper() in initial_paused or bool(env_cfg["paused"]))
        sched = Schedule(
            action=ScheduleActionStartWorkflow(
                ChiefFeedWorkflow.run,
                {"family": fam, "paused": is_paused, "ba_refs_path": env_cfg["ba_refs_path"]},
                id=sp["workflow_id"],
                task_queue=sp["task_queue"],
            ),
            spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=iv))]),
            policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
            state=ScheduleState(paused=is_paused),
        )
        await client.create_schedule(sid, sched)
        created.append(sid)
    if has_describe:
        return {"created": created, "existing_untouched": existing_untouched}
    return created


def resolve_registry_ids(card_key: str, *, registry: Mapping[str, Mapping[str, str]] | None = None) -> dict[str, str]:
    """Return registry-backed UseCaseId/FeatureSetId/FeatureId or 'unmapped' if absent."""
    entry = (registry or {}).get(str(card_key or "").strip()) or {}
    return {
        "UseCaseId": str(entry.get("UseCaseId") or "unmapped"),
        "FeatureSetId": str(entry.get("FeatureSetId") or "unmapped"),
        "FeatureId": str(entry.get("FeatureId") or "unmapped"),
    }


def _format_mapping_label(value: str) -> str:
    v = str(value or "").strip()
    if not v or v.lower() == "unmapped":
        return "unmapped - Gate A to assign"
    return v


def _redact_error(text: str, secret: str = "") -> str:
    cleaned = str(text or "")
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return _mask_text(cleaned)


def _is_family_held(hold_dir: pathlib.Path, family: str) -> bool:
    """Fail-closed family hold check: missing or unreadable hold_dir returns True."""
    if not hold_dir.is_dir():
        return True
    try:
        entries = set(os.listdir(hold_dir))
    except OSError:
        return True
    fam = str(family or "").strip().upper()
    markers = {f"{fam}.hold", f"{fam}.stop", "GLOBAL.hold", "GLOBAL.stop", "halt", "stop"}
    return bool(entries & markers)


class DurableFeedLedger:
    """Durable on-VM JSON ledger deduplicating chief feed dispatches by attempt_key and card_key across restarts."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self._attempt_keys: set[str] = set()
        self._card_keys: set[str] = set()
        self._skipped_unscored: dict[str, dict[str, str]] = {}
        self._cap_budgets: dict[str, dict[str, Any]] = {}
        self._cap_dirty: set[str] = set()
        self._outage_requeue: dict[str, dict[str, Any]] = {}
        self._outage_dirty: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(data, dict):
            self._attempt_keys = {str(k) for k in (data.get("attempt_keys") or []) if k}
            self._card_keys = {str(k).upper() for k in (data.get("card_keys") or []) if k}
            raw_skip = data.get("skipped_unscored")
            raw_budget = data.get("cap_rework_budget")
            if isinstance(raw_budget, dict):
                self._cap_budgets = json.loads(json.dumps(raw_budget))
            if isinstance(raw_skip, dict):
                self._skipped_unscored = {
                    str(k): dict(v) for k, v in raw_skip.items() if k and isinstance(v, dict)
                }
            raw_requeue = data.get("outage_requeue")
            if isinstance(raw_requeue, dict):
                self._outage_requeue = {
                    str(k).strip().upper(): dict(v) for k, v in raw_requeue.items() if k and isinstance(v, dict)
                }

    def _save(self) -> None:
        import fcntl
        import uuid

        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        with lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                disk: dict[str, Any] = {}
                if self.path.is_file():
                    try:
                        loaded = json.loads(self.path.read_text(encoding="utf-8"))
                    except ValueError:
                        if self._cap_budgets or self._cap_dirty:
                            raise RuntimeError("chief feed ledger is unreadable; refusing to overwrite rework budget")
                        loaded = {}
                    if isinstance(loaded, dict):
                        disk = loaded
                # Family workers share this ledger; merge so a stale instance cannot erase another family's budget.
                self._attempt_keys.update(str(k) for k in (disk.get("attempt_keys") or []) if k)
                self._card_keys.update(str(k).upper() for k in (disk.get("card_keys") or []) if k)
                disk_skip = disk.get("skipped_unscored")
                if isinstance(disk_skip, dict):
                    merged_skip = dict(disk_skip)
                    merged_skip.update(self._skipped_unscored)
                    self._skipped_unscored = merged_skip
                disk_requeue = disk.get("outage_requeue")
                requeues = {str(k).strip().upper(): dict(v) for k, v in disk_requeue.items()
                            if k and isinstance(v, dict)} if isinstance(disk_requeue, dict) else {}
                for key in self._outage_dirty:
                    mine = self._outage_requeue.get(key)
                    if mine is None:
                        continue
                    theirs = requeues.get(key)
                    # A consumed marker never returns to pending through a stale writer.
                    if theirs and theirs.get("status") == "consumed" and mine.get("status") != "consumed":
                        continue
                    requeues[key] = dict(mine)
                self._outage_requeue = requeues
                disk_budget = disk.get("cap_rework_budget")
                budgets = dict(disk_budget) if isinstance(disk_budget, dict) else {}
                for key in self._cap_dirty:
                    budgets[key] = self._cap_budgets[key]
                payload_obj: dict[str, Any] = dict(disk)
                payload_obj.update({
                    "attempt_keys": sorted(self._attempt_keys),
                    "card_keys": sorted(self._card_keys),
                })
                if self._skipped_unscored:
                    payload_obj["skipped_unscored"] = dict(sorted(self._skipped_unscored.items()))
                if budgets:
                    payload_obj["cap_rework_budget"] = budgets
                if requeues:
                    payload_obj["outage_requeue"] = dict(sorted(requeues.items()))
                payload = json.dumps(payload_obj, indent=1, sort_keys=True)
                tmp = self.path.with_name(self.path.name + "." + uuid.uuid4().hex + ".tmp")
                try:
                    if self.path.is_file():
                        mode = self.path.stat().st_mode & 0o777
                    else:
                        mode = 0o644
                    tmp.write_text(payload, encoding="utf-8")
                    os.chmod(tmp, mode)
                    os.replace(tmp, self.path)
                finally:
                    if tmp.exists():
                        tmp.unlink()
                self._cap_budgets = json.loads(json.dumps(budgets))
                self._cap_dirty.clear()
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def rework_budgets(self) -> dict[str, Any]:
        if self.path.is_file():
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise RuntimeError("chief feed ledger is not an object; refusing to reset rework budget")
            budgets = data.get("cap_rework_budget") or {}
            if not isinstance(budgets, dict):
                raise RuntimeError("chief feed rework budget is invalid")
            return json.loads(json.dumps(budgets))
        return {}

    def save_rework_budgets(self, entries: Mapping[str, Any]) -> None:
        for key, value in entries.items():
            self._cap_budgets[key] = json.loads(json.dumps(value))
            self._cap_dirty.add(key)
        self._save()

    def record(self, *, card_key: str, attempt_key: str) -> None:
        if card_key:
            self._card_keys.add(str(card_key).strip().upper())
        if attempt_key:
            self._attempt_keys.add(str(attempt_key).strip())
        self._save()

    def record_skipped_unscored(self, *, card_key: str, attempt_key: str, reason: str) -> bool:
        """Idempotently record an unscored legacy order skip keyed by attempt_key; returns True iff newly recorded."""
        key = str(attempt_key or card_key).strip()
        if not key or key in self._skipped_unscored:
            return False
        self._skipped_unscored[key] = {
            "card_key": str(card_key or "").strip().upper(),
            "reason": _mask_text(str(reason or "missing_scored_band").strip()),
        }
        self._save()
        return True

    def skipped_unscored_cards(self) -> dict[str, dict[str, str]]:
        return {k: dict(v) for k, v in self._skipped_unscored.items()}

    def skipped_unscored_attempt_keys(self) -> set[str]:
        return set(self._skipped_unscored.keys())

    def is_seen(self, *, card_key: str = "", attempt_key: str = "") -> bool:
        if attempt_key and str(attempt_key).strip() in self._attempt_keys:
            return True
        if card_key and str(card_key).strip().upper() in self._card_keys:
            return True
        return False

    def seen_attempt_keys(self) -> set[str]:
        return set(self._attempt_keys)

    def seen_card_keys(self) -> set[str]:
        return set(self._card_keys)

    def outage_requeue_pending(self) -> dict[str, dict[str, Any]]:
        """Cards requeued after an outage whose requeue attempt has not been enqueued yet."""
        self._load()
        return {k: dict(v) for k, v in self._outage_requeue.items() if v.get("status") == "pending"}

    def mark_outage_requeue(self, card_key: str, entry: dict[str, Any]) -> None:
        key = str(card_key).strip().upper()
        self._outage_requeue[key] = dict(entry)
        self._outage_dirty.add(key)
        self._save()

    def consume_outage_requeue(self, card_key: str, attempt_key: str) -> bool:
        key = str(card_key).strip().upper()
        entry = self.outage_requeue_pending().get(key)
        if not entry:
            return False
        entry.update(status="consumed", consumed_attempt_key=str(attempt_key))
        self.mark_outage_requeue(key, entry)
        return True


async def _async_board_querier(wf_id: str) -> dict[str, Any]:
    cli = await _client_mod.connect()
    return await cli.get_workflow_handle(wf_id).query("board")


async def _async_chief_signaller(wf_id: str, signal_name: str, payload: dict[str, Any]) -> None:
    cli = await _client_mod.connect()
    await cli.get_workflow_handle(wf_id).signal(signal_name, payload)


def _default_board_querier(wf_id: str) -> dict[str, Any]:
    return asyncio.run(_async_board_querier(wf_id))


def _default_chief_signaller(wf_id: str, signal_name: str, payload: dict[str, Any]) -> None:
    asyncio.run(_async_chief_signaller(wf_id, signal_name, payload))


def _normalize_board_response(family: str, board: Any, *, held: bool) -> dict[str, Any]:
    fam_u = str(family or "").strip().upper()
    if not isinstance(board, dict):
        return {
            "family": fam_u,
            "running": 0,
            "queued": 0,
            "idle": False,
            "held": held,
            "board_unreadable": True,
            "seen_card_keys": [],
            "seen_attempt_keys": [],
        }

    running_raw = board.get("running")
    running_list = list(running_raw) if isinstance(running_raw, list) else []
    running = len(running_list) if isinstance(running_raw, list) else int(running_raw or 0)

    queued_raw = board.get("queued")
    queued_list = list(queued_raw) if isinstance(queued_raw, list) else []
    queued = len(queued_list) if isinstance(queued_raw, list) else int(queued_raw or 0)

    seen_cards: set[str] = set()
    seen_attempts: set[str] = set()

    for entry in queued_list + running_list:
        if isinstance(entry, dict):
            ck = str(entry.get("card_key") or entry.get("card") or "").strip().upper()
            ak = str(entry.get("attempt_key") or "").strip()
            if ck:
                seen_cards.add(ck)
            if ak:
                seen_attempts.add(ak)
                if ":" in ak:
                    seen_cards.add(ak.split(":", 1)[0].strip().upper())
        elif entry:
            seen_cards.add(str(entry).strip().upper())

    for d in (board.get("vm_dispatches") or []):
        if isinstance(d, dict):
            ck = str(d.get("card_key") or d.get("card") or "").strip().upper()
            ak = str(d.get("attempt_key") or "").strip()
            if ck:
                seen_cards.add(ck)
            if ak:
                seen_attempts.add(ak)
                if ":" in ak:
                    seen_cards.add(ak.split(":", 1)[0].strip().upper())

    idle = (running == 0 and queued == 0 and not held)
    return {
        "family": fam_u,
        "running": running,
        "queued": queued,
        "queued_cards": sorted(
            str(e.get("card_key") or e.get("card") or "").strip().upper() if isinstance(e, dict) else str(e).strip().upper()
            for e in queued_list
        ),
        "idle": idle,
        "held": held,
        "board_unreadable": False,
        "seen_card_keys": sorted(c for c in seen_cards if c),
        "seen_attempt_keys": sorted(a for a in seen_attempts if a),
    }


def _is_not_found_exc(exc: Exception) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    return "not_found" in msg or "not found" in msg


def inspect_chief_board(
    family: str,
    *,
    board_querier: Any = None,
    hold_dir: str | pathlib.Path | None = None,
    disk_admission_cfg: Mapping[str, Any] | None = None,
    disk_used_pct_probe: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Query real chief-<FAMILY> ChiefWorkflow board; idle iff running==0, queued==0, not held; fail closed if unreadable."""
    from . import disk_emergency_admission as _dea

    fam_u = str(family or "").strip().upper()
    held = _is_family_held(pathlib.Path(hold_dir), fam_u) if hold_dir is not None else False
    disk_verdict = (
        _dea.evaluate_disk_dispatch_admission(disk_admission_cfg, disk_used_pct_probe=disk_used_pct_probe)
        if (disk_admission_cfg is not None or disk_used_pct_probe is not None)
        else None
    )
    if disk_verdict is not None and not disk_verdict.admitted:
        held = True
    qfn = board_querier or _RUNTIME_HOOKS.get("board_querier") or _default_board_querier
    wf_id = f"chief-{fam_u}"
    try:
        board = qfn(wf_id)
    except Exception as exc:
        if _is_not_found_exc(exc):
            return {
                "family": fam_u,
                "running": 0,
                "queued": 0,
                "idle": False,
                "held": held,
                "board_unreadable": True,
                "chief_not_running": True,
                "reason": "chief_workflow_not_running",
                "seen_card_keys": [],
                "seen_attempt_keys": [],
            }
        out = _normalize_board_response(fam_u, None, held=held)
        out["reason"] = "board_unreadable"
        return out
    res = _normalize_board_response(fam_u, board, held=held)
    if disk_verdict is not None and not disk_verdict.admitted:
        res["reason"] = disk_verdict.reason
    return res


async def inspect_chief_board_async(
    family: str,
    *,
    board_querier: Any = None,
    hold_dir: str | pathlib.Path | None = None,
    disk_admission_cfg: Mapping[str, Any] | None = None,
    disk_used_pct_probe: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Async variant of inspect_chief_board for Temporal async activities (same event loop as client)."""
    from . import disk_emergency_admission as _dea

    fam_u = str(family or "").strip().upper()
    held = _is_family_held(pathlib.Path(hold_dir), fam_u) if hold_dir is not None else False
    disk_verdict = (
        _dea.evaluate_disk_dispatch_admission(disk_admission_cfg, disk_used_pct_probe=disk_used_pct_probe)
        if (disk_admission_cfg is not None or disk_used_pct_probe is not None)
        else None
    )
    if disk_verdict is not None and not disk_verdict.admitted:
        held = True
    qfn = board_querier or _RUNTIME_HOOKS.get("board_querier") or _async_board_querier
    wf_id = f"chief-{fam_u}"
    try:
        res = qfn(wf_id)
        board = await res if inspect.isawaitable(res) else res
    except Exception as exc:
        if _is_not_found_exc(exc):
            return {
                "family": fam_u,
                "running": 0,
                "queued": 0,
                "idle": False,
                "held": held,
                "board_unreadable": True,
                "chief_not_running": True,
                "reason": "chief_workflow_not_running",
                "seen_card_keys": [],
                "seen_attempt_keys": [],
            }
        out = _normalize_board_response(fam_u, None, held=held)
        out["reason"] = "board_unreadable"
        return out
    norm = _normalize_board_response(fam_u, board, held=held)
    if disk_verdict is not None and not disk_verdict.admitted:
        norm["reason"] = disk_verdict.reason
    return norm


def _build_enqueue_payload(order: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "card_key": str(order.get("card_key") or ""),
        "order_path": str(order.get("order_path") or ""),
        "attempt_key": str(order.get("attempt_key") or ""),
        "task_id": str(order.get("task_id") or ""),
    }
    if order.get("capability_tier"):
        payload["capability_tier"] = str(order["capability_tier"])
    if order.get("band"):
        payload["band"] = str(order["band"])
    if order.get("debt_ids"):
        payload["debt_ids"] = list(order["debt_ids"])
    if isinstance(order.get("routing_decision"), dict):
        payload["routing_decision"] = dict(order["routing_decision"])
    return payload


def enqueue_order_to_chief(
    family: str,
    order: dict[str, Any],
    *,
    signaller: Any = None,
    ledger: DurableFeedLedger | None = None,
) -> dict[str, Any]:
    """Signal chief-<FAMILY> ChiefWorkflow 'enqueue'; return enqueued=True only after signal succeeds."""
    fam_u = str(family or "").strip().upper()
    wf_id = f"chief-{fam_u}"
    payload = _build_enqueue_payload(order)
    sfn = signaller or _RUNTIME_HOOKS.get("signaller") or _default_chief_signaller
    sfn(wf_id, "enqueue", payload)
    if ledger is not None:
        ledger.record(card_key=payload["card_key"], attempt_key=payload["attempt_key"])
        if ":outage-requeue-" in str(payload.get("attempt_key") or ""):
            ledger.consume_outage_requeue(payload["card_key"], payload["attempt_key"])
    return {"enqueued": True, "family": fam_u, "workflow_id": wf_id, **payload}


def _enqueue_claim_allowed(ledger: "DurableFeedLedger", order: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    """Idempotent enqueue by card key: a card already fed is not enqueued again.

    Retries are explicit: outage requeues, and quota/pace waits (the feed marks them retry).
    """
    card = str(payload.get("card_key") or "").strip().upper()
    attempt = str(payload.get("attempt_key") or "")
    if not card:
        return True
    if order.get("feed_retry") or order.get("outage_requeue") or ":outage-requeue-" in attempt:
        return True
    fresh = DurableFeedLedger(ledger.path) if hasattr(ledger, "path") else ledger
    return card not in fresh.seen_card_keys()


async def enqueue_order_to_chief_async(
    family: str,
    order: dict[str, Any],
    *,
    signaller: Any = None,
    ledger: DurableFeedLedger | None = None,
) -> dict[str, Any]:
    """Async variant of enqueue_order_to_chief for Temporal async activities."""
    from . import kaneo_backlog as _kb

    fam_u = str(family or "").strip().upper()
    wf_id = f"chief-{_kb.host_chief(fam_u)}"
    payload = _build_enqueue_payload(order)
    if ledger is not None and not _enqueue_claim_allowed(ledger, order, payload):
        return {"enqueued": False, "duplicate": True, "family": fam_u, "workflow_id": wf_id, **payload}
    sfn = signaller or _RUNTIME_HOOKS.get("signaller") or _async_chief_signaller
    res = sfn(wf_id, "enqueue", payload)
    if inspect.isawaitable(res):
        await res
    if ledger is not None:
        ledger.record(card_key=payload["card_key"], attempt_key=payload["attempt_key"])
        if ":outage-requeue-" in str(payload.get("attempt_key") or ""):
            ledger.consume_outage_requeue(payload["card_key"], payload["attempt_key"])
    return {"enqueued": True, "family": fam_u, "workflow_id": wf_id, **payload}


def _resolve_kaneo_api_key(env_cfg: Mapping[str, Any]) -> str:
    key = str(env_cfg.get("kaneo_api_key") or "").strip()
    if key:
        return key
    env_file = str(env_cfg.get("kaneo_env_file") or "").strip()
    if env_file:
        loaded = _vmd_mod.load_vm_secret(env_file)
        if loaded:
            return loaded
    return ""


_FAMILY_ID_SCHEMES: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    "PLT": (("UC-PLT-",), ("PLT-FS-",), ("PLT-F",)),
    "DEN": (("UC-NEWS-", "UC-DEN-"), ("DEN-FS-",), ("DEN-F",)),
    "CON": (("UC-EV-",), ("CON-FS-",), ("CON-F",)),
    "OPF": (("UC-OPF-",), ("OPF-FS-",), ("OPF-F",)),
    "MSF": (("UC-MSF-", "UC-LN-"), ("MSF-FS-",), ("MSF-F",)),
    "LEND": (("UC-LN-", "UC-ELMS-"), ("LEND-FS-", "ELMS-FS-"), ("LEND-F", "ELMS-F")),
    "PLT-BA": (("UC-BA-",), ("BA-FS-",), ("BA-F",)),
    "BDAT-BA": (("UC-BDAT-",), ("BDAT-FS-",), ("BDAT-F",)),
    "CBDC": (("UC-CB-", "UC-ELMS-"), ("CBDC-FS-", "ELMS-FS-"), ("CBDC-F", "ELMS-F")),
}


_PLACEHOLDER_ID_TOKENS: tuple[str, ...] = ("unmapped", "tbd", "todo", "placeholder")


def _is_placeholder_id(val: str) -> bool:
    low = str(val or "").strip().lower()
    return (not low) or low == "none" or any(tok in low for tok in _PLACEHOLDER_ID_TOKENS)


_GENERATED_SPEC_DIRS = frozenset({
    ".git", "node_modules", "build", "target", "dist", "out", "coverage",
    ".gradle", ".venv", "venv", "__pycache__", ".next", ".tox",
})


def _scan_repo_spec_ids(repo_root: pathlib.Path) -> dict[str, set[str]]:
    uc_re = re.compile(r"\bUC-[A-Z]+-\d+\b")
    fs_re = re.compile(r"\b[A-Z]+-FS-\d+\b")
    f_re = re.compile(r"\b[A-Z]+-F\d+\b")
    found: dict[str, set[str]] = {"uc": set(), "fs": set(), "f": set()}
    for top, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in _GENERATED_SPEC_DIRS]
        for name in files:
            fp = pathlib.Path(top) / name
            if fp.suffix not in (".feature", ".md") or fp.is_symlink():
                continue
            try:
                txt = fp.read_text(encoding="utf-8", errors="ignore")
                found["uc"].update(uc_re.findall(txt))
                found["fs"].update(fs_re.findall(txt))
                found["f"].update(f_re.findall(txt))
            except OSError:
                continue
    return found


def _family_git(repo_root: pathlib.Path, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo_root), *args],
            capture_output=True, text=True, errors="replace", timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _committed_feature_spec_exists(repo_root: pathlib.Path, uc: str, fs: str, fi: str) -> dict[str, str] | None:
    """Find one committed feature spec containing the mapped IDs, regardless of the checked-out branch.

    The family checkout is shared with coding agents, which switch it between branches. Read local and
    remote-tracking branch tips without changing the working tree or fetching.
    """
    if not (repo_root / ".git").exists() or not uc or not fs or not fi:
        return None
    refs = _family_git(repo_root, "for-each-ref", "--sort=-committerdate", "--format=%(objectname) %(refname)",
                       "refs/heads", "refs/remotes")
    if refs is None or refs.returncode != 0:
        return None
    commits: dict[str, str] = {}
    for line in refs.stdout.splitlines():
        parts = line.split(" ", 1)
        if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{40,64}", parts[0]):
            commits.setdefault(parts[0], parts[1])
    head = _family_git(repo_root, "rev-parse", "--verify", "HEAD")
    if head is not None and head.returncode == 0:
        h = head.stdout.strip()
        if re.fullmatch(r"[0-9a-f]{40,64}", h):
            commits.setdefault(h, "HEAD")
    patterns = [re.compile(r"\b" + re.escape(v) + r"\b") for v in (uc, fs, fi)]
    keys = list(commits)
    seen_files: set[tuple[str, str]] = set()
    deadline = time.monotonic() + 15.0
    for start in range(0, len(keys), 100):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        chunk = keys[start : start + 100]
        found = _family_git(repo_root, "grep", "-l", "-z", "-F", "-e", fs, *chunk, "--", "*.feature",
                            timeout=min(10.0, remaining))
        if found is None:
            return None
        if found.returncode not in (0, 1):
            return None
        # With multiple trees git grep -l -z emits <tree>:<path> followed by NUL.
        entries = found.stdout.split("\0") if "\0" in found.stdout else found.stdout.splitlines()
        for entry in entries:
            entry = entry.strip("\n")
            if ":" not in entry:
                continue
            commit, path = entry.split(":", 1)
            if commit not in commits:
                continue
            if any(part in _GENERATED_SPEC_DIRS for part in pathlib.PurePosixPath(path).parts):
                continue
            key = (commit, path)
            if key in seen_files:
                continue
            seen_files.add(key)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            show = _family_git(repo_root, "show", f"{commit}:{path}", timeout=min(10.0, remaining))
            if show is None or show.returncode != 0:
                continue
            if all(rx.search(show.stdout) for rx in patterns):
                return {"commit": commit, "ref": commits[commit], "path": path}
    return None


def _normalize_repo_remote(remote: str) -> str:
    value = remote.strip().rstrip("/")
    if value.endswith(".git"):
        value = value[:-4]
    parts = value.replace(":", "/").split("/")
    return "/".join(parts[-2:]).lower() if len(parts) >= 2 else ""


def _catalog_spec_exists(repo_root: pathlib.Path, family: str, repo: str, uc: str, fs: str, fi: str) -> bool:
    """Stable, reviewed snapshot of a family feature spec; survives deletion of merged or old branches."""
    if not repo or not (repo_root / ".git").exists():
        return False
    catalog = pathlib.Path(_cfg_mod.ROOT) / "config" / "ba-spec-catalog.yaml"
    try:
        data = yaml.safe_load(catalog.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return False
    # The orchestrator runtime keeps its bootstrap bundle as origin and publishes to the github remote.
    matches = False
    for name in ("origin", "github"):
        remote = _family_git(repo_root, "config", "--get", f"remote.{name}.url")
        if remote is not None and remote.returncode == 0 and _normalize_repo_remote(remote.stdout) == repo.lower():
            matches = True
            break
    if not matches or not isinstance(data, dict):
        return False
    for item in data.get("specs") or []:
        if (
            isinstance(item, dict)
            and str(item.get("family") or "").upper() == family
            and str(item.get("repo") or "").lower() == repo.lower()
            and (item.get("use_case_id"), item.get("feature_set_id"), item.get("feature_id")) == (uc, fs, fi)
            and item.get("source_path")
            and re.fullmatch(r"[0-9a-f]{40}", str(item.get("source_commit") or ""))
        ):
            return True
    return False


def _architecture_spec_root(family: str, meta: Mapping[str, Any]) -> tuple[pathlib.Path | None, dict[str, set[str]] | None]:
    """Read the dedicated committed architecture specification for a business-architecture feed."""
    if family not in ARCHITECTURE_FEED_FAMILIES or not meta.get("spec_source"):
        return None, None
    empty: dict[str, set[str]] = {"uc": set(), "fs": set(), "f": set()}
    base = pathlib.Path(_cfg_mod.ROOT).resolve()
    rel = str(meta.get("spec_source_path") or "")
    source = (base / rel).resolve()
    allowed = (base / "docs" / "architecture" / "ba-backlog").resolve()
    if meta.get("spec_source") != "orchestrator" or allowed not in source.parents or source.suffix != ".feature":
        return base, empty
    try:
        rel_source = source.relative_to(base).as_posix()
    except ValueError:
        return base, empty
    if (base / ".git").exists():
        shown = _family_git(base, "show", f"HEAD:{rel_source}")
        if shown is None or shown.returncode != 0:
            return base, empty
        txt = shown.stdout
    else:
        return base, empty
    return base, {
        "uc": set(re.findall(r"\bUC-[A-Z]+-\d+\b", txt)),
        "fs": set(re.findall(r"\b[A-Z]+-FS-\d+\b", txt)),
        "f": set(re.findall(r"\b[A-Z]+-F\d+\b", txt)),
    }


def verify_ba_refs_ids(
    ba_refs_path: str | pathlib.Path,
    *,
    family_repo_roots: Mapping[str, str | pathlib.Path] | None = None,
    family: str | None = None,
) -> dict[str, Any]:
    """Verify every family in ba-choreography-refs.yaml defines real mapped UC/FS/Feature IDs against scheme and family specs."""
    refs_p = _resolve_ba_refs_path(ba_refs_path)
    if not refs_p.is_file():
        return {"ok": False, "errors": [f"missing refs file: {refs_p.name}"], "families": []}
    data = yaml.safe_load(refs_p.read_text(encoding="utf-8")) or {}
    fams = data.get("families") if isinstance(data, dict) else None
    if not isinstance(fams, dict):
        return {"ok": False, "errors": ["missing families section"], "families": []}
    roots = {str(k).upper(): pathlib.Path(v) for k, v in (family_repo_roots or {}).items() if v}
    errors: list[str] = []
    missing_specs: list[str] = []
    verified_fams: list[str] = []
    for fam, meta in fams.items():
        fam_u = str(fam).upper()
        if family is not None and fam_u != str(family).strip().upper():
            continue
        if fam_u not in _FAMILY_ID_SCHEMES:
            continue
        uc_ps, fs_ps, f_ps = _FAMILY_ID_SCHEMES[fam_u]
        incs = (meta or {}).get("increments") or []
        if not incs:
            errors.append(f"{fam_u}: no increments")
            continue
        repo_spec_ids: dict[str, set[str]] | None = None
        architecture_root, architecture_ids = _architecture_spec_root(fam_u, meta or {})
        if fam_u in roots:
            if not roots[fam_u].is_dir():
                errors.append(f"{fam_u}: family repo checkout missing")
                continue
            repo_spec_ids = architecture_ids if architecture_root is not None else _scan_repo_spec_ids(roots[fam_u])
        fallback_cache: dict[tuple[str, str, str], bool] = {}
        for inc in incs:
            uc = str(inc.get("use_case_id") or "").strip()
            fs = str(inc.get("feature_set_id") or "").strip()
            fi = str(inc.get("feature_id") or "").strip()
            if str(inc.get("spec_status") or "").strip():
                reason = " ".join(str(inc.get("spec_missing_reason") or "").split())
                state = str(inc.get("spec_status")).strip()
                if state != "available":
                    message = f"{fam_u}: spec missing for use_case_id {uc}"
                    if reason:
                        message += f": {reason}"
                    errors.append(message)
                    missing_specs.append(message)
                    continue
            if any(_is_placeholder_id(x) for x in (uc, fs, fi)):
                errors.append(f"{fam_u}: placeholder ID forbidden ({uc}, {fs}, {fi})")
                continue
            if not (uc.startswith(uc_ps) and fs.startswith(fs_ps) and fi.startswith(f_ps)):
                errors.append(f"{fam_u}: invalid IDs ({uc}, {fs}, {fi})")
            if repo_spec_ids is not None:
                inc_errors: list[str] = []
                if uc not in repo_spec_ids["uc"]:
                    inc_errors.append(f"{fam_u}: use_case_id {uc} not found in family specs")
                if repo_spec_ids["fs"] and fs not in repo_spec_ids["fs"]:
                    inc_errors.append(f"{fam_u}: feature_set_id {fs} not found in family specs")
                if repo_spec_ids["f"] and fi not in repo_spec_ids["f"]:
                    inc_errors.append(f"{fam_u}: feature_id {fi} not found in family specs")
                if inc_errors and architecture_root is not None:
                    errors.extend(inc_errors)
                elif inc_errors:
                    repo_root = roots[fam_u]
                    cache_key = (uc, fs, fi)
                    if cache_key not in fallback_cache:
                        fallback_cache[cache_key] = (
                            _catalog_spec_exists(repo_root, fam_u, str((meta or {}).get("repo") or ""), uc, fs, fi)
                            or _committed_feature_spec_exists(repo_root, uc, fs, fi) is not None
                        )
                    if not fallback_cache[cache_key]:
                        errors.extend(inc_errors)
        verified_fams.append(fam_u)
    result: dict[str, Any] = {"ok": len(errors) == 0, "errors": errors, "families": verified_fams}
    if missing_specs:
        result["missing_specs"] = missing_specs
    return result


def _http_call_with_503_retry(
    method: str,
    url: str,
    body: dict[str, Any] | None,
    headers: dict[str, str],
    *,
    transport: Callable[[str, str, dict[str, Any] | None, dict[str, str]], tuple[int, dict[str, Any]]] | None = None,
    max_attempts: int = 3,
) -> tuple[int, dict[str, Any]]:
    backoffs = (0.05, 0.1)
    for attempt in range(max_attempts):
        if transport is not None:
            status_code, resp = transport(method, url, body, headers)
        else:
            req = urllib.request.Request(
                url,
                data=(json.dumps(body).encode("utf-8") if body is not None else None),
                headers=headers,
                method=method,
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    status_code = int(getattr(r, "status", 200))
                    raw = r.read().decode("utf-8", errors="replace")
                    resp = json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as exc:
                status_code = int(exc.code)
                resp = {}
        if status_code == 503 and attempt < max_attempts - 1:
            time.sleep(backoffs[min(attempt, len(backoffs) - 1)])
            continue
        return status_code, resp
    return 503, {}



def confirm_kaneo_task(
    task_id: str,
    card_key: str,
    *,
    env_cfg: Mapping[str, Any] | None = None,
    transport: Callable[[str, str, dict[str, Any] | None, dict[str, str]], tuple[int, dict[str, Any]]] | None = None,
) -> None:
    """Confirm a Kaneo TaskId exists via HTTP 200 and matches card_key's number; fail closed otherwise."""
    tid = str(task_id or "").strip()
    if not tid:
        raise RuntimeError(f"Kaneo task confirm failed: empty TaskId for {card_key}")
    expected_num = str(card_key).rsplit("-", 1)[-1].strip()
    if not expected_num.isdigit():
        raise RuntimeError(f"Kaneo task confirm failed: invalid card key {card_key}")
    cfg_data = dict(env_cfg) if env_cfg is not None else _cfg_mod.chief_feed_env()
    api_key = _resolve_kaneo_api_key(cfg_data)
    if not api_key:
        raise RuntimeError("Kaneo API credentials not configured")
    base_url = str(cfg_data.get("kaneo_base_url") or "http://127.0.0.1:5173").rstrip("/")
    headers = {"x-api-key": api_key, "content-type": "application/json"}
    try:
        v_status, v_resp = _http_call_with_503_retry(
            "GET", f"{base_url}/api/task/{tid}", None, headers, transport=transport
        )
    except Exception as exc:
        raise RuntimeError(_redact_error(f"Kaneo task confirm failed: {type(exc).__name__}: {exc}", api_key)) from None
    if v_status not in (200, 201) or not isinstance(v_resp, dict) or str(v_resp.get("number", "")) != expected_num:
        raise RuntimeError(f"Kaneo task confirm failed (HTTP {v_status}) for {card_key}")


def create_kaneo_ba_card(
    *,
    family: str,
    project: str,
    title: str,
    description: str,
    env_cfg: Mapping[str, Any] | None = None,
    transport: Callable[[str, str, dict[str, Any], dict[str, str]], tuple[int, dict[str, Any]]] | None = None,
    confirm_task: bool | None = None,
) -> dict[str, Any]:
    """Create and confirm a Kaneo card in the family's configured project (bounded 503 retry, never logs credentials)."""
    cfg_data = dict(env_cfg) if env_cfg is not None else _cfg_mod.chief_feed_env()
    proj_u = str(project or family).strip().upper()
    proj_map = cfg_data.get("kaneo_project_map") or {}
    project_id = str(proj_map.get(proj_u) or proj_map.get(str(family).strip().upper()) or "").strip()
    if not project_id:
        raise ValueError(f"Kaneo project id not configured for project {proj_u}")
    api_key = _resolve_kaneo_api_key(cfg_data)
    if not api_key:
        raise RuntimeError("Kaneo API credentials not configured")
    base_url = str(cfg_data.get("kaneo_base_url") or "http://127.0.0.1:5173").rstrip("/")
    url = f"{base_url}/api/task/{project_id}"
    body = {
        "title": str(title)[:200],
        "description": str(description)[:20000],
        "status": "to-do",
        "priority": "medium",
    }
    headers = {"x-api-key": api_key, "content-type": "application/json"}
    try:
        status_code, resp = _http_call_with_503_retry("POST", url, body, headers, transport=transport)
    except Exception as exc:
        raise RuntimeError(_redact_error(f"Kaneo create_task failed: {type(exc).__name__}: {exc}", api_key)) from None

    if status_code not in (200, 201) or not isinstance(resp, dict):
        raise RuntimeError(f"Kaneo create_task returned HTTP {status_code}")
    num = resp.get("number")
    if num is None or str(num).strip() == "":
        raise RuntimeError("Kaneo create_task response missing card number")
    card_key = f"{proj_u}-{num}"
    task_id = str(resp.get("id") or "").strip()
    if not task_id:
        raise RuntimeError(f"Kaneo create_task response missing TaskId for {card_key}")
    should_confirm = (transport is None) if confirm_task is None else bool(confirm_task)
    if should_confirm:
        confirm_kaneo_task(task_id, card_key, env_cfg=cfg_data, transport=transport)
    return {"card_key": card_key, "task_id": task_id, "project": proj_u}


_CARD_KEY_TOKEN = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]*)[-_]([0-9]+)(?![0-9])")
_CARD_KEY_LINE = re.compile(r"(?im)^Card:\s*([A-Za-z][A-Za-z0-9]*-[0-9]+)\s*$")
_CARD_KEY_ALLOC_ATTEMPTS = 10


def _card_key_tokens(text: str) -> set[str]:
    return {f"{m.group(1).upper()}-{int(m.group(2))}" for m in _CARD_KEY_TOKEN.finditer(str(text or ""))}


def _card_keys_in_dir(directory: pathlib.Path) -> set[str]:
    keys: set[str] = set()
    if not directory.is_dir():
        return keys
    for p in directory.rglob("*"):
        if not p.is_file() or p.name.startswith("._"):
            continue
        keys |= _card_key_tokens(p.name)
        if p.suffix == ".md":
            try:
                for m in _CARD_KEY_LINE.finditer(p.read_text(encoding="utf-8", errors="replace")):
                    keys |= _card_key_tokens(m.group(1))
            except OSError:
                continue
    return keys


def collect_used_card_keys(
    intake_dir: str | pathlib.Path,
    *,
    approvals_path: str | pathlib.Path | None = None,
    ledger_path: str | pathlib.Path | None = None,
) -> set[str]:
    """Card keys already taken by intake orders, quarantine, the feed ledger, or Gate A approvals."""
    root = pathlib.Path(intake_dir)
    used: set[str] = set()
    for d in (root, root / ".debt-dispatched", root.parent / "intake-quarantine"):
        used |= _card_keys_in_dir(d)
    env_cfg = _cfg_mod.chief_feed_env()
    default_orders = pathlib.Path(str(env_cfg.get("orders_dir") or "")).expanduser()
    try:
        is_live_intake = root.resolve() == default_orders.resolve()
    except OSError:
        is_live_intake = False
    ap = approvals_path
    lp = ledger_path
    if is_live_intake:
        ap = ap or env_cfg.get("approvals_path")
        lp = lp or env_cfg.get("ledger_path")
    if ap:
        try:
            data = json.loads(pathlib.Path(ap).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k in data:
                    used |= _card_key_tokens(str(k))
        except (OSError, json.JSONDecodeError):
            pass
    if lp:
        try:
            data = json.loads(pathlib.Path(lp).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if isinstance(data, dict):
            for k in data.get("card_keys") or []:
                used |= _card_key_tokens(str(k))
            oq = data.get("outage_requeue") or {}
            if isinstance(oq, dict):
                for k in oq:
                    used |= _card_key_tokens(str(k))
            for a in data.get("attempt_keys") or []:
                used |= _card_key_tokens(str(a).split(":", 1)[0])
    return used


def list_kaneo_project_card_keys(
    project: str,
    *,
    exclude_task_id: str = "",
    env_cfg: Mapping[str, Any] | None = None,
    transport: Callable[[str, str, dict[str, Any] | None, dict[str, str]], tuple[int, dict[str, Any]]] | None = None,
) -> set[str]:
    """Card keys of every existing Kaneo task in the project, except the task just created."""
    cfg_data = dict(env_cfg) if env_cfg is not None else _cfg_mod.chief_feed_env()
    proj_u = str(project or "").strip().upper()
    project_id = str((cfg_data.get("kaneo_project_map") or {}).get(proj_u) or "").strip()
    if not project_id:
        raise RuntimeError(f"Kaneo project id not configured for project {proj_u}")
    api_key = _resolve_kaneo_api_key(cfg_data)
    if not api_key:
        raise RuntimeError("Kaneo API credentials not configured")
    base_url = str(cfg_data.get("kaneo_base_url") or "http://127.0.0.1:5173").rstrip("/")
    headers = {"x-api-key": api_key, "content-type": "application/json"}
    keys: set[str] = set()
    page = 1
    while True:
        try:
            status, resp = _http_call_with_503_retry(
                "GET", f"{base_url}/api/task/tasks/{project_id}?page={page}&pageSize=50", None, headers, transport=transport
            )
        except Exception as exc:
            raise RuntimeError(_redact_error(f"Kaneo task list failed: {type(exc).__name__}: {exc}", api_key)) from None
        if status != 200 or not isinstance(resp, dict):
            raise RuntimeError(f"Kaneo task list returned HTTP {status} for project {proj_u}")
        data = resp.get("data")
        columns = data.get("columns") if isinstance(data, dict) else data
        for col in columns or []:
            tasks = col.get("tasks") if isinstance(col, dict) and "tasks" in col else [col]
            for t in tasks or []:
                if not isinstance(t, dict) or t.get("number") is None:
                    continue
                if exclude_task_id and str(t.get("id") or "") == exclude_task_id:
                    continue
                keys.add(f"{proj_u}-{int(t['number'])}")
        pag = resp.get("pagination") or {}
        total_pages = int(pag.get("totalPages") or 1) if isinstance(pag, dict) else 1
        if page >= total_pages:
            return keys
        page += 1


def allocate_unique_card_key(
    creator: Callable[..., dict[str, Any]],
    *,
    family: str,
    project: str,
    title: str,
    description: str,
    intake_dir: str | pathlib.Path,
    approvals_path: str | pathlib.Path | None = None,
    check_kaneo: bool = False,
    kaneo_lister: Callable[..., set[str]] | None = None,
) -> dict[str, Any]:
    """Create a Kaneo card whose key is not already used in intake, the feed ledger, approvals, or Kaneo.

    A Kaneo project counter can hand out a number that an order written outside Kaneo already
    uses. Such a key is never reused: another Kaneo card is created until the key is free.
    """
    used = collect_used_card_keys(intake_dir, approvals_path=approvals_path)
    rejected: list[str] = []
    for _ in range(_CARD_KEY_ALLOC_ATTEMPTS):
        created = creator(family=family, project=project, title=title, description=description)
        if not isinstance(created, dict) or not str(created.get("card_key") or "").strip():
            raise RuntimeError("Kaneo creator returned invalid card result")
        key = str(created["card_key"]).strip().upper()
        taken = set(used)
        if check_kaneo or kaneo_lister is not None:
            lister = kaneo_lister or list_kaneo_project_card_keys
            taken |= {str(k).upper() for k in lister(project, exclude_task_id=str(created.get("task_id") or ""))}
        if key not in taken and key not in rejected:
            out = dict(created)
            out["card_key"] = key
            if rejected:
                out["rejected_colliding_keys"] = list(rejected)
            return out
        rejected.append(key)
    raise RuntimeError("card key allocation kept colliding with existing keys: " + ",".join(rejected))


create_kaneo_ba_card._live_kaneo = True  # type: ignore[attr-defined]


def _approved_sha_map(approvals_path: pathlib.Path | None) -> set[str]:
    if approvals_path is None or not approvals_path.is_file():
        return set()
    try:
        data = json.loads(approvals_path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    if not isinstance(data, dict):
        return set()
    return {
        str(v.get("order_sha256", "")).lower()
        for v in data.values()
        if isinstance(v, dict) and v.get("order_sha256")
    }


def _other_architecture_draft(path: pathlib.Path, family: str) -> bool:
    return family.lower() == "plt" and path.name.startswith("ba-mvp-plt-ba-")


def _find_pending_ba_draft(intake_dir: pathlib.Path, fam_l: str, approvals_path: pathlib.Path | None) -> tuple[pathlib.Path, str] | None:
    approved_shas = _approved_sha_map(approvals_path)
    for p in sorted(intake_dir.glob(f"ba-mvp-{fam_l}-*.md")):
        if p.name.endswith(".card.md") or p.name.startswith("._") or _other_architecture_draft(p, fam_l):
            continue
        sha = hashlib.sha256(p.read_bytes()).hexdigest().lower()
        if sha in approved_shas:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"(?im)^Card:\s*(\S+)", text)
        return p, (m.group(1).strip() if m else "")
    return None


def _resolve_ba_refs_path(ba_refs_path: str | pathlib.Path) -> pathlib.Path:
    p = pathlib.Path(os.path.expanduser(str(ba_refs_path)))
    if not p.is_absolute():
        candidate = _cfg_mod.ROOT / p
        if candidate.is_file():
            return candidate
    return p


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _load_gate_a_rejection(sha: str) -> dict[str, Any] | None:
    env_cfg = _cfg_mod.chief_feed_env()
    vp = pathlib.Path(env_cfg["gate_a_verdicts_path"])
    if vp.is_file():
        try:
            data = json.loads(vp.read_text(encoding="utf-8"))
            if isinstance(data, dict) and sha in data:
                rec = data[sha]
                if isinstance(rec, dict) and str(rec.get("status") or "").upper() in ("BLOCKED", "REFUSED", "NEEDS_REFINEMENT"):
                    return rec
        except Exception:
            pass
    qp = _cfg_mod.gate_a_quarantine_path()
    if qp.is_file():
        try:
            qdata = json.loads(qp.read_text(encoding="utf-8"))
            if isinstance(qdata, dict) and sha in qdata:
                return {"status": "QUARANTINED", "reason": str(qdata[sha])}
        except Exception:
            pass
    return None


def _pending_draft_has_defects(text: str, *, has_increments: bool) -> list[str]:
    if not has_increments:
        return []
    defects: list[str] = []
    if "unmapped" in text.lower():
        defects.append("placeholder_mapping_id")
    tid_m = re.search(r"(?im)^(?:TaskId|KaneoTaskId):(.*)$", text)
    if tid_m and not tid_m.group(1).strip():
        defects.append("empty_task_id")
    if "dependency feature-adoption" not in text.lower():
        defects.append("missing_dependency_adoption_gate")
    return defects



def _normalize_ba_title(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def ba_increment_dedupe_key(family: str, feature_id: str, title: str) -> tuple[str, str, str]:
    """Canonical dedupe key for BA increments: (FAMILY, FEATURE_ID, normalized_title)."""
    return (
        str(family or "").strip().upper(),
        str(feature_id or "").strip().upper(),
        _normalize_ba_title(title),
    )


def _fetch_open_prs_for_repo(repo: str) -> list[dict[str, Any]]:
    """Fetch open PRs for a family repository via gh CLI using the GitHub App token helper."""
    env = dict(os.environ)
    if not env.get("GH_TOKEN"):
        tok_script = pathlib.Path("/opt/agent-host/bin/gh-app-token.sh")
        if tok_script.is_file():
            tok_proc = subprocess.run([str(tok_script)], capture_output=True, text=True, timeout=15, shell=False, check=False)
            if tok_proc.returncode == 0 and tok_proc.stdout.strip():
                env["GH_TOKEN"] = tok_proc.stdout.strip()
    proc = subprocess.run(
        ["gh", "pr", "list", "-R", str(repo), "--state", "open", "--limit", "100", "--json", "number,title,headRefName"],
        capture_output=True,
        text=True,
        timeout=20,
        shell=False,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh pr list failed for {repo}: rc={proc.returncode}")
    data = json.loads(proc.stdout or "[]")
    return [dict(x) for x in data if isinstance(x, dict)]


def _collect_in_flight_ba_keys(
    intake_dir: pathlib.Path,
    family: str,
    *,
    exclude_path: pathlib.Path | None = None,
) -> tuple[set[str], set[tuple[str, str, str]]]:
    """Collect feature slugs and dedupe keys for BA orders already issued in intake (in-flight or approved)."""
    fam_u = str(family or "").strip().upper()
    fam_l = fam_u.lower()
    slugs: set[str] = set()
    keys: set[tuple[str, str, str]] = set()
    if not intake_dir.is_dir():
        return slugs, keys
    for p in sorted(intake_dir.glob(f"ba-mvp-{fam_l}-*.md")):
        if p.name.endswith(".card.md") or p.name.startswith("._") or _other_architecture_draft(p, fam_l):
            continue
        if exclude_path is not None and p.resolve() == exclude_path.resolve():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        gh_m = re.search(r"(?im)^(?:Gherkin|Feature file):\s*(\S+)", text)
        if gh_m:
            slugs.add(pathlib.Path(gh_m.group(1).strip()).name)
        fi_m = re.search(r"(?im)^FeatureId:\s*(\S+)", text)
        sc_m = re.search(r"(?im)^Scope:\s*(.+)$", text)
        if fi_m and sc_m:
            keys.add(ba_increment_dedupe_key(fam_u, fi_m.group(1), sc_m.group(1)))
    return slugs, keys


def _match_open_prs_for_increments(
    family: str,
    open_prs: list[Mapping[str, Any]],
    fam_meta: Mapping[str, Any],
) -> tuple[set[str], set[tuple[str, str, str]]]:
    """Match open PR branches and titles against configured BA increments."""
    fam_u = str(family or "").strip().upper()
    slugs: set[str] = set()
    keys: set[tuple[str, str, str]] = set()
    incs = [x for x in (fam_meta.get("increments") or []) if isinstance(x, dict)]
    for pr in open_prs or []:
        head_l = str(pr.get("headRefName") or "").lower()
        title_raw = str(pr.get("title") or "")
        title_l = title_raw.lower()
        title_norm = _normalize_ba_title(title_raw)
        for inc in incs:
            slug = str(inc.get("slug") or "").strip()
            fi = str(inc.get("feature_id") or "").strip()
            inc_title = str(inc.get("title") or "").strip()
            inc_norm = _normalize_ba_title(inc_title)
            matched = (
                (bool(slug) and (slug.lower() in head_l or slug.lower() in title_l))
                or (bool(fi) and fi.lower() in title_l)
                or (bool(inc_norm) and inc_norm in title_norm)
            )
            if matched:
                if slug:
                    slugs.add(f"{slug}.feature")
                if fi or inc_title:
                    keys.add(ba_increment_dedupe_key(fam_u, fi, inc_title))
    return slugs, keys


def _select_concrete_increment(
    fam_meta: Mapping[str, Any],
    *,
    existing_feature_slugs: set[str] | None = None,
    family: str = "",
    existing_dedupe_keys: set[tuple[str, str, str]] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    if "increments" not in fam_meta:
        return None, "legacy"
    incs = [x for x in (fam_meta.get("increments") or []) if isinstance(x, dict)]
    if not incs:
        return {}, "ba_mapping_unresolved"
    existing = existing_feature_slugs or set()
    had_valid = False
    for inc in incs:
        uc = str(inc.get("use_case_id") or "").strip()
        fs = str(inc.get("feature_set_id") or "").strip()
        fi = str(inc.get("feature_id") or "").strip()
        if not (uc and fs and fi) or any("unmapped" in x.lower() for x in (uc, fs, fi)):
            continue
        had_valid = True
        slug = str(inc.get("slug") or "").strip()
        if slug and f"{slug}.feature" in existing:
            continue
        title = str(inc.get("title") or "").strip()
        if existing_dedupe_keys and ba_increment_dedupe_key(family, fi, title) in existing_dedupe_keys:
            continue
        return inc, "ok"
    return {}, ("ba_no_novel_increment" if had_valid else "ba_mapping_unresolved")


def generate_ba_mvp_iteration(
    *,
    family: str,
    ba_refs_path: str | pathlib.Path,
    intake_dir: str | pathlib.Path,
    features_dir: str | pathlib.Path | None = None,
    approvals_path: str | pathlib.Path | None = None,
    registry: Mapping[str, Mapping[str, str]] | None = None,
    kaneo_creator: Callable[..., dict[str, Any]] | None = None,
    kaneo_confirmer: Callable[[str, str], None] | None = None,
    require_kaneo: bool = False,
    family_repo_root: str | pathlib.Path | None = None,
    require_family_checkout: bool = False,
    debt_store: Any = None,
    band: str | None = None,
    capability_tier: str | None = None,
    routing_decision: Mapping[str, Any] | None = None,
    open_prs_fetcher: Callable[[str], list[dict[str, Any]]] | None = None,
    max_open_prs: int | None = None,
    exhausted_rework_budget_ledger: DurableFeedLedger | None = None,
) -> dict[str, Any]:
    """Generate a full BA MVP-iteration chain (UC->FS->feature->Gherkin->Kaneo card->card.md+order.md) for Gate A."""
    refs_p = _resolve_ba_refs_path(ba_refs_path)
    if not refs_p.is_file():
        raise FileNotFoundError(f"BA refs config not found: {refs_p.name}")
    refs = yaml.safe_load(refs_p.read_text(encoding="utf-8"))
    if not isinstance(refs, dict) or not isinstance(refs.get("families"), dict):
        raise ValueError("BA refs config must be a YAML mapping with a 'families' section")

    fam_u = str(family or "").strip().upper()
    fam_l = fam_u.lower()
    fam_meta = (refs.get("families") or {}).get(fam_u)
    if not isinstance(fam_meta, dict):
        raise ValueError(f"BA refs config missing family entry for {fam_u}")

    out_dir = pathlib.Path(intake_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    app_p = pathlib.Path(approvals_path) if approvals_path is not None else None
    env_cfg = _cfg_mod.chief_feed_env()
    if env_cfg.get("ba_generation_paused"):
        return {
            "status": "ba_generation_paused",
            "family": fam_u,
            "route_via_gate_a": False,
        }
    max_redrafts = int(env_cfg.get("max_ba_redrafts", 2))

    repo = str(fam_meta.get("repo") or "").strip()
    if not repo:
        raise ValueError(f"BA refs config missing repo for family {fam_u}")
    kaneo_project = str(fam_meta.get("kaneo_project") or fam_u.split("-", 1)[0]).strip().upper()
    repo_lang = str(fam_meta.get("repo_language") or "python").strip().lower()
    feature_subdir = str(fam_meta.get("feature_dir") or fam_l).strip().rstrip("/")
    choreography_ref = str(fam_meta.get("choreography_ref") or "docs/architecture/README.md").strip()
    mandate_ref = str(fam_meta.get("mandate_ref") or f"{fam_u} MVP backlog iteration").strip()
    mvp_track = str(fam_meta.get("mvp_track") or f"{fam_u} MVP domain increment").strip()

    missing = [
        inc for inc in (fam_meta.get("increments") or [])
        if isinstance(inc, dict) and str(inc.get("spec_status") or "").strip() not in ("", "available")
    ]
    if missing:
        return {
            "status": "spec_missing",
            "family": fam_u,
            "error": "; ".join(
                f"{fam_u}: spec missing for use_case_id {inc.get('use_case_id') or ''}: "
                + " ".join(str(inc.get("spec_missing_reason") or "").split())
                for inc in missing
            ),
            "route_via_gate_a": False,
        }

    existing_feats: set[str] = set()
    resolved_fam_root: pathlib.Path | None = pathlib.Path(family_repo_root) if family_repo_root is not None else None
    if require_family_checkout and (resolved_fam_root is None or not resolved_fam_root.is_dir()):
        return {
            "status": "ba_family_repo_unresolved",
            "family": fam_u,
            "error": f"family checkout unresolved for {fam_u}",
            "route_via_gate_a": False,
        }
    feature_root = resolved_fam_root
    if resolved_fam_root is not None and fam_u in ARCHITECTURE_FEED_FAMILIES and fam_meta.get("stage_generated_specs") is True:
        feature_root = _cfg_mod.isolated_ba_spec_root(fam_u)
    elif resolved_fam_root is not None and _cfg_mod.is_orchestrator_runtime_path(resolved_fam_root):
        # Read mapping specifications from the orchestrator, but never write generated features into it.
        feature_root = _cfg_mod.isolated_ba_spec_root(fam_u)

    if resolved_fam_root is not None and resolved_fam_root.is_dir():
        spec_check = verify_ba_refs_ids(refs_p, family_repo_roots={fam_u: resolved_fam_root}, family=fam_u)
        if not spec_check["ok"]:
            return {
                "status": "ba_spec_id_unverified",
                "family": fam_u,
                "error": "; ".join(spec_check["errors"]),
                "route_via_gate_a": False,
            }
        feat_dir_in_repo = resolved_fam_root / feature_subdir
        if feat_dir_in_repo.is_dir():
            existing_feats = {fp.name for fp in feat_dir_in_repo.glob("*.feature")}
        if feature_root is not None and feature_root != resolved_fam_root:
            staged = feature_root / feature_subdir
            if staged.is_dir():
                existing_feats.update(fp.name for fp in staged.glob("*.feature"))

    reuse_card_key = ""
    reuse_task_id = ""
    redraft_attempt = 0
    redraft_gaps: list[str] = []

    pending = _find_pending_ba_draft(out_dir, fam_l, app_p)
    if pending is not None:
        pending_path, pending_card = pending
        pending_sha = hashlib.sha256(pending_path.read_bytes()).hexdigest().lower()
        prev_text = pending_path.read_text(encoding="utf-8", errors="replace")
        rejection = _load_gate_a_rejection(pending_sha)
        inline_defects = _pending_draft_has_defects(prev_text, has_increments=("increments" in fam_meta or require_kaneo))
        if rejection is None and not inline_defects:
            return {
                "status": "pending_ba_draft_exists",
                "family": fam_u,
                "card_key": pending_card,
                "order_path": str(pending_path),
                "route_via_gate_a": True,
            }
        att_m = re.search(r"(?im)^RedraftAttempt:\s*(\d+)", prev_text)
        cur_att = int(att_m.group(1)) if att_m else 0
        if cur_att >= max_redrafts:
            return {
                "status": "ba_redraft_exhausted",
                "family": fam_u,
                "card_key": pending_card,
                "order_path": str(pending_path),
                "error": str((rejection or {}).get("reason") or (rejection or {}).get("gaps") or inline_defects),
                "route_via_gate_a": False,
            }
        reuse_card_key = pending_card
        tid_m = re.search(r"(?im)^(?:TaskId|KaneoTaskId):\s*(\S+)", prev_text)
        reuse_task_id = tid_m.group(1).strip() if tid_m else ""
        redraft_attempt = cur_att + 1
        redraft_gaps = list((rejection or {}).get("gaps") or inline_defects)

    open_pr_slugs: set[str] = set()
    open_pr_keys: set[tuple[str, str, str]] = set()
    fetcher = open_prs_fetcher or _RUNTIME_HOOKS.get("open_prs_fetcher")
    if (
        fetcher is None
        and kaneo_creator is None
        and _RUNTIME_HOOKS.get("kaneo_creator") is None
        and require_family_checkout
    ):
        fetcher = _fetch_open_prs_for_repo
    if fetcher is None and exhausted_rework_budget_ledger is not None:
        fetcher = _fetch_open_prs_for_repo
    exhausted_fallback = False
    if fetcher is not None:
        try:
            open_prs = list(fetcher(repo) or [])
        except Exception as exc:
            return {
                "status": "ba_open_pr_check_failed",
                "family": fam_u,
                "error": _redact_error(f"{type(exc).__name__}: {exc}"),
                "route_via_gate_a": False,
            }
        cap = int(max_open_prs) if max_open_prs is not None else int(env_cfg.get("max_open_prs_per_family", 3))
        if exhausted_rework_budget_ledger is not None and open_prs:
            durable = exhausted_rework_budget_ledger.rework_budgets()
            exhausted_fallback = all(
                isinstance(pr, Mapping)
                and pr.get("number") is not None
                and str((durable.get(_cap_budget_key(fam_u, repo, pr["number"])) or {}).get("status") or "") == "exhausted"
                and bool((durable.get(_cap_budget_key(fam_u, repo, pr["number"])) or {}).get("debt_recorded"))
                for pr in open_prs
            )
        if cap > 0 and len(open_prs) >= cap and not reuse_card_key and not exhausted_fallback:
            return {
                "status": "ba_open_pr_cap_reached",
                "family": fam_u,
                "open_pr_count": len(open_prs),
                "max_open_prs": cap,
                "error": f"open PR cap reached ({len(open_prs)} >= {cap}) for {fam_u}",
                "route_via_gate_a": False,
            }
        open_pr_slugs, open_pr_keys = _match_open_prs_for_increments(fam_u, open_prs, fam_meta)

    intake_slugs, intake_keys = _collect_in_flight_ba_keys(
        out_dir, fam_u, exclude_path=(pending_path if reuse_card_key else None)
    )
    inc, inc_status = _select_concrete_increment(
        fam_meta,
        existing_feature_slugs=existing_feats | open_pr_slugs | intake_slugs,
        family=fam_u,
        existing_dedupe_keys=open_pr_keys | intake_keys,
    )
    if inc == {} and inc_status == "ba_no_novel_increment" and (exhausted_fallback or fam_meta.get("continuous_backlog") is True):
        followup = _cap_fallback_increment(
            fam_meta, fam_u, existing_feats | open_pr_slugs | intake_slugs, open_pr_keys | intake_keys
        )
        if followup is not None:
            inc, inc_status = followup, "ok"
    if inc == {} or (inc is None and (require_kaneo or require_family_checkout)):
        fail_st = inc_status if inc == {} else "ba_mapping_unresolved"
        return {
            "status": fail_st,
            "family": fam_u,
            "error": f"{fail_st} for family {fam_u}",
            "route_via_gate_a": False,
        }

    if inc is not None:
        uc_id = str(inc["use_case_id"]).strip()
        fs_id = str(inc["feature_set_id"]).strip()
        f_id = str(inc["feature_id"]).strip()
        ids = {"UseCaseId": uc_id, "FeatureSetId": fs_id, "FeatureId": f_id}
        uc_label, fs_label, f_label = uc_id, fs_id, f_id
        inc_slug = str(inc.get("slug") or f"{fam_l}_increment").strip()
        title = str(inc.get("title") or f"{fam_u} BA MVP Iteration: {mvp_track}").strip()
        happy_sc = str(inc.get("happy_scenario") or f"{fam_u} increment completes primary business flow").strip()
        neg_sc = str(inc.get("negative_scenario") or f"Invalid {fam_u} request is rejected cleanly").strip()
        fps = list(inc.get("cosmic_fps") or [{"name": "Domain execution", "e": 1, "r": 2, "w": 1, "x": 1}])
        sp_val = int(inc.get("story_points") or 3)
        routed_tier = "high" if sp_val >= 5 or fam_u in ("CBDC", "OPF") else "medium"
        routed_effort = routed_tier
    else:
        ids = resolve_registry_ids(f"{fam_u}-NEXT", registry=registry)
        uc_label = _format_mapping_label(ids["UseCaseId"])
        fs_label = _format_mapping_label(ids["FeatureSetId"])
        f_label = _format_mapping_label(ids["FeatureId"])
        inc_slug = f"{fam_l}_mvp_increment"
        title = f"{fam_u} BA MVP Iteration: {mvp_track}"
        happy_sc = f"{fam_u} MVP increment delivers verified business value under {mvp_track}"
        neg_sc = f"Invalid {fam_u} input fails closed without corrupting state"
        fps = [
            {"name": "Specification and domain intake", "e": 1, "r": 1, "w": 1, "x": 1},
            {"name": "Domain execution and verification", "e": 1, "r": 2, "w": 1, "x": 1},
        ]
        sp_val = 3
        routed_tier = "medium"
        routed_effort = "medium"

    card_summary = (
        f"Business Architecture MVP-iteration increment for family {fam_u} ({repo}).\n"
        f"Choreography reference: {choreography_ref}.\n"
        f"Mandate: {mandate_ref}.\n"
        f"Mapping: UseCaseId={uc_label} | FeatureSetId={fs_label} | FeatureId={f_label}."
    )

    if reuse_card_key:
        card_key = reuse_card_key
        task_id = reuse_task_id
        if require_kaneo and not task_id:
            return {
                "status": "ba_kaneo_task_unconfirmed",
                "family": fam_u,
                "card_key": card_key,
                "error": f"cannot redraft {card_key} without confirmed Kaneo TaskId",
                "route_via_gate_a": False,
            }
        if require_kaneo and (kaneo_confirmer is not None or (kaneo_creator is None and _RUNTIME_HOOKS.get("kaneo_creator") is None)):
            confirmer = kaneo_confirmer or confirm_kaneo_task
            try:
                confirmer(task_id, card_key)
            except Exception as exc:
                return {
                    "status": "ba_kaneo_task_unconfirmed",
                    "family": fam_u,
                    "card_key": card_key,
                    "error": str(exc),
                    "route_via_gate_a": False,
                }
    else:
        creator = kaneo_creator or _RUNTIME_HOOKS.get("kaneo_creator")
        task_id = ""
        # Only the real Kaneo creator talks to Kaneo; injected or patched creators are checked against files only.
        live_kaneo = creator is None and require_kaneo and getattr(create_kaneo_ba_card, "_live_kaneo", False)
        if creator is not None or require_kaneo:
            k_res = allocate_unique_card_key(
                creator or create_kaneo_ba_card,
                family=fam_u,
                project=kaneo_project,
                title=title,
                description=card_summary,
                intake_dir=out_dir,
                approvals_path=app_p,
                check_kaneo=live_kaneo,
            )
            card_key = str(k_res["card_key"]).strip().upper()
            task_id = str(k_res.get("task_id") or "").strip()
            if require_kaneo and not task_id:
                raise RuntimeError(f"Kaneo card {card_key} missing confirmed TaskId")
        else:
            card_key = f"{kaneo_project}-1"

    card_slug = re.sub(r"[^a-z0-9]+", "_", card_key.lower()).strip("_")
    stem = f"ba-mvp-{fam_l}-{card_slug}"
    target_rel_feature = f"{feature_subdir}/{inc_slug}.feature"
    card_path = out_dir / f"{stem}.card.md"
    order_path = out_dir / f"{stem}.md"

    gherkin_text = (
        f"@{card_key} @{uc_label} @{fs_label} @{f_label} @ba-mvp\n"
        f"Feature: {title}\n"
        f"  As the owner operating the {fam_u} delivery stream\n"
        f"  I want {title}\n"
        f"  So that {mandate_ref}\n\n"
        f"  @p0 @happy\n"
        f"  Scenario: {happy_sc}\n"
        f"    Given the {fam_u} service domain follows choreography reference \"{choreography_ref}\"\n"
        f"    When a valid domain request for \"{card_key}\" is processed\n"
        f"    Then the operation completes atomically and records an auditable outcome\n\n"
        f"  @p0 @negative\n"
        f"  Scenario: {neg_sc}\n"
        f"    Given a malformed or out-of-policy request for \"{card_key}\"\n"
        f"    When the {fam_u} domain validates the request\n"
        f"    Then it fails closed with an explicit error and zero state corruption\n"
    )

    total_e = sum(int(fp["e"]) for fp in fps)
    total_r = sum(int(fp["r"]) for fp in fps)
    total_w = sum(int(fp["w"]) for fp in fps)
    total_x = sum(int(fp["x"]) for fp in fps)
    total_cfp = total_e + total_r + total_w + total_x
    fp_lines = "\n".join(
        f"- FP{i + 1} {fp['name']}: {fp['e']} E + {fp['r']} R + {fp['w']} W + {fp['x']} X = {int(fp['e']) + int(fp['r']) + int(fp['w']) + int(fp['x'])} CFP"
        for i, fp in enumerate(fps)
    )

    card_md_text = (
        f"# {card_key}: {title}\n\n"
        f"## Use-case mapping\n"
        f"- Card: {card_key}\n"
        f"- Family: {fam_u}\n"
        f"- Repository: {repo}\n"
        f"- UseCaseId: {uc_label}\n"
        f"- FeatureSetId: {fs_label}\n"
        f"- FeatureId: {f_label}\n"
        f"- Gherkin: {target_rel_feature}\n"
        f"- ChoreographyRef: {choreography_ref}\n"
        f"- Mandate: {mandate_ref}\n"
        f"- KaneoTaskId: {task_id or 'pending'}\n"
        f"- Routing: UC -> FS -> feature -> Gherkin -> Kaneo card -> Gate A (no self-approval)\n\n"
        f"## Gherkin specification\n"
        f"```gherkin\n{gherkin_text}```\n\n"
        f"## Size (COSMIC / ISO 19761)\n"
        f"Functional size measured per COSMIC / ISO 19761:\n"
        f"{fp_lines}\n"
        f"- Total functional size (COSMIC / ISO 19761): {total_cfp} CFP ({total_e} E + {total_r} R + {total_w} W + {total_x} X)\n\n"
        f"Separate squad estimate:\n"
        f"- Story Points (grooming/velocity-only): {sp_val} SP\n"
    )

    lang_rule = "Java 25 LTS, BIAN/Spring single-domain transaction rules; " if repo_lang == "java" else ""
    redraft_line = f"RedraftAttempt: {redraft_attempt}\n" if redraft_attempt else ""
    gaps_note = f"RefinedGaps: {','.join(redraft_gaps)}\n" if redraft_gaps else ""

    from .debt_scope import DebtScope
    open_debts: list[dict[str, Any]] = DebtScope(
        repo=str(repo or ""), card=str(card_key or ""), order=inc or {}
    ).filter(_read_open_debts(fam_u, repo, debt_store=debt_store))
    open_debts, _debt_sel = _select_dispatch_debt(open_debts)
    if family_floored_slot_busy(fam_u, str(card_key or "")):
        open_debts = [
            d for d in open_debts
            if str(d.get("severity") or "").strip().lower() in ("minor", "info", "low")
            and "block" not in str(d.get("finding") or "").lower()
        ]
    debt_ids: list[str] = [str(d["debt_id"]) for d in open_debts if d.get("debt_id")]
    routed_decision: dict[str, Any] | None = None
    scored_band: str | None = None
    if debt_ids:
        from . import debt_escalation as _de
        from . import model_routing as _mr

        band_source: dict[str, Any] = {
            "band": (inc or {}).get("band") or band,
            "capability_tier": (inc or {}).get("capability_tier") or capability_tier,
            "routing_decision": (inc or {}).get("routing_decision") or routing_decision,
        }
        base_band = _de.resolve_recovery_band(band_source)
        if not base_band:
            raise _mr.MissingRoutingDecisionError(
                f"refusing BA debt routing for {card_key}: increment has no scored band, capability_tier, or routing_decision"
            )
        scored_band = base_band
        routed_decision = _mr.compute_routing_decision(
            card_key=card_key,
            family=fam_u,
            role="implementer",
            band=base_band,
            debt_ids=debt_ids,
        )
        routed_effort = str(routed_decision["effort"])
        routed_tier = routed_effort
        debt_header_lines = (
            f"Band: {base_band}\n"
            f"Model: {routed_decision['concrete_model']}\n"
            f"RoutingTier: {routed_decision['tier']}\n"
            f"DebtEscalation: true\n"
        )
    else:
        inc_band = str((inc or {}).get("band") or band or "").strip().upper()
        debt_header_lines = f"Band: {inc_band}\n" if inc_band in ("S1", "S2", "S3", "S4") else ""

    order_md_text = (
        f"ORDERS v2\n"
        f"Card: {card_key}\n"
        f"Family: {fam_u}\n"
        f"Repository: {repo}\n"
        f"Branch: feat/{card_slug}-{inc_slug} (main)\n"
        f"UseCaseId: {uc_label}\n"
        f"FeatureSetId: {fs_label}\n"
        f"FeatureId: {f_label}\n"
        f"Gherkin: {target_rel_feature}\n"
        f"Spec: {card_path.name}\n"
        f"TaskId: {task_id}\n"
        f"CapabilityTier: {routed_tier}\n"
        f"Effort: {routed_effort}\n"
        f"{debt_header_lines}"
        f"ChoreographyRef: {choreography_ref}\n"
        f"{redraft_line}{gaps_note}"
        f"Scope: {title}.\n"
        f"Gates: Gherkin-first red-first TDD (RED locked on main before GREEN); 0 tests deleted/skipped/weakened; "
        f"coverage >= 85% bundle+per-module; dependency feature-adoption gate; {lang_rule}Golden Principles v4.0; "
        f"Twelve-Factor config; free self-hosted CI; strict anonymity (owner/roles only); PR to main only, 0 merge/approve/deploy/restart.\n"
    )
    if open_debts:
        from . import debt_escalation as _de

        order_md_text = _de.attach_debt_to_order(order_md_text, open_debts, max_chars=1500)

    written: list[pathlib.Path] = []
    # Idempotently write Gherkin into target family repo checkout when provided (never doubling feature_dir or writing non-PLT to orchestrator)
    if resolved_fam_root is not None:
        feature_path = (feature_root or resolved_fam_root) / target_rel_feature
        if not feature_path.is_file() or feature_path.read_text(encoding="utf-8") != gherkin_text:
            _atomic_write_text(feature_path, gherkin_text)
            written.append(feature_path)
    else:
        write_local_feat = features_dir is not None and not str(features_dir).startswith(str(_cfg_mod.ROOT))
        feature_path = (pathlib.Path(features_dir) / pathlib.Path(target_rel_feature).name) if write_local_feat else pathlib.Path(target_rel_feature)
        if write_local_feat:
            _atomic_write_text(feature_path, gherkin_text)
            written.append(feature_path)

    # Fail-closed pre-emit gate: never emit order/card unless TaskId, 3 IDs, family Gherkin, and required gates are all verified
    if require_kaneo or require_family_checkout:
        missing_checks: list[str] = []
        if require_kaneo and not str(task_id or "").strip():
            missing_checks.append("unconfirmed_kaneo_task_id")
        if any(_is_placeholder_id(x) for x in (uc_label, fs_label, f_label)):
            missing_checks.append("placeholder_mapping_id")
        if (require_family_checkout or resolved_fam_root is not None) and (
            not feature_path.is_file() or not feature_path.read_text(encoding="utf-8").strip()
        ):
            missing_checks.append("missing_family_gherkin")
        low_order = order_md_text.lower()
        for req_tok in ("red-first tdd", ">= 85%", "dependency feature-adoption", "golden principles v4.0", "strict anonymity"):
            if req_tok not in low_order:
                missing_checks.append(f"missing_gate:{req_tok}")
        if repo_lang == "java" and ("java 25" not in low_order or "bian/spring" not in low_order):
            missing_checks.append("missing_java_bian_gate")
        if missing_checks:
            for wp in written:
                try:
                    wp.unlink(missing_ok=True)
                except OSError:
                    pass
            return {
                "status": "ba_draft_incomplete",
                "family": fam_u,
                "error": ", ".join(missing_checks),
                "route_via_gate_a": False,
            }

    try:
        _atomic_write_text(card_path, card_md_text)
        written.append(card_path)
        _atomic_write_text(order_path, order_md_text)
        written.append(order_path)
    except Exception:
        for wp in written:
            try:
                wp.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    return {
        "status": "submitted_to_gate_a",
        "family": fam_u,
        "card_key": card_key,
        "task_id": task_id,
        "card_path": str(card_path),
        "order_path": str(order_path),
        "feature_path": str(feature_path),
        "route_via_gate_a": True,
        "capability_tier": routed_tier,
        "effort": routed_effort,
        "UseCaseId": ids["UseCaseId"],
        "FeatureSetId": ids["FeatureSetId"],
        "FeatureId": ids["FeatureId"],
        "UseCaseId_label": uc_label,
        "FeatureSetId_label": fs_label,
        "FeatureId_label": f_label,
        "debt_ids": debt_ids,
        "routing_decision": routed_decision,
    }


def _strip_markdown_prefix(line: str) -> str:
    s = line.strip()
    for _ in range(3):
        nxt = re.sub(r"^(?:[>*+-]|\d+[.)])\s+", "", s).strip()
        if nxt == s:
            break
        s = nxt
    return s.lstrip("*_~` ").strip()


def _order_text_is_held(text: str, prefixes: tuple[str, ...]) -> bool:
    if not prefixes:
        return False
    low_prefixes = tuple(p.strip().lower() for p in prefixes if p.strip())
    if not low_prefixes:
        return False
    for raw_line in text.splitlines():
        cleaned = _strip_markdown_prefix(raw_line)
        if not cleaned:
            continue
        low = cleaned.lower()
        if any(low.startswith(pref) for pref in low_prefixes):
            return True
    return False


def _approval_record_is_held(
    approvals: Mapping[str, Any],
    *,
    card_key: str,
    sha: str,
    phrases: tuple[str, ...],
) -> bool:
    ck_u = card_key.strip().upper()
    sha_l = sha.strip().lower()
    low_phrases = tuple(p.strip().lower() for p in phrases if p.strip())
    for k, v in approvals.items():
        if not isinstance(v, dict):
            continue
        v_sha = str(v.get("order_sha256") or "").strip().lower()
        k_u = str(k or "").strip().upper()
        v_ck = str(v.get("card_key") or v.get("card") or "").strip().upper()
        if v_sha != sha_l and k_u != ck_u and v_ck != ck_u:
            continue
        if v.get("held") is True or v.get("dispatched") is False:
            return True
        if low_phrases:
            for field in ("note", "notes", "status", "reason", "hold_reason"):
                val = str(v.get(field) or "").strip().lower()
                if val and any(ph in val for ph in low_phrases):
                    return True
    return False


def _card_in_held_list(card_key: str, held_cards: tuple[str, ...]) -> bool:
    if not held_cards:
        return False
    ck_u = card_key.strip().upper()
    proj_u = ck_u.partition("-")[0]
    for raw in held_cards:
        tok = str(raw or "").strip().upper()
        if not tok:
            continue
        if tok == ck_u or tok == proj_u or (tok.endswith("-") and ck_u.startswith(tok)):
            return True
    return False


def card_owner_feed(card_key: str, order_family: str = "") -> str:
    """Feed family that exclusively owns a card."""
    card_u = str(card_key or "").strip().upper()
    prefix = card_u.partition("-")[0]
    declared = str(order_family or "").strip().upper()
    if prefix in CARD_PREFIX_FEED_FAMILIES:
        from . import kaneo_backlog as _kb
        # ELMS-nnn cards declared Family: CBDC belong to the CBDC feed, not to the ELMS card feed.
        if declared and declared not in (prefix, _kb.host_chief(prefix)):
            return declared
        return prefix
    # Cards numbered in a host project (BDAT-BA/PLT-BA cards are PLT-nnn) belong to the family
    # declared by their order.
    return declared or prefix


def find_next_approved_order_for_family(
    family: str,
    *,
    orders_dir: str | pathlib.Path,
    approvals_path: str | pathlib.Path,
    hold_dir: str | pathlib.Path | None = None,
    seen_attempt_keys: set[str] | None = None,
    seen_card_keys: set[str] | None = None,
    order_hold_prefixes: tuple[str, ...] | None = None,
    approval_hold_phrases: tuple[str, ...] | None = None,
    held_cards: tuple[str, ...] | None = None,
    released_cards: tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    """Return the next spec-ready, Gate-A-approved, unheld order for a family (1/card, preserving capability_tier)."""
    if hold_dir is not None and _is_family_held(pathlib.Path(hold_dir), family):
        return None
    app_p = pathlib.Path(approvals_path)
    o_dir = pathlib.Path(orders_dir)
    if not app_p.is_file() or not o_dir.is_dir():
        return None
    try:
        approvals = json.loads(app_p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(approvals, dict):
        return None

    if any(x is None for x in (order_hold_prefixes, approval_hold_phrases, held_cards, released_cards)):
        env_cfg = _cfg_mod.chief_feed_env()
        if order_hold_prefixes is None:
            order_hold_prefixes = tuple(env_cfg["order_hold_prefixes"])
        if approval_hold_phrases is None:
            approval_hold_phrases = tuple(env_cfg["approval_hold_phrases"])
        if held_cards is None:
            held_cards = tuple(env_cfg["held_cards"])
        if released_cards is None:
            released_cards = tuple(env_cfg["released_cards"])

    approved_shas = {
        str(v.get("order_sha256", "")).lower()
        for v in approvals.values()
        if isinstance(v, dict) and v.get("order_sha256")
    }
    seen_att = {str(a).strip() for a in (seen_attempt_keys or set()) if a}
    seen_cards = {str(c).strip().upper() for c in (seen_card_keys or set()) if c}
    released_set = {str(c).strip().upper() for c in (released_cards or ()) if str(c).strip()}
    fam_u = family.upper()

    # Prioritized stalled backlog orders precede ordinary orders of the same family.
    # All approval, hold and ownership checks below still apply.
    ordered_paths = sorted(o_dir.glob("*.md"), key=lambda path: (not path.name.startswith("00-p0-stalled-"), path.name))
    for p in ordered_paths:
        if p.name.endswith(".card.md") or p.name.startswith("._"):
            continue
        raw_bytes = p.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest().lower()
        if sha not in approved_shas:
            continue
        text = raw_bytes.decode("utf-8", errors="replace")
        fam_m = re.search(r"(?im)^Family:\s*(\S+)", text)
        card_m = re.search(r"(?im)^Card:\s*(\S+)", text)
        if not card_m:
            continue
        card_key = card_m.group(1).strip()
        card_u = card_key.upper()
        order_fam = (fam_m.group(1).strip().upper() if fam_m else card_u.partition("-")[0])
        if order_fam != fam_u:
            # Card families with their own feed schedule select orders by card prefix.
            delegated = fam_u in CARD_PREFIX_FEED_FAMILIES and card_u.partition("-")[0] == fam_u
            if not delegated:
                continue
            if hold_dir is not None and _is_family_held(pathlib.Path(hold_dir), order_fam):
                continue
        if card_owner_feed(card_u, order_fam) != fam_u:
            # Exactly one feed owns a card: the card-prefix feed when the prefix is a card
            # family (ELMS/LP on LEND, ORCH/AOUI/SMD/XBF on PLT), otherwise the order's family feed.
            continue
        attempt_key = f"{card_key}:{sha[:12]}"
        if attempt_key in seen_att or card_u in seen_cards:
            continue

        if card_u not in released_set:
            if _order_text_is_held(text, order_hold_prefixes or ()):
                continue
            if _approval_record_is_held(approvals, card_key=card_key, sha=sha, phrases=approval_hold_phrases or ()):
                continue
            if _card_in_held_list(card_key, held_cards or ()):
                continue

        tier_m = re.search(r"(?im)^(?:CapabilityTier|Tier):\s*(\S+)", text)
        effort_m = re.search(r"(?im)^Effort:\s*(\S+)", text)
        band_m = re.search(r"(?im)^Band:\s*(\S+)", text)
        repo_m = re.search(r"(?im)^Repository:\s*(\S+)", text)
        task_m = re.search(r"(?im)^(?:TaskId|KaneoTaskId):\s*(\S+)", text)
        out: dict[str, Any] = {
            "card_key": card_key,
            "order_path": str(p),
            "order_sha256": sha,
            "attempt_key": attempt_key,
            "task_id": task_m.group(1).strip() if task_m else "",
        }
        if repo_m:
            out["repo"] = repo_m.group(1).strip()
        if order_fam == "CON":
            from . import ev_pnc_registry as _ev

            companion = _ev.companion_text(p)
            try:
                meta = _ev.metadata(text)
                comp_meta = _ev.metadata(companion)
                has_context = any(
                    m[k] for m in (meta, comp_meta) for k in ("contexts", "repo_labels", "sources")
                )
                if has_context:
                    resolved_repo = _ev.resolve_text(text, _cfg_mod.cfg(), companion=companion)
                    if resolved_repo:
                        out["repo"] = resolved_repo
            except _ev.ContextResolutionError as exc:
                import logging as _logging

                _logging.getLogger(__name__).warning(
                    "skipping order with unresolved EV PnC context card=%s reason=%s", card_key, exc
                )
                continue
        if band_m:
            out["band"] = band_m.group(1).strip().upper()
        if tier_m:
            out["capability_tier"] = tier_m.group(1).strip().lower()
        if effort_m:
            eff_val = effort_m.group(1).strip().lower()
            out["effort"] = eff_val
            out.setdefault("capability_tier", eff_val)
        return out
    return None



def family_floored_slot_busy(family: str, card_key: str = "") -> bool:
    """True when this family already has another floored job waiting or running."""
    fam = str(family or "").strip().upper()
    ck = str(card_key or "").strip().upper()
    try:
        from . import quota_budget as _qb
        waiting = _qb.PgBudgetStore().waiting_cards(family=fam, window_minutes=90)
    except Exception:
        waiting = set()
    if ck and ck in waiting:
        return False
    if waiting:
        return True
    try:
        import subprocess
        ps = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        ps = ""
    for line in ps.splitlines():
        if "agy -p" not in line or "DebtEscalation: true" not in line:
            continue
        if f"Family: {fam}" not in line:
            continue
        if ck and f"Card: {ck}" in line:
            return False
        return True
    return False


def attach_open_debt_to_approved_order(
    family: str,
    order: dict[str, Any],
    *,
    debt_store: Any = None,
    pr_state: Any = None,
) -> dict[str, Any]:
    """Attach open family/repo DEBT ('Debt to clear', <=1500c) and debt-escalated routing to an approved order.

    Only open, real, non-trivial, non-stale debt is attached, capped to debt.attach_limit highest-severity items.
    A dispatch whose debt is only voided, stale or trivial is returned unchanged and scored normally.
    """
    fam_u = str(family or "").strip().upper()
    if fam_u in CARD_PREFIX_FEED_FAMILIES:
        # A card-prefix feed may select an order owned by its host chief.
        # Debt and the family debt slot belong to the family declared in that order.
        from .order_debt_floor import read_order
        declared = re.search(r"(?im)^Family:\s*(\S+)", read_order(order.get("order_path")))
        if declared:
            fam_u = declared.group(1).strip().upper()
    from .debt_scope import DebtScope
    scope = DebtScope(order=order)
    repo = str(order.get("repo") or "").strip() or None
    open_debts = scope.filter(_read_open_debts(fam_u, repo, debt_store=debt_store))
    if _RUNTIME_HOOKS.get("recheck_dispatch_debt"):
        from . import debt_reconcile as _dr
        open_debts = _dr.active_dispatch_debt(open_debts)
    open_debts, _debt_sel = _select_dispatch_debt(open_debts, pr_state=pr_state)
    debt_ids = [str(d["debt_id"]) for d in open_debts if d.get("debt_id")]
    if not debt_ids:
        return order
    # Major/critical debt is attached to at most one job per family at a time.
    # Other candidates stay unfloored and are routed by their own score.
    if family_floored_slot_busy(fam_u, str(order.get("card_key") or "")):
        minor = [
            d for d in open_debts
            if str(d.get("severity") or "").strip().lower() in ("minor", "info", "low")
            and "block" not in str(d.get("finding") or "").lower()
        ]
        if not minor:
            return order
        open_debts = minor
        debt_ids = [str(d["debt_id"]) for d in minor if d.get("debt_id")]

    from . import debt_escalation as _de
    from . import model_routing as _mr

    orig_path = pathlib.Path(str(order["order_path"]))
    orig_text = orig_path.read_text(encoding="utf-8", errors="replace")
    section = _de.format_debt_to_clear_section(open_debts, max_chars=1500)
    enriched_text = _de.attach_debt_to_order(orig_text, open_debts, max_chars=1500)

    base_band = _de.resolve_recovery_band(order)
    if not base_band:
        raise _mr.MissingRoutingDecisionError(
            f"refusing debt routing for {order.get('card_key') or fam_u}: "
            "order has no scored band, capability_tier, or routing_decision"
        )
    routed = _mr.compute_routing_decision(
        card_key=str(order.get("card_key") or fam_u),
        family=fam_u,
        role="implementer",
        band=base_band,
        debt_ids=debt_ids,
    )
    t4_verification: dict[str, Any] | None = None
    if str(routed.get("tier") or "").upper() == "T4":
        t4_verification = _mr.verify_t4_gemini_xhigh_routing(routed)
        if not t4_verification["verified"]:
            raise _mr.InvalidRoutingAttributeError(
                f"T4 Gemini xhigh verification failed for {order.get('card_key') or fam_u}: {t4_verification['reason']}"
            )

    debt_hash = hashlib.sha256(",".join(debt_ids).encode("utf-8")).hexdigest()[:10]
    dispatched_path = orig_path.parent / ".debt-dispatched" / f"{orig_path.stem}-{debt_hash}.md"
    _atomic_write_text(dispatched_path, enriched_text)

    out_order: dict[str, Any] = {
        **order,
        "source_order_path": str(orig_path),
        "order_path": str(dispatched_path),
        "debt_ids": debt_ids,
        "debt_to_clear": section,
        "routing_decision": routed,
        "capability_tier": str(routed["effort"]),
        "effort": str(routed["effort"]),
        "band": str(routed["band"]),
    }
    if t4_verification is not None:
        out_order["t4_verification"] = t4_verification
    return out_order


@activity.defn(name="chief_feed_inspect_board")
async def chief_feed_inspect_board(family: str) -> dict[str, Any]:
    env_cfg = _cfg_mod.chief_feed_env()
    from . import kaneo_backlog as _kb

    fam_u = str(family or "").strip().upper()
    host = _kb.host_chief(fam_u)
    board = await inspect_chief_board_async(
        host,
        hold_dir=env_cfg["hold_dir"],
        disk_admission_cfg=_cfg_mod.disk_emergency_admission_env(),
    )
    if host == "CBDC" and board.get("chief_not_running"):
        started = await _ensure_chief_workflow("CBDC", "chief-cbdc")
        if started:
            board = await inspect_chief_board_async(
                host,
                hold_dir=env_cfg["hold_dir"],
                disk_admission_cfg=_cfg_mod.disk_emergency_admission_env(),
            )
    if host != fam_u and isinstance(board, dict):
        board = {**board, "family": fam_u, "host_chief": host}
        queued_raw = board.get("queued")
        queued = len(queued_raw) if isinstance(queued_raw, list) else int(queued_raw or 0)
        # A delegated family may place one order behind the host chief's running card.
        if not board.get("board_unreadable") and not board.get("held") and queued == 0:
            board["idle"] = True
        # Fair turns: a delegated card family that has no card of its own waiting on the host queue
        # may enqueue one, while the host queue stays bounded.
        queued_cards = [str(c).upper() for c in (board.get("queued_cards") or []) if c]
        own_waiting = any(card_owner_feed(c) == fam_u for c in queued_cards)
        if (
            not board.get("board_unreadable")
            and not board.get("held")
            and isinstance(board.get("queued_cards"), list)
            and not own_waiting
            and queued < DELEGATED_HOST_QUEUE_LIMIT
        ):
            board["idle"] = True
        board["family_held"] = _is_family_held(pathlib.Path(env_cfg["hold_dir"]), fam_u)
        if board["family_held"]:
            board["idle"] = False
            board["held"] = True
    return board


async def _ensure_chief_workflow(chief: str, task_queue: str) -> bool:
    """Start the long-lived chief-<CHIEF> ChiefWorkflow when it has never run (idempotent)."""
    try:
        cli = await _client_mod.connect()
        await cli.start_workflow(
            "ChiefWorkflow",
            {"chief": chief, "wip": 1, "queue": []},
            id=f"chief-{chief}",
            task_queue=task_queue,
        )
        return True
    except Exception as exc:  # already started by a concurrent tick, or Temporal unavailable
        return "already" in str(exc).lower()


@activity.defn(name="chief_feed_next_approved_order")
async def chief_feed_next_approved_order(
    family: str,
    board_seen_card_keys: list[str] | None = None,
    board_seen_attempt_keys: list[str] | None = None,
) -> dict[str, Any] | None:
    env_cfg = _cfg_mod.chief_feed_env()
    ledger = DurableFeedLedger(env_cfg["ledger_path"])
    board_cards: set[str] = set()
    board_attempts: set[str] = set()
    if board_seen_card_keys is None and board_seen_attempt_keys is None:
        board = await chief_feed_inspect_board(family)
        if board.get("board_unreadable") or not board.get("idle", False):
            return None
        board_cards = {str(c).strip().upper() for c in (board.get("seen_card_keys") or []) if c}
        board_attempts = {str(a).strip() for a in (board.get("seen_attempt_keys") or []) if a}
        board_history: dict[str, Any] = board if isinstance(board, dict) else {}
    else:
        board_cards = {str(c).strip().upper() for c in (board_seen_card_keys or []) if c}
        board_attempts = {str(a).strip() for a in (board_seen_attempt_keys or []) if a}
        board_history = {}

    from . import model_routing as _mr
    from . import quota_governor as _qg

    qstate = _qg.get_current_quota_state()
    in_red = isinstance(qstate, dict) and str(qstate.get("band") or "").upper() == _qg.BAND_RED

    skipped_attempts: set[str] = set()
    skipped_cards: set[str] = set()
    deferred_floored: dict[str, Any] | None = None
    quota_waiting_cards: set[str] = set()
    try:
        from . import quota_budget as _qb_wait
        quota_waiting_cards = _qb_wait.PgBudgetStore().waiting_cards(family=str(family).strip().upper(), window_minutes=180)
    except Exception:
        quota_waiting_cards = set()
    try:
        from . import quota_budget as _qb_pace
        # Pace waits are released from the chief queue; retry them like quota waits.
        quota_waiting_cards = set(quota_waiting_cards) | _qb_pace.PgBudgetStore().pace_waiting_cards(window_minutes=180)
    except Exception:
        pass
    # Outage requeue: cards marked pending are eligible again even though the ledger, the chief board
    # history and the idempotency store still remember their failed outage attempts. They are fed with a
    # fresh attempt key so the dispatcher does not replay the stored failure, and normal routing
    # (including the quota governor band caps) and per-family concurrency apply unchanged.
    requeue_pending = ledger.outage_requeue_pending()
    active_cards: set[str] = set()
    for group in ("queued", "running"):
        entries = board_history.get(group)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict):
                entry = entry.get("card_key") or entry.get("card") or ""
            if entry:
                active_cards.add(str(entry).strip().upper())
    requeue_cards = {c for c in requeue_pending if c not in active_cards}
    idem_store: dict[str, Any] = {}
    # Do not consume a feed tick on an attempt the dispatcher would only replay idempotently.
    vm_cfg = _cfg_mod.cfg().get("vm_dispatch") or {}
    if vm_cfg.get("enabled"):
        state_file = pathlib.Path(os.path.expanduser(str(vm_cfg.get("state_file") or "var/vm_dispatch/idempotency.json")))
        idem_store = dict(_vmd_mod._load_idempotency_store(state_file))
        skipped_attempts.update(str(k) for k in idem_store)
    for _ in range(50):
        seen_attempts_all = ledger.seen_attempt_keys() | ledger.skipped_unscored_attempt_keys() | board_attempts | skipped_attempts
        seen_cards_all = ledger.seen_card_keys() | board_cards | skipped_cards
        if quota_waiting_cards:
            seen_cards_all = (seen_cards_all - quota_waiting_cards) | skipped_cards
            seen_attempts_all = {
                a for a in seen_attempts_all
                if str(a).split(":", 1)[0].strip().upper() not in quota_waiting_cards
            } | skipped_attempts
        if requeue_cards:
            # Keep cards skipped during this tick (quota cap, budget wait, missing routing) unseen only
            # for the historical markers; otherwise the same skipped card is selected until the loop ends.
            eligible_requeue = requeue_cards - skipped_cards
            seen_cards_all = seen_cards_all - eligible_requeue
            seen_attempts_all = {a for a in seen_attempts_all
                                 if str(a).split(":", 1)[0].strip().upper() not in eligible_requeue}
        nxt = find_next_approved_order_for_family(
            family,
            orders_dir=env_cfg["orders_dir"],
            approvals_path=env_cfg["approvals_path"],
            hold_dir=env_cfg["hold_dir"],
            seen_attempt_keys=seen_attempts_all,
            seen_card_keys=seen_cards_all,
            order_hold_prefixes=tuple(env_cfg["order_hold_prefixes"]),
            approval_hold_phrases=tuple(env_cfg["approval_hold_phrases"]),
            held_cards=tuple(env_cfg["held_cards"]),
            released_cards=tuple(env_cfg["released_cards"]),
        )
        if nxt is None:
            if deferred_floored is not None:
                return deferred_floored
            return None
        nxt_card = str(nxt.get("card_key") or "").strip().upper()
        if nxt_card in quota_waiting_cards:
            nxt = {**nxt, "feed_retry": True}
        if nxt_card in requeue_cards:
            gen = int(requeue_pending[nxt_card].get("generation") or 1)
            base_attempt = str(nxt.get("attempt_key") or "")
            requeue_attempt = f"{base_attempt}:outage-requeue-{gen}"
            if requeue_attempt in idem_store or requeue_attempt in ledger.seen_attempt_keys():
                # Already dispatched once; never feed the same requeue attempt twice.
                ledger.consume_outage_requeue(nxt_card, requeue_attempt)
                requeue_cards.discard(nxt_card)
                skipped_cards.add(nxt_card)
                continue
            nxt = {**nxt, "attempt_key": requeue_attempt, "outage_requeue": True}
        try:
            enriched = attach_open_debt_to_approved_order(family, nxt)
            from .order_debt_floor import declared_floor, preserve_order_debt_floor, read_order
            order_file = enriched.get("order_path")
            if declared_floor(order_file):
                current_rd = enriched.get("routing_decision")
                if not isinstance(current_rd, dict) or not current_rd:
                    from . import debt_escalation as _de_floor
                    floor_band = _de_floor.resolve_recovery_band(enriched)
                    if not floor_band:
                        raise _mr.MissingRoutingDecisionError(
                            f"refusing declared debt routing for {nxt_card}: order has no scored band"
                        )
                    owner = re.search(r"(?im)^Family:\s*(\S+)", read_order(order_file))
                    current_rd = _mr.compute_routing_decision(
                        card_key=str(enriched.get("card_key") or family),
                        family=owner.group(1).strip().upper() if owner else str(family),
                        role=str(enriched.get("role") or "implementer"),
                        band=floor_band,
                        quota_band="RED" if in_red else None,
                    )
                preserved = preserve_order_debt_floor(current_rd, order_file)
                enriched = {
                    **enriched,
                    "routing_decision": preserved,
                    "capability_tier": str(preserved["effort"]),
                    "effort": str(preserved["effort"]),
                }
                if preserved.get("debt_ids"):
                    enriched["debt_ids"] = list(preserved["debt_ids"])
            rd_budget = enriched.get("routing_decision") if isinstance(enriched.get("routing_decision"), dict) else {}
            if rd_budget:
                from . import quota_budget as _qb
                verdict = _qb.evaluate_admission({**rd_budget, "family": rd_budget.get("family") or str(family), "card_key": rd_budget.get("card_key") or enriched.get("card_key")})
                if verdict.get("wait"):
                    # Pace waits are logged in quota_pace_events; they are not floored waits.
                    pace_wait = str(verdict.get("reason") or "").startswith("pace_")
                    try:
                        if not pace_wait:
                            _qb.PgBudgetStore().record_wait(
                                family=str(family),
                                card_key=str(enriched.get("card_key") or ""),
                                tier=str(verdict.get("tier") or ""),
                                band=str(verdict.get("band") or ""),
                                reason=str(verdict.get("reason") or ""),
                            )
                    except Exception:
                        pass
                    if deferred_floored is None and not pace_wait:
                        deferred_floored = enriched
                    ak = str(nxt.get("attempt_key") or "")
                    ck = str(nxt.get("card_key") or "").strip().upper()
                    if ak:
                        skipped_attempts.add(ak)
                    if ck:
                        skipped_cards.add(ck)
                    continue
            from .order_debt_floor import declared_floor as _declared_order_floor
            if in_red and not enriched.get("debt_ids") and not _declared_order_floor(enriched.get("order_path")):
                # Owner 19:08: in RED, keep families busy on T1/T2. Do not pause unfloored work.
                rd = enriched.get("routing_decision") if isinstance(enriched.get("routing_decision"), dict) else None
                if rd is None:
                    from . import debt_escalation as _de
                    base_band = _de.resolve_recovery_band(enriched)
                    if base_band:
                        rd = _mr.compute_routing_decision(
                            card_key=str(enriched.get("card_key") or family),
                            family=str(family),
                            role=str(enriched.get("role") or "implementer"),
                            band=base_band,
                            quota_band="RED",
                        )
                        enriched = {
                            **enriched,
                            "routing_decision": rd,
                            "capability_tier": str(rd["effort"]),
                            "effort": str(rd["effort"]),
                        }
                elif str(rd.get("quota_band") or "").upper() != "RED" or str(rd.get("tier") or "").upper() not in ("T1", "T2"):
                    # Re-score through the quota cap without debt so the tier is T1/T2.
                    base_band = str(rd.get("band") or enriched.get("band") or "").strip().upper()
                    if base_band in ("S1", "S2", "S3", "S4"):
                        rd = _mr.compute_routing_decision(
                            card_key=str(enriched.get("card_key") or family),
                            family=str(family),
                            role=str(rd.get("role") or "implementer"),
                            band=base_band,
                            quota_band="RED",
                        )
                        enriched = {
                            **enriched,
                            "routing_decision": rd,
                            "capability_tier": str(rd["effort"]),
                            "effort": str(rd["effort"]),
                        }
            return enriched
        except _mr.MissingRoutingDecisionError as exc:
            ck = str(nxt.get("card_key") or "").strip().upper()
            ak = str(nxt.get("attempt_key") or "")
            newly_skipped = ledger.record_skipped_unscored(card_key=ck, attempt_key=ak, reason="missing_scored_band")
            if newly_skipped:
                import logging as _logging
                _logging.getLogger(__name__).warning("skipping unroutable legacy order for %s (%s): %s", family, ck, exc)
            if ak:
                skipped_attempts.add(ak)
            if ck:
                skipped_cards.add(ck)
    return None


@activity.defn(name="chief_feed_enqueue_order")
async def chief_feed_enqueue_order(family: str, order: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.chief_feed_env()
    ledger = DurableFeedLedger(env_cfg["ledger_path"])
    return await enqueue_order_to_chief_async(family, order, ledger=ledger)


@activity.defn(name="ba_mvp_iteration_generate")
def ba_mvp_iteration_generate(payload: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.chief_feed_env()
    fam_u = str(payload.get("family") or "").strip().upper()
    from . import kaneo_backlog as _kb
    if _kb.is_delegated(fam_u):
        # Card families are fed from their Kaneo backlog cards, not from new BA increments.
        return {"status": "card_family_backlog_feed", "family": fam_u, "route_via_gate_a": False}
    from . import quota_governor as _qg
    qstate = _qg.get_current_quota_state()
    if isinstance(qstate, dict) and str(qstate.get("band") or "").upper() == _qg.BAND_RED:
        # RED pauses new BA increments for every family. Open gate debt is carried by the
        # family's next dispatched job; it does not justify drafting new increments, each of
        # which costs a Gate A review and later a chief run.
        return {
            "status": "paused_quota_red",
            "family": fam_u,
            "reason": "new feature sets paused during RED quota band",
            "route_via_gate_a": False,
        }
    refs_path = str(payload.get("ba_refs_path") or "").strip() or env_cfg["ba_refs_path"]
    explicit_roots = env_cfg.get("explicit_family_repo_roots") or {}
    sandbox_features_mode = bool(env_cfg.get("ba_features_dir_overridden")) and not payload.get("family_repo_root") and fam_u not in explicit_roots
    fam_repo_root = None if sandbox_features_mode else (payload.get("family_repo_root") or (env_cfg.get("family_repo_roots") or {}).get(fam_u))
    require_checkout = not sandbox_features_mode
    try:
        return generate_ba_mvp_iteration(
            family=fam_u,
            ba_refs_path=refs_path,
            intake_dir=env_cfg["orders_dir"],
            features_dir=env_cfg["ba_features_dir"],
            approvals_path=env_cfg["approvals_path"],
            require_kaneo=True,
            family_repo_root=fam_repo_root,
            require_family_checkout=require_checkout,
            exhausted_rework_budget_ledger=(
                DurableFeedLedger(env_cfg["ledger_path"]) if payload.get("exhausted_rework_fallback") is True else None
            ),
        )
    except Exception as exc:
        secret = _resolve_kaneo_api_key(env_cfg)
        return {
            "status": "failed",
            "family": fam_u,
            "error": _redact_error(f"{type(exc).__name__}: {exc}", secret),
            "route_via_gate_a": False,
        }


@workflow.defn(name="BaMvpIterationWorkflow")
class BaMvpIterationWorkflow:
    """Child workflow generating next BA MVP iteration (UC -> FS -> feature -> Gherkin -> Kaneo) back via Gate A."""

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "family": str(cfg.get("family") or ""),
            "ba_refs_path": str(cfg.get("ba_refs_path") or ""),
            "family_namespace": family_namespace(str(cfg.get("family") or "")),
            "route_via_gate_a": True,
        }
        if cfg.get("exhausted_rework_fallback") is True and workflow.patched("cap-rework-exhausted-ba-child-v1"):
            payload["exhausted_rework_fallback"] = True
        return await workflow.execute_activity(
            "ba_mvp_iteration_generate",
            payload,
            start_to_close_timeout=timedelta(minutes=5),
        )


@workflow.defn(name="ChiefFeedWorkflow")
class ChiefFeedWorkflow:
    """Native Temporal never-idle feed workflow with BA MVP-iteration fallback and queryable state."""

    def __init__(self) -> None:
        self._family: str = ""
        self._idle: bool = False
        self._last_dispatch: str = ""
        self._next_card: str = ""
        self._branch: str = "none"
        self._reason: str = ""
        self._ba_status: str = ""
        self._ba_error: str = ""
        self._seen_attempt_keys: set[str] = set()
        self._idle_signals: int = 0

    @workflow.signal
    def family_idle(self) -> None:
        self._idle_signals += 1

    @workflow.query
    def state(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "family": self._family,
            "idle": self._idle,
            "last_dispatch": self._last_dispatch,
            "next_card": self._next_card,
            "branch": self._branch,
        }
        if self._reason:
            out["reason"] = self._reason
        if self._ba_status:
            out["ba_status"] = self._ba_status
        if self._ba_error:
            out["ba_error"] = self._ba_error
        return out

    def _upsert_visibility(self) -> None:
        workflow.upsert_search_attributes(
            [
                FEED_IDLE_SA.value_set(self._idle),
                FEED_NEXT_CARD_SA.value_set(self._next_card or "none"),
                FEED_BRANCH_SA.value_set(self._branch),
            ]
        )

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        self._family = str(cfg.get("family") or "")
        self._seen_attempt_keys = {str(k) for k in (cfg.get("seen_attempt_keys") or []) if k}
        paused = bool(cfg.get("paused", False))
        if paused:
            self._branch = "none"
            self._upsert_visibility()
            return self.state()

        if workflow.patched("feed-missing-tier-reconcile-v1"):
            # Past routing refusals (legacy cards with no tier) are re-scored or sent for re-authoring once.
            try:
                await workflow.execute_activity(
                    "reconcile_missing_tier_refusals",
                    self._family,
                    start_to_close_timeout=timedelta(seconds=60),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
            except Exception:
                pass

        if workflow.patched("feed-kaneo-backlog-conversion-v1"):
            # Queued Kaneo cards without an intake order become Gate A drafts (Gate A stays non-blocking).
            try:
                conv = await workflow.execute_activity(
                    "chief_feed_convert_kaneo_backlog",
                    self._family,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
                self._converted = list((conv or {}).get("converted") or [])
            except Exception:
                self._converted = []

        board = await workflow.execute_activity(
            "chief_feed_inspect_board",
            self._family,
            start_to_close_timeout=timedelta(seconds=30),
        )
        if not isinstance(board, dict) or bool(board.get("board_unreadable", False)) or bool(board.get("chief_not_running", False)):
            self._idle = False
            self._branch = "none"
            self._reason = str(board.get("reason") or ("chief_workflow_not_running" if isinstance(board, dict) and board.get("chief_not_running") else "board_unreadable"))
            self._upsert_visibility()
            return self.state()

        running_raw = board.get("running")
        running = len(running_raw) if isinstance(running_raw, list) else int(running_raw or 0)
        queued_raw = board.get("queued")
        queued = len(queued_raw) if isinstance(queued_raw, list) else int(queued_raw or 0)
        held = bool(board.get("held", False))
        explicit_idle = (board["idle"] is True) if "idle" in board else (running == 0 and queued == 0)
        self._idle = bool(explicit_idle and running == 0 and queued == 0 and not held)
        if (
            workflow.patched("feed-kaneo-backlog-conversion-v1")
            and isinstance(board, dict)
            and board.get("host_chief")
            and not board.get("board_unreadable", False)
        ):
            # Delegated card family: one order may wait behind the host chief's running card.
            self._idle = bool(explicit_idle and queued == 0 and not held)
            if board.get("idle") is True and not held:
                # Fair turns decided by the inspect activity (deterministic for replay).
                self._idle = True

        if not self._idle or held:
            self._branch = "none"
            self._upsert_visibility()
            return self.state()

        has_board_history = "seen_card_keys" in board or "seen_attempt_keys" in board
        if has_board_history:
            nxt = await workflow.execute_activity(
                "chief_feed_next_approved_order",
                args=[
                    self._family,
                    list(board.get("seen_card_keys") or []),
                    list(board.get("seen_attempt_keys") or []),
                ],
                start_to_close_timeout=timedelta(seconds=30),
            )
        else:
            nxt = await workflow.execute_activity(
                "chief_feed_next_approved_order",
                self._family,
                start_to_close_timeout=timedelta(seconds=30),
            )

        if nxt is not None:
            attempt_key = str(nxt.get("attempt_key") or f"{nxt.get('card_key', '')}:1")
            if attempt_key in self._seen_attempt_keys:
                self._branch = "none"
                self._upsert_visibility()
                return self.state()
            self._seen_attempt_keys.add(attempt_key)
            self._next_card = str(nxt.get("card_key") or "")
            await workflow.execute_activity(
                "chief_feed_enqueue_order",
                args=[self._family, nxt],
                start_to_close_timeout=timedelta(seconds=30),
            )
            self._last_dispatch = attempt_key
            self._branch = "dispatch"
            self._upsert_visibility()
            return self.state()

        # Empty ready backlog -> BA MVP-iteration child workflow
        ba_res = await workflow.execute_child_workflow(
            BaMvpIterationWorkflow.run,
            {"family": self._family, "ba_refs_path": str(cfg.get("ba_refs_path") or "")},
            id=f"ba-mvp-{self._family.lower()}-{workflow.uuid4().hex[:8]}",
        )
        ba_status = str((ba_res or {}).get("status") or "failed")
        self._ba_status = ba_status
        if ba_status in ("submitted_to_gate_a", "pending_ba_draft_exists"):
            self._next_card = str((ba_res or {}).get("card_key") or "")
            self._branch = "ba-iteration"
        elif ba_status == "ba_open_pr_cap_reached" and workflow.patched("cap-reached-rework-v1"):
            try:
                rw = await workflow.execute_activity(
                    "chief_feed_cap_rework_intake",
                    {"family": self._family, "ba_refs_path": str(cfg.get("ba_refs_path") or "")},
                    start_to_close_timeout=timedelta(minutes=3),
                    schedule_to_close_timeout=timedelta(minutes=4),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            except Exception as exc:
                rw = {"status": "cap_rework_failed", "error": str(exc)}
            rw_status = str((rw or {}).get("status") or "failed")
            self._ba_status = rw_status
            if rw_status in ("submitted_to_gate_a", "cap_rework_pending_gate_a"):
                self._next_card = str((rw or {}).get("card_key") or "")
                self._branch = "cap-rework"
                self._ba_error = ""
            elif rw_status == "cap_rework_no_eligible_pr" and workflow.patched("cap-rework-exhausted-ba-fallback-v1"):
                fallback = await workflow.execute_child_workflow(
                    BaMvpIterationWorkflow.run,
                    {
                        "family": self._family,
                        "ba_refs_path": str(cfg.get("ba_refs_path") or ""),
                        "exhausted_rework_fallback": True,
                    },
                    id=f"ba-mvp-{self._family.lower()}-{workflow.uuid4().hex[:8]}",
                )
                fb_status = str((fallback or {}).get("status") or "failed")
                self._ba_status = fb_status
                if fb_status in ("submitted_to_gate_a", "pending_ba_draft_exists"):
                    self._next_card = str((fallback or {}).get("card_key") or "")
                    self._branch = "ba-iteration"
                    self._ba_error = ""
                else:
                    self._next_card = ""
                    self._ba_error = str((fallback or {}).get("error") or fb_status)
                    self._branch = "none"
            else:
                self._next_card = ""
                self._ba_error = str((rw or {}).get("error") or rw_status)
                self._branch = "none"
        else:
            self._next_card = ""
            self._ba_error = str((ba_res or {}).get("error") or "ba_generation_failed")
            self._branch = "none"
        self._upsert_visibility()
        return self.state()


_CAP_TIER_EFFORT = {"T1": "low", "T2": "medium", "T3": "high", "T4": "xhigh"}
_CAP_TIER_PREBUMP_BAND = {"T2": "S1", "T3": "S2", "T4": "S3"}


def _cap_tier_index(tier: str) -> int:
    order = ("T1", "T2", "T3", "T4")
    t = str(tier or "").strip().upper()
    return order.index(t) if t in order else -1


def score_cap_rework_band(reasons: list[str] | None) -> tuple[str, str]:
    """Score a rework band from the PR's recorded Gate B reasons. Never returns an unscored default."""
    rs = {str(r).strip().lower() for r in (reasons or []) if str(r).strip()}
    points = 1  # rebase onto main is always in scope
    notes = ["rebase"]
    if "ci_failed" in rs:
        points += 1
        notes.append("ci_failed")
    if "not_mergeable" in rs:
        points += 1
        notes.append("not_mergeable")
    if len(rs) >= 3:
        points += 1
        notes.append("gate_findings=" + str(len(rs)))
    band = "S" + str(min(4, max(1, points)))
    return band, ",".join(notes)


def _load_cap_state(path: pathlib.Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_cap_state(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _latest_gate_b_reasons(repo: str, pr_number: int, decisions_path: pathlib.Path | None = None) -> list[str]:
    path = decisions_path or pathlib.Path("var/gate-b/decisions.json")
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    prefix = repo + "#" + str(int(pr_number)) + "@"
    latest: dict[str, Any] | None = None
    latest_at = ""
    if isinstance(data, dict):
        for key, val in data.items():
            if not str(key).startswith(prefix) or not isinstance(val, dict):
                continue
            stamp = str(val.get("decided_at") or val.get("updated_at") or key)
            if latest is None or stamp >= latest_at:
                latest = val
                latest_at = stamp
    if not latest:
        return []
    reasons = latest.get("reasons") or []
    return [str(r) for r in reasons if str(r).strip()]


def _family_mapping_fields(intake_dir: pathlib.Path, family: str) -> dict[str, str]:
    fam_l = family.lower()
    found: dict[str, str] = {}
    if intake_dir.is_dir():
        files = sorted(intake_dir.glob("ba-mvp-" + fam_l + "-*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files:
            if p.name.endswith(".card.md") or _other_architecture_draft(p, fam_l):
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            for field in ("UseCaseId", "FeatureSetId", "FeatureId", "Gherkin", "ChoreographyRef"):
                m = re.search(r"(?im)^" + field + r":\s*(\S+)", text)
                if m and field not in found:
                    found[field] = m.group(1).strip()
            if {"UseCaseId", "FeatureSetId", "FeatureId"} <= set(found):
                break
    return found


def _cap_budget_key(family: str, repo: str, pr_number: Any) -> str:
    return f"{str(family).strip().upper()}|{str(repo).strip()}|{int(pr_number)}"


def _cap_order_fields(path: pathlib.Path) -> dict[str, str]:
    fields: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return fields
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key in {"Card", "Family", "Repository", "RoutingTier", "ReworkPr", "ReworkHead"}:
            fields.setdefault(key, value.strip())
    return fields


def _migrate_cap_budget(family: str, repo: str, out_dir: pathlib.Path, fam_state: Mapping[str, Any],
                        ledger: DurableFeedLedger) -> dict[str, Any]:
    """Seed the durable per-PR budget from earlier orders and the legacy compatibility state."""
    budgets = ledger.rework_budgets()
    changed: dict[str, Any] = {}

    def add(pr: Any, card: Any, tier: Any, head: Any, status: str = "dispatched") -> None:
        try:
            num = int(pr)
        except (TypeError, ValueError):
            return
        card_s = str(card or "").strip().upper()
        key = _cap_budget_key(family, repo, num)
        entry = budgets.get(key)
        if entry is None:
            entry = {"family": family, "repo": repo, "pr_number": num, "attempts": [], "status": "dispatched"}
            budgets[key] = entry
            changed[key] = entry
        attempts = entry.setdefault("attempts", [])
        if card_s and not any(str(a.get("card_key") or "").upper() == card_s for a in attempts):
            attempts.append({"card_key": card_s, "tier": str(tier or "T3").upper(), "head_sha": str(head or "")})
            changed[key] = entry
        if status == "exhausted" and entry.get("status") != "exhausted":
            entry["status"] = "exhausted"
            entry["debt_recorded"] = True  # legacy feed recorded debt before marking the PR exhausted
            changed[key] = entry

    paths = sorted(out_dir.glob("cap-rework-*.md")) if out_dir.is_dir() else []
    debt_dir = out_dir / ".debt-dispatched"
    if debt_dir.is_dir():
        paths.extend(sorted(debt_dir.glob("cap-rework-*.md")))
    for path in paths:
        if path.name.endswith(".card.md") or not path.is_file():
            continue
        f = _cap_order_fields(path)
        if f.get("Family", "").upper() == family and f.get("Repository") == repo:
            add(f.get("ReworkPr"), f.get("Card"), f.get("RoutingTier"), f.get("ReworkHead"))

    for num, rec in (fam_state.get("prs") or {}).items():
        if isinstance(rec, Mapping):
            add(num, rec.get("card_key"), rec.get("tier"), rec.get("head_sha"), str(rec.get("status") or "dispatched"))
    pending = fam_state.get("pending")
    if isinstance(pending, Mapping):
        add(pending.get("pr_number"), pending.get("card_key"), pending.get("tier"), pending.get("head_sha"))
    if changed:
        ledger.save_rework_budgets(changed)
    return budgets


def _cap_outcome_matches(rec: Any, family: str, pending: Mapping[str, Any]) -> bool:
    if not isinstance(rec, Mapping):
        return False
    rec_family = str(rec.get("family") or "").strip().upper()
    if rec_family and rec_family != family:
        return False
    card = str(pending.get("card_key") or "").strip().upper()
    rec_card = str(rec.get("card_key") or "").strip().upper()
    if rec_card:
        return bool(card) and rec_card == card
    order = pathlib.Path(str(rec.get("order") or "")).name
    stem = pathlib.Path(str(pending.get("order_path") or "")).stem
    if not order or not stem:
        return False
    return order == stem + ".md" or re.fullmatch(re.escape(stem) + r"-[0-9a-f]+\.md", order) is not None


_CAP_TERMINAL_STATUSES = {"ok", "done", "failed", "timeout", "timed_out", "error", "cancelled", "canceled", "skipped_duplicate"}


def read_cap_rework_outcome(family: str, pending: Mapping[str, Any], env_cfg: Mapping[str, Any]) -> dict[str, Any] | None:
    """Find a pending rework card's actual outcome in Temporal, the dispatch ledger, or agy result files."""
    fam_u = family.strip().upper()
    card = str(pending.get("card_key") or "").strip().upper()
    candidates: list[tuple[str, Mapping[str, Any]]] = []
    try:
        qfn = _RUNTIME_HOOKS.get("board_querier") or _default_board_querier
        board = qfn(f"chief-{fam_u}")
    except Exception:
        board = None
    if isinstance(board, Mapping):
        for group in ("queued", "running"):
            values = board.get(group)
            if isinstance(values, list):
                for item in values:
                    item_card = str(item.get("card_key") or item.get("card") or "") if isinstance(item, Mapping) else str(item)
                    if item_card.strip().upper() == card:
                        return {"status": "active", "source": "temporal"}
        for item in board.get("vm_dispatches") or []:
            if isinstance(item, Mapping):
                candidates.append(("temporal", item))

    vcfg = _cfg_mod.cfg().get("vm_dispatch") or {}
    dispatch_path = pathlib.Path(_cfg_mod._abs(str(vcfg.get("state_file") or "var/vm_dispatch/idempotency.json")))
    if dispatch_path.is_file():
        data = _vmd_mod._load_idempotency_store(dispatch_path)
        if isinstance(data, Mapping):
            for item in data.values():
                if isinstance(item, Mapping):
                    candidates.append(("dispatch", item))

    def terminal(items: list[tuple[str, Mapping[str, Any]]]) -> dict[str, Any] | None:
        found: dict[str, Any] | None = None
        for source, item in items:
            status = str(item.get("status") or "").strip().lower()
            if status in _CAP_TERMINAL_STATUSES and _cap_outcome_matches(item, fam_u, pending):
                result = item.get("result")
                structured = result.get("structured_output") if isinstance(result, Mapping) else None
                if not isinstance(structured, Mapping):
                    structured = item.get("structured_output") if isinstance(item.get("structured_output"), Mapping) else {}
                # Prefer a structured result matching the card; stale conversation output must not leak across cards.
                structured_card = str(structured.get("card") or card).strip().upper()
                detail = ""
                if structured_card == card:
                    detail = str(structured.get("blocked_reason") or "")
                    if not detail and str(structured.get("status") or "") in {"blocked", "failed", "needs_decision"}:
                        detail = str(structured.get("summary") or "")
                found = {
                    "status": status,
                    "source": source,
                    "attempt_key": str(item.get("attempt_key") or ""),
                    "detail": _mask_text(detail)[:500],
                }
        return found

    outcome = terminal(candidates)
    # Prefer the dispatch record, which includes the latest recovery attempt.
    dispatch_outcome = terminal([c for c in candidates if c[0] == "dispatch"])
    if dispatch_outcome is not None:
        return dispatch_outcome
    if outcome is not None:
        return outcome

    result_dir = pathlib.Path(_cfg_mod._abs(str(vcfg.get("result_dir") or "~/grok-handover/var/agy-results")))
    if not result_dir.is_dir():
        return None
    # agy result filenames start with the family and a sortable timestamp.
    files = sorted(result_dir.glob(f"{fam_u}-*.json"), reverse=True)
    stem = pathlib.Path(str(pending.get("order_path") or "")).stem
    for path in files:
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
            if stem not in raw and card not in raw:
                continue
            item = json.loads(raw)
        except (OSError, ValueError):
            continue
        found = terminal([("agy_result", item)]) if isinstance(item, Mapping) else None
        if found is not None:
            return found
    return None


def reconcile_cap_rework_pending(family: str, pending: Mapping[str, Any], *, ledger: DurableFeedLedger,
                                 outcome_reader: Callable[[str, Mapping[str, Any]], dict[str, Any] | None] | None,
                                 timeout_s: float | None) -> dict[str, Any] | None:
    fam_u = family.strip().upper()
    card = str(pending.get("card_key") or "").strip().upper()
    outcome = outcome_reader(fam_u, pending) if outcome_reader is not None else None
    if outcome and outcome.get("status") == "active":
        return {"status": "active"}
    if outcome and str(outcome.get("status") or "").lower() in _CAP_TERMINAL_STATUSES:
        attempt = str(outcome.get("attempt_key") or f"{card}:reconciled")
        ledger.record(card_key=card, attempt_key=attempt)
        return dict(outcome)
    if timeout_s is not None and timeout_s > 0:
        created = pending.get("created_at")
        if created is None:
            path = pathlib.Path(str(pending.get("order_path") or ""))
            try:
                created = path.stat().st_mtime
            except OSError:
                created = None
        if created is None or time.time() - float(created) >= float(timeout_s):
            ledger.record(card_key=card, attempt_key=f"{card}:rework-timeout")
            return {"status": "timeout", "source": "pending_timeout", "detail": f"pending rework timed out after {int(timeout_s)}s"}
    return None


def _cap_budget_exhausted(entry: Mapping[str, Any] | None) -> bool:
    if not entry:
        return False
    if str(entry.get("status") or "") == "exhausted":
        return True
    attempts = list(entry.get("attempts") or [])
    return any(_cap_tier_index(str(a.get("tier") or "")) >= 3 for a in attempts) or len(attempts) >= 2


def _cap_fallback_increment(fam_meta: Mapping[str, Any], family: str, used: set[str],
                            used_keys: set[tuple[str, str, str]]) -> dict[str, Any] | None:
    """Create a distinct follow-up scope only when the capped family has exhausted every open PR's rework."""
    valid = []
    for inc in fam_meta.get("increments") or []:
        if not isinstance(inc, dict):
            continue
        ids = [str(inc.get(k) or "").strip() for k in ("use_case_id", "feature_set_id", "feature_id")]
        if all(ids) and not any("unmapped" in x.lower() for x in ids):
            valid.append(inc)
    if not valid:
        return None
    themes = [
        ("idempotency", "idempotent handling of repeated requests"),
        ("audit trail", "auditable state transitions"),
        ("input validation", "validation of malformed input"),
        ("concurrency", "safe handling of concurrent updates"),
        ("recovery", "recovery from transient downstream failures"),
        ("observability", "observable failures and operational diagnostics"),
    ]
    n = 1
    while True:
        base = valid[(n - 1) % len(valid)]
        theme, description = themes[((n - 1) // len(valid)) % len(themes)]
        base_slug = str(base.get("slug") or base.get("feature_id") or family).strip().lower().replace("-", "_")
        slug = f"{base_slug}_followup_{n}"
        suffix = f" (follow-up {n})"
        title = f"{str(base.get('title') or family).strip()}: {theme}{suffix}"
        key = ba_increment_dedupe_key(family, str(base["feature_id"]), title)
        if f"{slug}.feature" not in used and key not in used_keys:
            out = dict(base)
            out.update({
                "slug": slug,
                "title": title,
                "happy_scenario": f"The service provides {description} for {str(base.get('title') or family).strip()}",
            })
            return out
        n += 1



def plan_cap_rework_intake(
    family: str,
    *,
    repo: str,
    open_prs: list[Mapping[str, Any]],
    intake_dir: str | pathlib.Path,
    state_path: str | pathlib.Path,
    dispatched_cards: set[str] | None = None,
    gate_b_reasons: Mapping[str, list[str]] | None = None,
    family_has_open_debt: bool = False,
    open_debts: list[Mapping[str, Any]] | None = None,
    kaneo_creator: Callable[..., dict[str, Any]] | None = None,
    debt_recorder: Callable[..., Any] | None = None,
    kaneo_project: str | None = None,
    budget_ledger: DurableFeedLedger | None = None,
    outcome_reader: Callable[[str, Mapping[str, Any]], dict[str, Any] | None] | None = None,
    pending_timeout_s: float | None = None,
) -> dict[str, Any]:
    """Write one Gate A intake rework order for the family's oldest eligible open PR."""
    from . import model_routing as _mr

    fam_u = str(family or "").strip().upper()
    out_dir = pathlib.Path(intake_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    st_path = pathlib.Path(state_path)
    state = _load_cap_state(st_path)
    fam_state = dict(state.get(fam_u) or {})
    prs_state: dict[str, Any] = dict(fam_state.get("prs") or {})
    dispatched = {str(c).strip().upper() for c in (dispatched_cards or set()) if str(c).strip()}

    budgets: dict[str, Any] = {}
    if budget_ledger is not None:
        budgets = _migrate_cap_budget(fam_u, repo, out_dir, fam_state, budget_ledger)

    pending = fam_state.get("pending") if isinstance(fam_state.get("pending"), dict) else None
    if pending:
        pcard = str(pending.get("card_key") or "").strip().upper()
        ppath = pathlib.Path(str(pending.get("order_path") or ""))
        reconciled = None
        if budget_ledger is not None and pcard:
            reconciled = reconcile_cap_rework_pending(
                fam_u, pending, ledger=budget_ledger, outcome_reader=outcome_reader,
                timeout_s=pending_timeout_s,
            )
            if reconciled and reconciled.get("status") != "active":
                dispatched.add(pcard)
        if budget_ledger is not None and pcard and (not reconciled or reconciled.get("status") != "active") and not ppath.is_file():
            # A missing order without a recorded outcome still consumed its reserved attempt.
            budget_ledger.record(card_key=pcard, attempt_key=f"{pcard}:missing-order")
            dispatched.add(pcard)
        if reconciled and reconciled.get("status") != "active":
            key = _cap_budget_key(fam_u, repo, pending.get("pr_number"))
            entry = budgets.get(key)
            if entry is not None:
                entry["last_outcome"] = {
                    "card_key": pcard,
                    "status": str(reconciled.get("status") or ""),
                    "source": str(reconciled.get("source") or ""),
                    "detail": str(reconciled.get("detail") or ""),
                }
                budget_ledger.save_rework_budgets({key: entry})
        if reconciled and reconciled.get("status") == "active":
            return {
                "status": "cap_rework_pending_gate_a",
                "family": fam_u,
                "card_key": pcard,
                "pr_number": pending.get("pr_number"),
                "order_path": str(ppath),
                "route_via_gate_a": True,
            }
        if pcard and pcard not in dispatched and ppath.is_file():
            return {
                "status": "cap_rework_pending_gate_a",
                "family": fam_u,
                "card_key": pcard,
                "pr_number": pending.get("pr_number"),
                "order_path": str(ppath),
                "route_via_gate_a": True,
            }
        if pcard and pcard in dispatched:
            rec = dict(prs_state.get(str(pending.get("pr_number"))) or {})
            rec.update({
                "head_sha": pending.get("head_sha"),
                "tier": pending.get("tier"),
                "card_key": pcard,
                "status": "dispatched",
            })
            prs_state[str(pending.get("pr_number"))] = rec
        fam_state.pop("pending", None)

    ranked = sorted(
        [dict(p) for p in open_prs if isinstance(p, Mapping) and p.get("number") is not None],
        key=lambda p: (str(p.get("createdAt") or ""), int(p.get("number") or 0)),
    )
    chosen: dict[str, Any] | None = None
    target_tier = ""
    score_note = ""
    base_tier = ""
    tiers = ("T1", "T2", "T3", "T4")
    for pr in ranked:
        num = str(int(pr["number"]))
        head = str(pr.get("headRefOid") or pr.get("head_sha") or "")
        prev = prs_state.get(num) if isinstance(prs_state.get(num), dict) else None
        reasons = []
        if gate_b_reasons and num in gate_b_reasons:
            reasons = list(gate_b_reasons.get(num) or [])
        band, score_note = score_cap_rework_band(reasons)
        base = _mr.compute_routing_decision(
            card_key=fam_u + "-CAP",
            family=fam_u,
            role="implementer",
            band=band,
        )
        base_tier = str(base.get("tier") or "")
        scored_target_idx = min(3, max(2, _cap_tier_index(base_tier) + 1))
        key = _cap_budget_key(fam_u, repo, num)
        entry = budgets.get(key) if budget_ledger is not None else None
        if budget_ledger is None and prev and str(prev.get("status") or "") in {"dispatched", "failed", "exhausted"}:
            entry = {
                "family": fam_u, "repo": repo, "pr_number": int(num),
                "attempts": [{"card_key": prev.get("card_key"), "tier": prev.get("tier"), "head_sha": prev.get("head_sha")}],
                "status": prev.get("status"),
                "debt_recorded": str(prev.get("status")) == "exhausted",
            }
        if entry:
            attempts = list(entry.get("attempts") or [])
            if _cap_budget_exhausted(entry):
                if not entry.get("debt_recorded"):
                    last = attempts[-1] if attempts else {}
                    details = [str(r) for r in reasons]
                    outcome = entry.get("last_outcome") or {}
                    if outcome:
                        details.append("last rework outcome=" + str(outcome.get("status") or ""))
                        if outcome.get("detail"):
                            details.append(str(outcome["detail"]))
                    if not details:
                        details.append("rework budget exhausted; PR remains open")
                    if debt_recorder is not None:
                        debt_recorder(
                            family=fam_u,
                            repo=repo,
                            card_key=str(last.get("card_key") or fam_u),
                            gate="gate_b",
                            finding="cap_rework_exhausted_top_tier pr#" + num + " head " + head[:12] + "; reasons: " + "; ".join(details),
                            severity="major",
                            src_ref=repo + "#" + num,
                        )
                    entry["debt_recorded"] = debt_recorder is not None
                entry["status"] = "exhausted"
                if budget_ledger is not None and budgets.get(key) is not None:
                    current = budget_ledger.rework_budgets().get(key)
                    if current != entry:
                        budget_ledger.save_rework_budgets({key: entry})
                last_card = (attempts[-1].get("card_key") if attempts else "") or ""
                prs_state[num] = {
                    "head_sha": head,
                    "tier": str((attempts[-1].get("tier") if attempts else "") or "T4"),
                    "card_key": last_card,
                    "status": "exhausted",
                }
                continue
            if attempts:
                scored_target_idx = 3
        chosen = pr
        target_tier = tiers[scored_target_idx]
        break

    fam_state["prs"] = prs_state
    state[fam_u] = fam_state
    if chosen is None:
        _save_cap_state(st_path, state)
        return {
            "status": "cap_rework_no_eligible_pr",
            "family": fam_u,
            "error": "no eligible open PR remains for cap rework",
            "route_via_gate_a": False,
        }

    effort = _CAP_TIER_EFFORT[target_tier]
    routed = _mr.resolve_routing_for_capability_tier(
        card_key=fam_u + "-CAP",
        family=fam_u,
        capability_tier=effort,
    )
    model = str(routed.get("concrete_model") or routed.get("model") or "")
    if "neon" not in model and "carbon" not in model:
        raise _mr.InvalidRoutingAttributeError("cap rework routed outside neon/carbon: " + model)

    creator = kaneo_creator or _RUNTIME_HOOKS.get("kaneo_creator") or create_kaneo_ba_card
    title = fam_u + " cap rework PR #" + str(int(chosen["number"])) + ": rebase, fix CI, clear Gate B debt"
    created = allocate_unique_card_key(
        creator,
        family=fam_u,
        project=str(kaneo_project or fam_u),
        title=title,
        description=title,
        intake_dir=out_dir,
        check_kaneo=getattr(creator, "_live_kaneo", False),
    )
    card_key = str(created.get("card_key") or "").strip().upper()
    task_id = str(created.get("task_id") or "").strip()
    if not re.fullmatch(r"[A-Z][A-Z0-9]*-[1-9][0-9]*", card_key):
        raise RuntimeError("Kaneo creator returned invalid card key " + repr(card_key))

    mapping = _family_mapping_fields(out_dir, fam_u)
    uc = mapping.get("UseCaseId") or "unmapped"
    fs = mapping.get("FeatureSetId") or "unmapped"
    fi = mapping.get("FeatureId") or "unmapped"
    gherkin = mapping.get("Gherkin") or ("features/" + fam_u.lower() + "/cap-rework.feature")
    branch = str(chosen.get("headRefName") or "")
    head = str(chosen.get("headRefOid") or "")
    num = int(chosen["number"])
    if open_debts is not None:
        from .debt_scope import DebtScope
        family_has_open_debt = bool(DebtScope(
            repo=str(repo), card=str(chosen.get("card_key") or ""), prs=[int(chosen["number"])]
        ).filter(open_debts))
    if family_has_open_debt:
        band_line = _CAP_TIER_PREBUMP_BAND.get(target_tier, "S3")
    else:
        band_line = {"T1": "S1", "T2": "S2", "T3": "S3", "T4": "S4"}[target_tier]
    stem = "cap-rework-" + fam_u.lower() + "-pr" + str(num) + "-" + card_key.lower()
    order_path = out_dir / (stem + ".md")
    card_path = out_dir / (stem + ".card.md")
    lines = [
        "ORDERS v2",
        "Card: " + card_key,
        "Family: " + fam_u,
        "Repository: " + repo,
        "Branch: " + branch,
        "Band: " + band_line,
        "CapabilityTier: " + effort,
        "Effort: " + effort,
        "Model: " + model,
        "RoutingTier: " + target_tier,
        "DebtEscalation: true",
        "UseCaseId: " + uc,
        "FeatureSetId: " + fs,
        "FeatureId: " + fi,
        "Gherkin: " + gherkin,
        "Spec: " + card_path.name,
    ]
    if task_id:
        lines.append("TaskId: " + task_id)
    lines.extend([
        "ReworkPr: " + str(num),
        "ReworkHead: " + head,
        "Scope: Cap-reached rework for oldest open PR #" + str(num) + " (" + repo + "#" + str(num) + ", branch " + branch + ", head " + head[:12] + "). Fetch origin/main, rebase the PR branch onto origin/main, fix failing CI, and clear this PR's Gate B debt and findings (independent audit, coverage, manifest, open blockers). Push the updated branch to the same PR. Do not open a new PR.",
        "Gates: 0 tests deleted/skipped/weakened; coverage >= 85%; free self-hosted CI; PR only, no merge/deploy/restart.",
        "RoutingRationale: scored band from Gate B reasons (" + score_note + "); base tier " + base_tier + "; debt escalation target " + target_tier + " " + model + "/" + effort + ".",
        "",
    ])
    card_lines = [
        "# " + card_key + ": " + title,
        "",
        "- Card: " + card_key,
        "- Family: " + fam_u,
        "- Repository: " + repo,
        "- UseCaseId: " + uc,
        "- FeatureSetId: " + fs,
        "- FeatureId: " + fi,
        "- Gherkin: " + gherkin,
        "",
        "@" + card_key + " @cap-rework",
        "Feature: " + title,
        "  Scenario: Oldest open PR #" + str(num) + " is rebased and its Gate B findings are cleared",
        "    Given open PR #" + str(num) + " is the oldest open pull request for " + fam_u,
        "    When the chief rebases it onto main, fixes failing CI, and clears Gate B debt",
        "    Then the same pull request is updated and no new pull request is opened",
        "",
    ]
    order_path.write_text("\n".join(lines), encoding="utf-8")
    card_path.write_text("\n".join(card_lines), encoding="utf-8")
    fam_state["pending"] = {
        "pr_number": num,
        "card_key": card_key,
        "head_sha": head,
        "tier": target_tier,
        "order_path": str(order_path),
    }
    if budget_ledger is not None:
        fam_state["pending"]["created_at"] = time.time()
        key = _cap_budget_key(fam_u, repo, num)
        budgets = budget_ledger.rework_budgets()
        entry = budgets.get(key) or {"family": fam_u, "repo": repo, "pr_number": num, "attempts": [], "status": "dispatched"}
        entry["attempts"].append({"card_key": card_key, "tier": target_tier, "head_sha": head})
        entry["status"] = "dispatched"
        budget_ledger.save_rework_budgets({key: entry})
    state[fam_u] = fam_state
    _save_cap_state(st_path, state)
    uplift = max(0, _cap_tier_index(target_tier) - _cap_tier_index(base_tier))
    return {
        "status": "submitted_to_gate_a",
        "family": fam_u,
        "card_key": card_key,
        "pr_number": num,
        "order_path": str(order_path),
        "tier": target_tier,
        "effort": effort,
        "model": model,
        "base_tier": base_tier,
        "tier_uplift": uplift,
        "route_via_gate_a": True,
    }


def _fetch_open_prs_with_heads(repo: str) -> list[dict[str, Any]]:
    env = dict(os.environ)
    if not env.get("GH_TOKEN"):
        tok_script = pathlib.Path("/opt/agent-host/bin/gh-app-token.sh")
        if tok_script.is_file():
            tok_proc = subprocess.run([str(tok_script)], capture_output=True, text=True, timeout=15, shell=False, check=False)
            if tok_proc.returncode == 0 and tok_proc.stdout.strip():
                env["GH_TOKEN"] = tok_proc.stdout.strip()
    proc = subprocess.run(
        ["gh", "pr", "list", "-R", str(repo), "--state", "open", "--limit", "100", "--json", "number,title,headRefName,headRefOid,createdAt"],
        capture_output=True,
        text=True,
        timeout=30,
        shell=False,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError("gh pr list failed for " + str(repo) + ": rc=" + str(proc.returncode))
    data = json.loads(proc.stdout or "[]")
    return [dict(x) for x in data if isinstance(x, dict)]


@activity.defn(name="chief_feed_cap_rework_intake")
def chief_feed_cap_rework_intake(payload: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.chief_feed_env()
    fam_u = str(payload.get("family") or "").strip().upper()
    refs_path = str(payload.get("ba_refs_path") or "").strip() or env_cfg["ba_refs_path"]
    refs = yaml.safe_load(pathlib.Path(_resolve_ba_refs_path(refs_path)).read_text(encoding="utf-8"))
    fam_meta = ((refs or {}).get("families") or {}).get(fam_u) or {}
    repo = str(fam_meta.get("repo") or "").strip()
    if not repo:
        return {"status": "cap_rework_repo_unresolved", "family": fam_u, "error": "repo unresolved for " + fam_u}
    open_prs = _fetch_open_prs_with_heads(repo)
    reasons: dict[str, list[str]] = {}
    for pr in open_prs:
        reasons[str(int(pr["number"]))] = _latest_gate_b_reasons(repo, int(pr["number"]))
    from . import debt_escalation as _de
    store = _de.open_debt_store()
    open_debts = store.open_debt_for(family=fam_u, repo=repo)
    open_debts, _debt_sel = _select_dispatch_debt(list(open_debts))
    ledger = DurableFeedLedger(env_cfg["ledger_path"])
    dispatched = set(ledger.seen_card_keys())
    return plan_cap_rework_intake(
        fam_u,
        repo=repo,
        open_prs=open_prs,
        intake_dir=env_cfg["orders_dir"],
        state_path=pathlib.Path(env_cfg["hold_dir"]) / "cap-rework-state.json",
        dispatched_cards=dispatched,
        gate_b_reasons=reasons,
        family_has_open_debt=bool(open_debts),
        open_debts=open_debts,
        debt_recorder=store.record_debt,
        kaneo_project=str(fam_meta.get("kaneo_project") or fam_u.split("-", 1)[0]).strip().upper(),
        budget_ledger=ledger,
        outcome_reader=lambda fam, pending: read_cap_rework_outcome(fam, pending, env_cfg),
        pending_timeout_s=float(env_cfg.get("cap_rework_pending_timeout_s", 7200)),
    )


@activity.defn(name="chief_feed_convert_kaneo_backlog")
def chief_feed_convert_kaneo_backlog(family: str) -> dict[str, Any]:
    """Turn queued Kaneo cards of this family that have no intake order into Gate A order drafts."""
    from . import kaneo_backlog as _kb

    env_cfg = _cfg_mod.chief_feed_env()
    fam_u = str(family or "").strip().upper()
    quota_band = None
    try:
        from . import quota_governor as _qg

        qstate = _qg.get_current_quota_state()
        if isinstance(qstate, dict) and qstate.get("band"):
            quota_band = str(qstate.get("band")).upper()
    except Exception:
        quota_band = None
    ledger = DurableFeedLedger(env_cfg["ledger_path"])
    try:
        return _kb.convert_backlog_cards(
            fam_u,
            orders_dir=env_cfg["orders_dir"],
            approvals_path=env_cfg["approvals_path"],
            seen_card_keys=ledger.seen_card_keys(),
            quota_band=quota_band if quota_band in ("GREEN", "AMBER", "RED") else None,
        )
    except Exception as exc:  # conversion failure never blocks dispatch of approved orders
        return {"status": "conversion_failed", "family": fam_u, "error": _redact_error(f"{type(exc).__name__}: {exc}")[:300]}
