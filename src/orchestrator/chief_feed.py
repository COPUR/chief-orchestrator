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
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import SearchAttributeKey

with workflow.unsafe.imports_passed_through():
    import asyncio
    import inspect
    import os
    import time
    import urllib.error
    import urllib.request
    import yaml
    from temporalio.client import Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec, ScheduleSpec, ScheduleState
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

FEED_IDLE_SA = SearchAttributeKey.for_bool("FeedIdle")
FEED_NEXT_CARD_SA = SearchAttributeKey.for_keyword("FeedNextCard")
FEED_BRANCH_SA = SearchAttributeKey.for_keyword("FeedBranch")

_RUNTIME_HOOKS: dict[str, Any] = {}


def set_chief_feed_runtime_hooks(
    *,
    board_querier: Callable[[str], Any] | None = None,
    signaller: Callable[[str, str, dict[str, Any]], Any] | None = None,
    kaneo_creator: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Install optional runtime hooks (used by tests to inject fakes without contacting live services)."""
    if board_querier is not None:
        _RUNTIME_HOOKS["board_querier"] = board_querier
    if signaller is not None:
        _RUNTIME_HOOKS["signaller"] = signaller
    if kaneo_creator is not None:
        _RUNTIME_HOOKS["kaneo_creator"] = kaneo_creator
    return dict(_RUNTIME_HOOKS)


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
            "task_queue": f"chief-{fam.lower()}",
        }
    return specs


async def ensure_chief_feed_schedules(
    client: Any,
    *,
    interval_s: int | None = None,
    paused: bool | None = None,
    families: tuple[str, ...] = CHIEF_FEED_FAMILIES,
) -> list[str]:
    """Create native Temporal Schedules for all configured chief families (idempotent)."""
    env_cfg = _cfg_mod.chief_feed_env()
    iv = int(interval_s if interval_s is not None else env_cfg["interval_s"])
    is_paused = bool(paused if paused is not None else env_cfg["paused"])
    specs = build_chief_feed_schedule_specs(interval_s=iv, paused=is_paused, families=families)
    created: list[str] = []
    for fam, sp in specs.items():
        sched = Schedule(
            action=ScheduleActionStartWorkflow(
                ChiefFeedWorkflow.run,
                {"family": fam, "paused": is_paused, "ba_refs_path": env_cfg["ba_refs_path"]},
                id=sp["workflow_id"],
                task_queue=sp["task_queue"],
            ),
            spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=iv))]),
            state=ScheduleState(paused=is_paused),
        )
        await client.create_schedule(sp["schedule_id"], sched)
        created.append(sp["schedule_id"])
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


class WorkerHeartbeatMonitor:
    """Tracks per-family chief worker heartbeats (60s timeout) and promotes standby after 3 missed heartbeats."""

    def __init__(self, state_path: str | pathlib.Path, *, timeout_s: int = 60, miss_threshold: int = 3) -> None:
        self.state_path = pathlib.Path(state_path)
        self.timeout_s = int(timeout_s)
        self.miss_threshold = int(miss_threshold)
        self._state: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._state = {str(k).upper(): dict(v) for k, v in data.items() if isinstance(v, dict)}
        except Exception:
            return

    def _save(self) -> None:
        _atomic_write_text(self.state_path, json.dumps(self._state, indent=1, sort_keys=True))

    def record_heartbeat(
        self,
        family: str,
        worker_id: str,
        *,
        role: str = "primary",
        now: float | None = None,
    ) -> dict[str, Any]:
        fam_u = str(family or "").strip().upper()
        ts = float(time.time() if now is None else now)
        entry = self._state.setdefault(fam_u, {"primary": "", "standby": "", "active": "", "primary_status": "HEALTHY", "last_heartbeat_at": ts})
        if role == "primary":
            entry["primary"] = str(worker_id)
            entry["active"] = str(worker_id)
            entry["primary_status"] = "HEALTHY"
            entry["last_heartbeat_at"] = ts
        else:
            entry["standby"] = str(worker_id)
        self._save()
        return dict(entry)

    def register_standby(self, family: str, worker_id: str) -> dict[str, Any]:
        return self.record_heartbeat(family, worker_id, role="standby")

    def check_cluster_health(
        self,
        family: str,
        *,
        now: float | None = None,
        outbox_path: str | pathlib.Path | None = None,
    ) -> dict[str, Any]:
        fam_u = str(family or "").strip().upper()
        entry = self._state.get(fam_u)
        if not entry or not entry.get("primary"):
            return {"family": fam_u, "failover_triggered": False, "primary_status": "HEALTHY", "active_worker": ""}

        ts = float(time.time() if now is None else now)
        last_hb = float(entry.get("last_heartbeat_at") or ts)
        elapsed = max(0.0, ts - last_hb)
        missed = int(elapsed // max(1, self.timeout_s))
        primary_id = str(entry.get("primary") or "")
        standby_id = str(entry.get("standby") or "")

        if missed >= self.miss_threshold and standby_id and entry.get("active") != standby_id:
            entry["primary_status"] = "UNHEALTHY"
            entry["active"] = standby_id
            self._save()
            evt = {
                "event_type": "evt.plt.feed.worker_failover_triggered.v1",
                "family": fam_u,
                "failed_worker": primary_id,
                "promoted_worker": standby_id,
                "missed_heartbeats": missed,
            }
            if outbox_path is not None:
                ob = pathlib.Path(outbox_path)
                ob.parent.mkdir(parents=True, exist_ok=True)
                with ob.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(evt, sort_keys=True) + "\n")
            return {
                "family": fam_u,
                "failover_triggered": True,
                "primary_status": "UNHEALTHY",
                "active_worker": standby_id,
                "failed_worker": primary_id,
                "missed_heartbeats": missed,
            }

        return {
            "family": fam_u,
            "failover_triggered": False,
            "primary_status": str(entry.get("primary_status") or "HEALTHY"),
            "active_worker": str(entry.get("active") or primary_id),
            "missed_heartbeats": missed,
        }


class DurableFeedLedger:
    """Durable on-VM JSON ledger deduplicating chief feed dispatches by attempt_key and card_key across restarts."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self._attempt_keys: set[str] = set()
        self._card_keys: set[str] = set()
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

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = json.dumps(
            {"attempt_keys": sorted(self._attempt_keys), "card_keys": sorted(self._card_keys)},
            indent=1,
            sort_keys=True,
        )
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)

    def record(self, *, card_key: str, attempt_key: str) -> None:
        if card_key:
            self._card_keys.add(str(card_key).strip().upper())
        if attempt_key:
            self._attempt_keys.add(str(attempt_key).strip())
        self._save()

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
        "idle": idle,
        "held": held,
        "board_unreadable": False,
        "seen_card_keys": sorted(c for c in seen_cards if c),
        "seen_attempt_keys": sorted(a for a in seen_attempts if a),
    }


