"""Native Temporal never-idle ChiefFeedWorkflow schedule and BA MVP-iteration child workflow.

Trace: PLT-264 (UC/FS/F assigned at Gate A; Gherkin: plt/203_native_never_idle_feed_and_ba_fallback.feature).
"""

from __future__ import annotations

from datetime import timedelta
import hashlib
import json
import pathlib
import re
from typing import Any, Mapping

from temporalio import activity, workflow
from temporalio.common import SearchAttributeKey

with workflow.unsafe.imports_passed_through():
    import asyncio
    import os
    import yaml
    from temporalio.client import Schedule, ScheduleActionStartWorkflow, ScheduleIntervalSpec, ScheduleSpec, ScheduleState
    from . import client as _client_mod
    from . import config as _cfg_mod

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


def _is_family_held(hold_dir: pathlib.Path, family: str) -> bool:
    if not hold_dir.is_dir():
        return False
    fam = family.upper()
    return any((hold_dir / name).exists() for name in (f"{fam}.hold", f"{fam}.stop", "GLOBAL.hold", "GLOBAL.stop", "halt", "stop"))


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


def _default_board_querier(wf_id: str) -> dict[str, Any]:
    async def _q() -> dict[str, Any]:
        cli = await _client_mod.connect()
        return await cli.get_workflow_handle(wf_id).query("board")

    return asyncio.run(_q())


def _default_chief_signaller(wf_id: str, signal_name: str, payload: dict[str, Any]) -> None:
    async def _s() -> None:
        cli = await _client_mod.connect()
        await cli.get_workflow_handle(wf_id).signal(signal_name, payload)

    asyncio.run(_s())