def inspect_chief_board(
    family: str,
    *,
    board_querier: Any = None,
    hold_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Query real chief-<FAMILY> ChiefWorkflow board; idle iff running==0, queued==0, not held; fail closed if unreadable."""
    fam_u = str(family or "").strip().upper()
    held = _is_family_held(pathlib.Path(hold_dir), fam_u) if hold_dir is not None else False
    qfn = board_querier or _RUNTIME_HOOKS.get("board_querier") or _default_board_querier
    wf_id = f"chief-{fam_u}"
    try:
        board = qfn(wf_id)
    except Exception:
        return _normalize_board_response(fam_u, None, held=held)
    return _normalize_board_response(fam_u, board, held=held)


async def inspect_chief_board_async(
    family: str,
    *,
    board_querier: Any = None,
    hold_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Async variant of inspect_chief_board for Temporal async activities (same event loop as client)."""
    fam_u = str(family or "").strip().upper()
    held = _is_family_held(pathlib.Path(hold_dir), fam_u) if hold_dir is not None else False
    qfn = board_querier or _RUNTIME_HOOKS.get("board_querier") or _async_board_querier
    wf_id = f"chief-{fam_u}"
    try:
        res = qfn(wf_id)
        board = await res if inspect.isawaitable(res) else res
    except Exception:
        return _normalize_board_response(fam_u, None, held=held)
    return _normalize_board_response(fam_u, board, held=held)


def _build_enqueue_payload(order: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "card_key": str(order.get("card_key") or ""),
        "order_path": str(order.get("order_path") or ""),
        "attempt_key": str(order.get("attempt_key") or ""),
        "task_id": str(order.get("task_id") or ""),
    }
    if order.get("capability_tier"):
        payload["capability_tier"] = str(order["capability_tier"])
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
    return {"enqueued": True, "family": fam_u, "workflow_id": wf_id, **payload}


async def enqueue_order_to_chief_async(
    family: str,
    order: dict[str, Any],
    *,
    signaller: Any = None,
    ledger: DurableFeedLedger | None = None,
) -> dict[str, Any]:
    """Async variant of enqueue_order_to_chief for Temporal async activities."""
    fam_u = str(family or "").strip().upper()
    wf_id = f"chief-{fam_u}"
    payload = _build_enqueue_payload(order)
    sfn = signaller or _RUNTIME_HOOKS.get("signaller") or _async_chief_signaller
    res = sfn(wf_id, "enqueue", payload)
    if inspect.isawaitable(res):
        await res
    if ledger is not None:
        ledger.record(card_key=payload["card_key"], attempt_key=payload["attempt_key"])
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


def create_kaneo_ba_card(
    *,
    family: str,
    project: str,
    title: str,
    description: str,
    env_cfg: Mapping[str, Any] | None = None,
    transport: Callable[[str, str, dict[str, Any], dict[str, str]], tuple[int, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Create a Kaneo card in the family's configured project via Twelve-Factor config (never logs credentials)."""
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
        if transport is not None:
            status_code, resp = transport("POST", url, body, headers)
        else:
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                status_code = int(getattr(r, "status", 200))
                raw = r.read().decode("utf-8", errors="replace")
                resp = json.loads(raw) if raw.strip() else {}
    except Exception as exc:
        raise RuntimeError(_redact_error(f"Kaneo create_task failed: {type(exc).__name__}: {exc}", api_key)) from None

    if status_code not in (200, 201) or not isinstance(resp, dict):
        raise RuntimeError(f"Kaneo create_task returned HTTP {status_code}")
    num = resp.get("number")
    if num is None or str(num).strip() == "":
        raise RuntimeError("Kaneo create_task response missing card number")
    card_key = f"{proj_u}-{num}"
    task_id = str(resp.get("id") or "")
    return {"card_key": card_key, "task_id": task_id, "project": proj_u}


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


def _find_pending_ba_draft(intake_dir: pathlib.Path, fam_l: str, approvals_path: pathlib.Path | None) -> tuple[pathlib.Path, str] | None:
    approved_shas = _approved_sha_map(approvals_path)
    for p in sorted(intake_dir.glob(f"ba-mvp-{fam_l}-*.md")):
        if p.name.endswith(".card.md") or p.name.startswith("._"):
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


def generate_ba_mvp_iteration(
    *,
    family: str,
    ba_refs_path: str | pathlib.Path,
    intake_dir: str | pathlib.Path,
    features_dir: str | pathlib.Path | None = None,
    approvals_path: str | pathlib.Path | None = None,
    registry: Mapping[str, Mapping[str, str]] | None = None,
    kaneo_creator: Callable[..., dict[str, Any]] | None = None,
    require_kaneo: bool = False,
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
    pending = _find_pending_ba_draft(out_dir, fam_l, app_p)
    if pending is not None:
        pending_path, pending_card = pending
        return {
            "status": "pending_ba_draft_exists",
            "family": fam_u,
            "card_key": pending_card,
            "order_path": str(pending_path),
            "route_via_gate_a": True,
        }

    repo = str(fam_meta.get("repo") or "").strip()
    if not repo:
        raise ValueError(f"BA refs config missing repo for family {fam_u}")
    kaneo_project = str(fam_meta.get("kaneo_project") or fam_u.split("-", 1)[0]).strip().upper()
    feature_subdir = str(fam_meta.get("feature_dir") or fam_l).strip()
    choreography_ref = str(fam_meta.get("choreography_ref") or "docs/architecture/README.md").strip()
    mandate_ref = str(fam_meta.get("mandate_ref") or f"{fam_u} MVP backlog iteration").strip()
    mvp_track = str(fam_meta.get("mvp_track") or f"{fam_u} MVP domain increment").strip()

    ids = resolve_registry_ids(f"{fam_u}-NEXT", registry=registry)
    uc_label = _format_mapping_label(ids["UseCaseId"])
    fs_label = _format_mapping_label(ids["FeatureSetId"])
    f_label = _format_mapping_label(ids["FeatureId"])

    title = f"{fam_u} BA MVP Iteration: {mvp_track}"
    card_summary = (
        f"Business Architecture MVP-iteration increment for family {fam_u} ({repo}).\n"
        f"Choreography reference: {choreography_ref}.\n"
        f"Mandate: {mandate_ref}.\n"
        f"Mapping: UseCaseId={uc_label} | FeatureSetId={fs_label} | FeatureId={f_label}."
    )

    creator = kaneo_creator or _RUNTIME_HOOKS.get("kaneo_creator")
    task_id = ""
    if creator is not None:
        k_res = creator(family=fam_u, project=kaneo_project, title=title, description=card_summary)
        if not isinstance(k_res, dict) or not str(k_res.get("card_key") or "").strip():
            raise RuntimeError("Kaneo creator returned invalid card result")
        card_key = str(k_res["card_key"]).strip().upper()
        task_id = str(k_res.get("task_id") or "").strip()
    elif require_kaneo:
        k_res = create_kaneo_ba_card(family=fam_u, project=kaneo_project, title=title, description=card_summary)
        card_key = str(k_res["card_key"]).strip().upper()
        task_id = str(k_res.get("task_id") or "").strip()
    else:
        card_key = f"{kaneo_project}-1"

    card_slug = re.sub(r"[^a-z0-9]+", "_", card_key.lower()).strip("_")
    stem = f"ba-mvp-{fam_l}-{card_slug}"
    feat_root = pathlib.Path(features_dir) if features_dir is not None else (out_dir / "features")
    feature_path = feat_root / feature_subdir / f"ba_mvp_{card_slug}.feature"
    card_path = out_dir / f"{stem}.card.md"
    order_path = out_dir / f"{stem}.md"

    gherkin_text = (
        f"@{card_key} @ba-mvp\n"
        f"Feature: {fam_u} Business Architecture MVP iteration ({mvp_track})\n"
        f"  As the owner operating the {fam_u} delivery stream\n"
        f"  I want the next {fam_u} MVP increment specified through Use Case, Feature Set, Feature, and Gherkin\n"
        f"  So that Gate A evaluates a complete spec-ready order before chief dispatch\n\n"
        f"  @p0 @ba-mvp\n"
        f"  Scenario: {fam_u} MVP increment delivers verified business value under {mvp_track}\n"
        f"    Given the {fam_u} service domain follows choreography reference \"{choreography_ref}\"\n"
        f"    When the {fam_u} chief executes the Gate-A-approved order for card \"{card_key}\"\n"
        f"    Then the increment satisfies acceptance scenarios, coverage >= 85%, and Gate B review\n"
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
        f"- Gherkin: {feature_path.name}\n"
        f"- ChoreographyRef: {choreography_ref}\n"
        f"- Mandate: {mandate_ref}\n"
        f"- KaneoTaskId: {task_id or 'pending'}\n"
        f"- Routing: UC -> FS -> feature -> Gherkin -> Kaneo card -> Gate A (no self-approval)\n\n"
        f"## Size (COSMIC / ISO 19761)\n"
        f"Functional size measured per COSMIC / ISO 19761:\n"
        f"- FP1 Specification and domain intake: 1 E + 1 R + 1 W + 1 X = 4 CFP\n"
        f"- FP2 Domain execution and verification: 1 E + 2 R + 1 W + 1 X = 5 CFP\n"
        f"- Total functional size (COSMIC / ISO 19761): 9 CFP (2 E + 3 R + 2 W + 2 X)\n\n"
        f"Separate squad estimate:\n"
        f"- Story Points (grooming/velocity-only): 3 SP\n"
    )

    order_md_text = (
        f"ORDERS v2\n"
        f"Card: {card_key}\n"
        f"Family: {fam_u}\n"
        f"Repository: {repo}\n"
        f"UseCaseId: {uc_label}\n"
        f"FeatureSetId: {fs_label}\n"
        f"FeatureId: {f_label}\n"
        f"Gherkin: {feature_path}\n"
        f"Spec: {card_path.name}\n"
        f"TaskId: {task_id}\n"
        f"ChoreographyRef: {choreography_ref}\n"
        f"Stage: UC -> FS -> feature -> Gherkin -> Kaneo -> Gate A\n"
        f"Route via Gate A for independent approval; drafter does not self-approve.\n"
    )

    written: list[pathlib.Path] = []
    try:
        _atomic_write_text(feature_path, gherkin_text)
        written.append(feature_path)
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
        "UseCaseId": ids["UseCaseId"],
        "FeatureSetId": ids["FeatureSetId"],
        "FeatureId": ids["FeatureId"],
        "UseCaseId_label": uc_label,
        "FeatureSetId_label": fs_label,
        "FeatureId_label": f_label,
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

    for p in sorted(o_dir.glob("*.md")):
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
        task_m = re.search(r"(?im)^(?:TaskId|KaneoTaskId):\s*(\S+)", text)
        out: dict[str, Any] = {
            "card_key": card_key,
            "order_path": str(p),
            "order_sha256": sha,
            "attempt_key": attempt_key,
            "task_id": task_m.group(1).strip() if task_m else "",
        }
        if tier_m:
            out["capability_tier"] = tier_m.group(1).strip().lower()
        return out
    return None


@activity.defn(name="chief_feed_inspect_board")
async def chief_feed_inspect_board(family: str) -> dict[str, Any]:
    env_cfg = _cfg_mod.chief_feed_env()
    hb_path = pathlib.Path(env_cfg["heartbeat_state_path"])
    if hb_path.is_file():
        mon = WorkerHeartbeatMonitor(
            hb_path,
            timeout_s=int(env_cfg.get("heartbeat_timeout_s", 60)),
            miss_threshold=int(env_cfg.get("heartbeat_miss_threshold", 3)),
        )
        mon.check_cluster_health(family, outbox_path=env_cfg["outbox_path"])
    return await inspect_chief_board_async(family, hold_dir=env_cfg["hold_dir"])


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
        board = await inspect_chief_board_async(family, hold_dir=env_cfg["hold_dir"])
        if board.get("board_unreadable") or not board.get("idle", False):
            return None
        board_cards = {str(c).strip().upper() for c in (board.get("seen_card_keys") or []) if c}
        board_attempts = {str(a).strip() for a in (board.get("seen_attempt_keys") or []) if a}
    else:
        board_cards = {str(c).strip().upper() for c in (board_seen_card_keys or []) if c}
        board_attempts = {str(a).strip() for a in (board_seen_attempt_keys or []) if a}

    return find_next_approved_order_for_family(
        family,
        orders_dir=env_cfg["orders_dir"],
        approvals_path=env_cfg["approvals_path"],
        hold_dir=env_cfg["hold_dir"],
        seen_attempt_keys=ledger.seen_attempt_keys() | board_attempts,
        seen_card_keys=ledger.seen_card_keys() | board_cards,
        order_hold_prefixes=tuple(env_cfg["order_hold_prefixes"]),
        approval_hold_phrases=tuple(env_cfg["approval_hold_phrases"]),
        held_cards=tuple(env_cfg["held_cards"]),
        released_cards=tuple(env_cfg["released_cards"]),
    )


@activity.defn(name="chief_feed_enqueue_order")
async def chief_feed_enqueue_order(family: str, order: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.chief_feed_env()
    ledger = DurableFeedLedger(env_cfg["ledger_path"])
    return await enqueue_order_to_chief_async(family, order, ledger=ledger)


@activity.defn(name="ba_mvp_iteration_generate")
def ba_mvp_iteration_generate(payload: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.chief_feed_env()
    fam_u = str(payload.get("family") or "").strip().upper()
    refs_path = str(payload.get("ba_refs_path") or "").strip() or env_cfg["ba_refs_path"]
    try:
        return generate_ba_mvp_iteration(
            family=fam_u,
            ba_refs_path=refs_path,
            intake_dir=env_cfg["orders_dir"],
            features_dir=env_cfg["ba_features_dir"],
            approvals_path=env_cfg["approvals_path"],
            require_kaneo=True,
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

        board = await workflow.execute_activity(
            "chief_feed_inspect_board",
            self._family,
            start_to_close_timeout=timedelta(seconds=30),
        )
        if not isinstance(board, dict) or bool(board.get("board_unreadable", False)):
            self._idle = False
            self._branch = "none"
            self._upsert_visibility()
            return self.state()

        running_raw = board.get("running")
        running = len(running_raw) if isinstance(running_raw, list) else int(running_raw or 0)
        queued_raw = board.get("queued")
        queued = len(queued_raw) if isinstance(queued_raw, list) else int(queued_raw or 0)
        held = bool(board.get("held", False))
        explicit_idle = (board["idle"] is True) if "idle" in board else (running == 0 and queued == 0)
        self._idle = bool(explicit_idle and running == 0 and queued == 0 and not held)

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
        else:
            self._next_card = ""
            self._ba_error = str((ba_res or {}).get("error") or "ba_generation_failed")
            self._branch = "none"
        self._upsert_visibility()
        return self.state()