def inspect_chief_board(
    family: str,
    *,
    board_querier: Any = None,
    hold_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Query real chief-<FAMILY> ChiefWorkflow board; idle iff running==0 and queued==0; fail closed if unreadable."""
    fam_u = str(family or "").strip().upper()
    held = _is_family_held(pathlib.Path(hold_dir), fam_u) if hold_dir is not None else False
    qfn = board_querier or _default_board_querier
    wf_id = f"chief-{fam_u}"
    try:
        board = qfn(wf_id)
        if not isinstance(board, dict):
            raise ValueError("board response must be a mapping")
    except Exception:
        return {"family": fam_u, "running": 0, "queued": 0, "idle": False, "held": held, "board_unreadable": True, "seen_card_keys": [], "seen_attempt_keys": []}

    running = int(board.get("running") or 0)
    queued_raw = board.get("queued")
    queued_list = list(queued_raw) if isinstance(queued_raw, list) else []
    queued = len(queued_list) if isinstance(queued_raw, list) else int(queued_raw or 0)
    seen_cards: set[str] = {str(c).strip().upper() for c in queued_list if c}
    seen_attempts: set[str] = set()
    for d in (board.get("vm_dispatches") or []):
        if isinstance(d, dict):
            if d.get("card_key"):
                seen_cards.add(str(d["card_key"]).strip().upper())
            if d.get("attempt_key"):
                seen_attempts.add(str(d["attempt_key"]).strip())
    idle = (running == 0 and queued == 0)
    return {
        "family": fam_u,
        "running": running,
        "queued": queued,
        "idle": idle,
        "held": held,
        "board_unreadable": False,
        "seen_card_keys": sorted(seen_cards),
        "seen_attempt_keys": sorted(seen_attempts),
    }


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
    payload: dict[str, Any] = {
        "card_key": str(order.get("card_key") or ""),
        "order_path": str(order.get("order_path") or ""),
        "attempt_key": str(order.get("attempt_key") or ""),
        "task_id": str(order.get("task_id") or ""),
    }
    if order.get("capability_tier"):
        payload["capability_tier"] = str(order["capability_tier"])
    sfn = signaller or _default_chief_signaller
    sfn(wf_id, "enqueue", payload)
    if ledger is not None:
        ledger.record(card_key=payload["card_key"], attempt_key=payload["attempt_key"])
    return {"enqueued": True, "family": fam_u, "workflow_id": wf_id, **payload}


def generate_ba_mvp_iteration(
    *,
    family: str,
    ba_refs_path: str | pathlib.Path,
    intake_dir: str | pathlib.Path,
    registry: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """Generate a BA MVP-iteration card + order draft for Gate A (no self-approve, max 1 pending/family)."""
    refs_p = pathlib.Path(ba_refs_path)
    if not refs_p.is_file():
        raise FileNotFoundError(f"BA refs config not found: {refs_p.name}")
    refs = yaml.safe_load(refs_p.read_text(encoding="utf-8"))
    if not isinstance(refs, dict):
        raise ValueError("BA refs config must be a YAML mapping")

    fam_u = str(family or "").strip().upper()
    fam_l = fam_u.lower()
    out_dir = pathlib.Path(intake_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    existing = [p for p in out_dir.glob(f"ba-mvp-{fam_l}-*.md") if not p.name.endswith(".card.md")]
    if existing:
        return {"status": "pending_ba_draft_exists", "family": fam_u, "order_path": str(existing[0])}

    fam_meta = (refs.get("families") or {}).get(fam_u) or {}
    repo = str(fam_meta.get("repo") or "UNCONFIRMED")
    ids = resolve_registry_ids(f"{fam_u}-NEXT", registry=registry)
    stem = f"ba-mvp-{fam_l}-01"
    card_path = out_dir / f"{stem}.card.md"
    order_path = out_dir / f"{stem}.md"
    card_path.write_text(
        f"# {fam_u} BA MVP Iteration\n\n"
        f"- UseCaseId: {ids['UseCaseId']}\n"
        f"- FeatureSetId: {ids['FeatureSetId']}\n"
        f"- FeatureId: {ids['FeatureId']}\n"
        f"- Repository: {repo}\n"
        "- Stage: UC -> FS -> feature -> Gherkin -> Kaneo (routed via Gate A; no self-approval)\n",
        encoding="utf-8",
    )
    order_path.write_text(
        f"ORDERS v2\nFamily: {fam_u}\nRepository: {repo}\n"
        f"UseCaseId: {ids['UseCaseId']}\nFeatureSetId: {ids['FeatureSetId']}\nFeatureId: {ids['FeatureId']}\n"
        "Route via Gate A for approval.\n",
        encoding="utf-8",
    )
    return {
        "status": "submitted_to_gate_a",
        "family": fam_u,
        "card_path": str(card_path),
        "order_path": str(order_path),
        "route_via_gate_a": True,
        **ids,
    }


def find_next_approved_order_for_family(
    family: str,
    *,
    orders_dir: str | pathlib.Path,
    approvals_path: str | pathlib.Path,
    hold_dir: str | pathlib.Path | None = None,
    seen_attempt_keys: set[str] | None = None,
    seen_card_keys: set[str] | None = None,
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
    approved_shas = {
        str(v.get("order_sha256", "")).lower()
        for v in approvals.values()
        if isinstance(v, dict) and v.get("order_sha256")
    }
    seen_att = seen_attempt_keys or set()
    seen_cards = {str(c).strip().upper() for c in (seen_card_keys or set()) if c}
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
        order_fam = (fam_m.group(1).strip().upper() if fam_m else card_key.partition("-")[0].upper())
        if order_fam != fam_u:
            continue
        attempt_key = f"{card_key}:{sha[:12]}"
        if attempt_key in seen_att or card_key.upper() in seen_cards:
            continue
        tier_m = re.search(r"(?im)^(?:CapabilityTier|Tier):\s*(\S+)", text)
        out: dict[str, Any] = {
            "card_key": card_key,
            "order_path": str(p),
            "order_sha256": sha,
            "attempt_key": attempt_key,
        }
        if tier_m:
            out["capability_tier"] = tier_m.group(1).strip().lower()
        return out
    return None


@activity.defn(name="chief_feed_inspect_board")
def chief_feed_inspect_board(family: str) -> dict[str, Any]:
    env_cfg = _cfg_mod.chief_feed_env()
    return inspect_chief_board(family, hold_dir=env_cfg["hold_dir"])


@activity.defn(name="chief_feed_next_approved_order")
def chief_feed_next_approved_order(family: str) -> dict[str, Any] | None:
    env_cfg = _cfg_mod.chief_feed_env()
    ledger = DurableFeedLedger(pathlib.Path(env_cfg["hold_dir"]) / "chief-feed-ledger.json")
    return find_next_approved_order_for_family(
        family,
        orders_dir=env_cfg["orders_dir"],
        approvals_path=env_cfg["approvals_path"],
        hold_dir=env_cfg["hold_dir"],
        seen_attempt_keys=ledger.seen_attempt_keys(),
        seen_card_keys=ledger.seen_card_keys(),
    )


@activity.defn(name="chief_feed_enqueue_order")
def chief_feed_enqueue_order(family: str, order: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.chief_feed_env()
    ledger = DurableFeedLedger(pathlib.Path(env_cfg["hold_dir"]) / "chief-feed-ledger.json")
    return enqueue_order_to_chief(family, order, ledger=ledger)


@activity.defn(name="ba_mvp_iteration_generate")
def ba_mvp_iteration_generate(payload: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.chief_feed_env()
    return generate_ba_mvp_iteration(
        family=str(payload.get("family") or ""),
        ba_refs_path=str(payload.get("ba_refs_path") or env_cfg["ba_refs_path"]),
        intake_dir=env_cfg["orders_dir"],
    )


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
        self._seen_attempt_keys: set[str] = set()
        self._idle_signals: int = 0

    @workflow.signal
    def family_idle(self) -> None:
        self._idle_signals += 1

    @workflow.query
    def state(self) -> dict[str, Any]:
        return {
            "family": self._family,
            "idle": self._idle,
            "last_dispatch": self._last_dispatch,
            "next_card": self._next_card,
            "branch": self._branch,
        }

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
        running = int(board.get("running") or 0)
        queued = int(board.get("queued") or 0)
        held = bool(board.get("held", False))
        self._idle = running == 0 and queued == 0

        if not self._idle or held:
            self._branch = "none"
            self._upsert_visibility()
            return self.state()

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
        self._next_card = str((ba_res or {}).get("card_key") or "")
        self._branch = "ba-iteration"
        self._upsert_visibility()
        return self.state()
