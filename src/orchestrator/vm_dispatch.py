"""ORCH-82: Portable Linux VM Chief Order Dispatch (UC-PLT-01 / PLT-FS-01 / PLT-F01).

Runs fully inside the Linux VM via /opt/agent-host/bin/agy_dispatch.sh (argv list, no shell,
no limactl, no Mac keychain, no Mac paths). Feature-flagged (default off), idempotent,
hold/stop-aware, bounded timeout, and secret-safe.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import logging
import os
import pathlib
import re
import subprocess
import tempfile
import urllib.request
from typing import Any, Callable, Mapping

from temporalio import activity

from . import kaneo_assign
from .mask import mask
from .model_routing import MissingRoutingDecisionError

LOG = logging.getLogger(__name__)
TSI_TZ = dt.timezone(dt.timedelta(hours=3), name="TSİ")
FORBIDDEN_PORTABILITY_TOKENS = ("limactl", "/Users/", "keychain", "osascript")
REQUIRED_RESULT_FIELDS = ("family", "order", "exit_code", "conversation_id", "status", "result")


class VmDispatchError(RuntimeError):
    """Base error for VM dispatch failures, carrying structured Temporal outcome."""

    def __init__(self, message: str, outcome: dict | None = None):
        super().__init__(message)
        self.outcome = outcome or {}


class InvalidFamilyError(VmDispatchError):
    """Raised when the requested family is not in the configured allowlist."""


class HoldBlockedError(VmDispatchError):
    """Raised when an active hold/stop marker blocks dispatch."""


class PortabilityError(VmDispatchError):
    """Raised when a Mac-only command or path is detected."""


class MissingResultFileError(VmDispatchError):
    """Raised when agy_dispatch.sh produces no readable result JSON file."""


class DispatchTimeoutError(VmDispatchError):
    """Raised when agy_dispatch.sh exceeds the configured bounded timeout."""


class VmDispatchFailure(VmDispatchError):
    """Raised when agy_dispatch.sh exits non-zero or reports status != ok."""


class QuotaExceededError(VmDispatchError):
    """Raised when agy fails with a quota or HTTP 429 rate-limit error (backoff, not rework)."""


class MissingCapabilityTierError(VmDispatchError, MissingRoutingDecisionError):
    """Raised fail-closed when dispatch has no valid scored routing decision or routed capability_tier."""


def _now_tsi() -> str:
    return dt.datetime.now(TSI_TZ).isoformat(timespec="seconds")


def _assert_portable_str(value: str, label: str) -> None:
    low = value.lower()
    for token in FORBIDDEN_PORTABILITY_TOKENS:
        if token.lower() in low:
            raise PortabilityError(f"{label} violates VM portability rule: contains {token!r}")


def _redact(value: Any, secret: str | None) -> Any:
    if isinstance(value, str):
        s = value.replace(secret, "[REDACTED]") if secret else value
        return mask(s)
    if isinstance(value, dict):
        return {k: _redact(v, secret) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, secret) for v in value]
    return value


def load_vm_secret(secret_file: str) -> str | None:
    """Read a VM-local secret file (raw key or KEY=VALUE .env). Never touches Mac keychain or alters permissions."""
    if not secret_file:
        return None
    _assert_portable_str(secret_file, "secret_file")
    p = pathlib.Path(os.path.expanduser(secret_file))
    if not p.exists():
        return None
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("KANEO_API_KEY="):
            val = s.split("=", 1)[1].strip().strip('"').strip("'")
            return val or None
    val = raw.strip()
    return val or None


def validate_family(family: str, allowed_families: list[str]) -> str:
    allowed = {str(f).strip().upper() for f in (allowed_families or []) if str(f).strip()}
    if not isinstance(family, str) or not family.strip():
        raise InvalidFamilyError("family must be a non-empty string")
    fam = family.strip()
    if fam != fam.upper() or fam not in allowed:
        raise InvalidFamilyError(f"unknown or unapproved family {family!r}")
    return fam


def check_hold_markers(hold_dir: str, family: str, card_key: str, released_cards: list[str] | None = None) -> None:
    released = {str(c).strip() for c in (released_cards or []) if str(c).strip()}
    if card_key and card_key in released:
        return
    base = pathlib.Path(os.path.expanduser(hold_dir))
    if not base.exists() or not base.is_dir():
        raise HoldBlockedError(
            f"dispatch blocked: hold directory missing (fail-closed): {base}",
            outcome={"status": "blocked", "reason": "hold_dir_missing", "hold_dir": str(base)},
        )
    candidates = (f"{family}.hold", f"{family}.stop", "GLOBAL.hold", "GLOBAL.stop", "halt", "stop")
    for name in candidates:
        marker = base / name
        if marker.exists():
            raise HoldBlockedError(
                f"dispatch blocked by active marker {marker.name}",
                outcome={"status": "blocked", "reason": f"marker:{marker.name}"},
            )


def build_dispatch_command(
    cfg: dict,
    family: str,
    order_path: str,
    conversation_id: str | None = None,
) -> list[str]:
    vcfg = cfg["vm_dispatch"]
    fam = validate_family(family, vcfg.get("families") or [])
    script_path = str(vcfg.get("script_path") or "/opt/agent-host/bin/agy_dispatch.sh")
    cmd = [script_path, fam, str(order_path)]
    if conversation_id:
        cmd.append(str(conversation_id))
    for part in cmd:
        _assert_portable_str(part, "dispatch_command")
    return cmd


def ensure_isolated_dispatch_command(cmd: list[str]) -> list[str]:
    """Use a dispatcher that isolates every agent run; refuse the legacy shared-checkout launcher."""
    result = list(cmd)
    if not result or result[0] != "/opt/agent-host/bin/agy_dispatch.sh":
        return result
    marker = "# ISOLATED_AGY_DISPATCH_V1"

    def supported(path: pathlib.Path) -> bool:
        try:
            return marker in path.read_text(encoding="utf-8") and (path.resolve().parent / "agy_isolated_workspace.py").is_file()
        except OSError:
            return False

    installed = pathlib.Path(result[0])
    if supported(installed):
        return result
    bundled = pathlib.Path(__file__).resolve().parents[2] / "deploy" / "vm" / "agy_dispatch.sh"
    if supported(bundled) and os.access(bundled, os.X_OK):
        result[0] = str(bundled)
        return result
    raise VmDispatchError("refusing dispatch: isolated agy dispatcher is not installed")


def ensure_rotation_dispatch_command(cmd: list[str]) -> list[str]:
    """Select a dispatcher that can pass a durable handoff into a fresh conversation."""
    result = list(cmd)
    marker = "# CHIEF_CONVERSATION_ROTATION_V1"
    bundled = pathlib.Path(__file__).resolve().parents[2] / "deploy" / "vm" / "agy_dispatch.sh"
    candidates = [pathlib.Path(result[0])]
    if result[0] == "/opt/agent-host/bin/agy_dispatch.sh":
        candidates.append(bundled)
    for candidate in candidates:
        try:
            text = candidate.read_text(encoding="utf-8")
        except OSError:
            continue
        if (
            marker in text
            and "# ISOLATED_AGY_DISPATCH_V1" in text
            and (candidate.resolve().parent / "agy_isolated_workspace.py").is_file()
            and os.access(candidate, os.X_OK)
        ):
            result[0] = str(candidate)
            return result
    raise VmDispatchError("refusing dispatch: conversation rotation dispatcher is not installed")


def _default_runner(cmd: list[str], *, timeout: int, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=False, text=True, capture_output=True, timeout=timeout, env=dict(env) if env is not None else None)


_ORIGINAL_DEFAULT_RUNNER = _default_runner


def _resolve_state_file(state_file: str | pathlib.Path) -> pathlib.Path:
    """Absolute path for the idempotency store; relative paths resolve against the runtime root, never cwd."""
    p = pathlib.Path(os.path.expanduser(str(state_file)))
    if not p.is_absolute():
        p = pathlib.Path(__file__).resolve().parents[2] / p
    return p


def _load_idempotency_store(state_file: pathlib.Path) -> dict:
    state_file = _resolve_state_file(state_file)
    if not state_file.exists():
        return {}
    return json.loads(state_file.read_text(encoding="utf-8"))


def _save_idempotency_record(state_file: pathlib.Path, key: str, outcome: dict) -> None:
    """Atomically record one outcome: exclusive lock file, unique temp file, fsync, os.replace."""
    state_file = _resolve_state_file(state_file)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_file.with_name(state_file.name + ".lock")
    with open(lock_path, "a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            data = _load_idempotency_store(state_file)
            data[key] = outcome
            fd, tmp_name = tempfile.mkstemp(prefix=f".{state_file.name}.", suffix=".tmp", dir=state_file.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(data, indent=1, sort_keys=True))
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, state_file)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp_name)
                raise
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _extract_result_path(stdout: str) -> pathlib.Path | None:
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    if not lines:
        return None
    return pathlib.Path(os.path.expanduser(lines[-1]))


def _parse_result_file(result_path: pathlib.Path | None) -> dict:
    if result_path is None or not result_path.exists():
        raise MissingResultFileError(
            f"missing VM dispatch result JSON: {result_path}",
            outcome={"status": "failed", "reason": "missing_result_file", "result_path": str(result_path or "")},
        )
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MissingResultFileError(
            f"unreadable VM dispatch result JSON {result_path}: {exc}",
            outcome={"status": "failed", "reason": "invalid_result_json", "result_path": str(result_path)},
        ) from exc
    if not isinstance(data, dict) or not all(k in data for k in REQUIRED_RESULT_FIELDS):
        raise MissingResultFileError(
            f"incomplete VM dispatch result JSON {result_path}",
            outcome={"status": "failed", "reason": "incomplete_result_json", "result_path": str(result_path)},
        )
    return data


def _format_kaneo_comment(family: str, order_path: str, status: str, result_path: str, ts_tsi: str) -> str:
    return (
        f"[VM-DISPATCH] family={family} order={order_path} status={status} "
        f"result={result_path} at={ts_tsi} (TSİ)"
    )


def _vm_kaneo_transport(base_url: str, api_key: str):
    """VM-local HTTP transport for kaneo_assign.KaneoClient (no Docker container, no Mac host)."""
    def call(method: str, path: str, body: dict | None = None):
        url = f"{base_url.rstrip('/')}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={"x-api-key": api_key, "content-type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw[:500]}
            return resp.status, parsed
    return call


_NO_WORKSPACE_MARKERS = (
    "no such directory",
    "working directory points to deleted",
    "deleted prior workspace",
    "workspace is missing",
    "workspace no longer exists",
)


def agent_blocked_reason(result: Any) -> str:
    """Return why the agent's own result says the work was blocked, or "" when it does not.

    agy exits 0 even when the chief reports status "blocked" (for example because a reused
    conversation kept a deleted workspace as its command working directory). Such a dispatch did
    not do the work, so it is recorded as the failure class "agent_blocked" instead of "ok".
    """
    data = result
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return ""
    if not isinstance(data, Mapping):
        return ""
    structured = data.get("structured_output")
    if isinstance(structured, str):
        try:
            structured = json.loads(structured)
        except ValueError:
            structured = None
    candidates = [c for c in (structured, data) if isinstance(c, Mapping)]
    for c in candidates:
        if str(c.get("status") or "").strip().lower() == "blocked":
            return str(c.get("blocked_reason") or "agent reported blocked")[:300]
    for c in candidates:
        text = " ".join(str(c.get(k) or "") for k in ("blocked_reason", "summary")).lower()
        if any(m in text for m in _NO_WORKSPACE_MARKERS):
            return str(c.get("blocked_reason") or c.get("summary") or "workspace unavailable")[:300]
    return ""



def _record_kaneo(
    cfg: dict,
    vcfg: dict,
    secret: str | None,
    card_key: str,
    task_id: str,
    comment_text: str,
    kaneo_poster: Callable[..., dict] | None,
    kaneo_transport: Callable[..., tuple[int, dict]] | None = None,
) -> tuple[bool, str]:
    if not card_key and not task_id:
        return False, "skipped-no-card"
    if not secret and kaneo_transport is None:
        return False, "blocked-on-EL"
    if kaneo_poster is not None:
        kaneo_poster(vcfg.get("kaneo_base_url", "http://127.0.0.1:5173"), secret, task_id or card_key, comment_text)
        return True, "commented"
    if not task_id and card_key:
        # Orders without a TaskId header (e.g. LP-21) still belong to a Kaneo card: resolve it by card key.
        try:
            from . import config as _cfg_lookup
            from . import gate_a_worker as _gaw
            cfg_path = _cfg_lookup.gate_a_runtime_env()["config_path"]
            task_id = _gaw._resolve_kaneo_task_id(
                vcfg.get("kaneo_base_url", "http://127.0.0.1:5173"), secret or "", card_key, cfg_path=cfg_path
            ) or ""
        except Exception:
            task_id = ""
    if not task_id:
        return False, "blocked-no-task-id"
    transport = kaneo_transport or _vm_kaneo_transport(vcfg.get("kaneo_base_url", "http://127.0.0.1:5173"), secret or "")
    from . import config as _config
    base_kaneo = cfg.get("kaneo") or _config.DEFAULTS["kaneo"]
    kaneo_cfg = {**base_kaneo, "writes_enabled": True}
    client = kaneo_assign.KaneoClient({"kaneo": kaneo_cfg}, transport=transport)
    try:
        res = client.comment(task_id, comment_text, card=card_key)
    except (kaneo_assign.ProjectRefused, kaneo_assign.OperationRefused) as exc:
        return False, f"refused:{exc}"
    ok = res.get("result") == "commented"
    return ok, str(res.get("result", "failed"))



def _record_watchdog_kill(
    cfg: dict,
    vcfg: dict,
    secret: str | None,
    kill: dict,
    *,
    family: str,
    order_path: str,
    card_key: str,
    idem_key: str,
    state_file: Any,
    ts_tsi: str,
    task_id: str,
    routed: dict | None,
    kaneo_poster: Callable[..., dict] | None,
    kaneo_transport: Callable[..., tuple[int, dict]] | None,
    reauthor: bool,
) -> dict:
    """Record a watchdog kill: outcome, routing ledger row, family debt for the next job, kill log."""
    reason = str(kill.get("reason") or "watchdog")
    follow_up = "reauthor_order" if reauthor else "debt_escalate_more_capable_tier"
    outcome = _redact(
        {
            "mode": "vm_dispatch",
            "family": family,
            "order": order_path,
            "card_key": card_key,
            "attempt_key": idem_key,
            "exit_code": -15,
            "status": "failed",
            "reason": f"watchdog_kill:{reason}",
            "watchdog": dict(kill),
            "follow_up": follow_up,
            "input_sound": not reauthor,
            "timestamp_tsi": ts_tsi,
            "idempotent_replay": False,
            "routing_decision": routed,
        },
        secret,
    )
    # Routing outcome with the kill reason (append-only ledger).
    try:
        from . import agent_economics_ledger as _ael

        rd = dict(routed or {})
        _ael.production_ledger().append(
            {
                **rd,
                "dispatch_key": f"watchdog|{idem_key}|{ts_tsi}",
                "family": family,
                "card_key": card_key or family,
                "attempt_key": idem_key,
                "event": "routing_decision" if rd else "routing_unrecorded",
                "status": "killed",
                "reason": f"watchdog_kill:{reason}: {kill.get('detail', '')}"[:300],
                "tokens": int(kill.get("tokens") or 0) or None,
                "backfilled": True,
                "backfill_source": "session_watchdog",
            }
        )
        outcome["ledger_recorded"] = True
    except Exception as exc:  # recording must never hide the kill
        outcome["ledger_recorded"] = False
        LOG.warning("watchdog ledger write failed: %s", exc)
    # Debt for the family's next job. Gate name is not gate_b, so debt scoping keeps it family-wide.
    try:
        from . import debt_escalation as _de

        repo = ""
        try:
            m = re.search(r"(?im)^Repository:\s*(\S+)", pathlib.Path(os.path.expanduser(order_path)).read_text(errors="replace"))
            repo = m.group(1) if m else ""
        except OSError:
            repo = ""
        debt = _de.open_debt_store(cfg).record_debt(
            family=family,
            repo=repo,
            card_key=card_key or family,
            gate="session_watchdog",
            finding=(
                f"session watchdog killed {card_key or family} ({kill.get('tier')}, {int(kill.get('tokens') or 0)} tokens, "
                f"{int(kill.get('elapsed_s') or 0)}s): {reason}; {kill.get('detail', '')}. "
                + ("Input order caused the stall: re-author the order." if reauthor else "Handle with a more capable tier; do not wait on background CI inside the session.")
            ),
            severity="major",
            src_ref=f"watchdog:{idem_key}",
        )
        outcome["debt_id"] = debt.get("debt_id")
    except Exception as exc:
        outcome["debt_id"] = None
        LOG.warning("watchdog debt write failed: %s", exc)
    # Kill log read by the 15-minute Telegram status report.
    try:
        log_path = _resolve_state_file(vcfg.get("watchdog_kill_log", "var/session_watchdog/kills.jsonl"))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "family": family,
                "card_key": card_key,
                "tier": kill.get("tier"),
                "model": (routed or {}).get("concrete_model") or (routed or {}).get("model"),
                "tokens": int(kill.get("tokens") or 0),
                "elapsed_s": int(kill.get("elapsed_s") or 0),
                "reason": reason,
                "detail": kill.get("detail"),
                "follow_up": follow_up,
                "debt_id": outcome.get("debt_id"),
            }, sort_keys=True) + "\n")
    except Exception as exc:
        LOG.warning("watchdog kill log write failed: %s", exc)
    _save_idempotency_record(state_file, idem_key, outcome)
    comment = _redact(_format_kaneo_comment(family, order_path, f"killed:{reason}", "", ts_tsi), secret)
    k_ok, k_st = _record_kaneo(cfg, vcfg, secret, card_key, task_id, comment, kaneo_poster, kaneo_transport)
    outcome["kaneo_recorded"], outcome["kaneo_status"] = k_ok, k_st
    LOG.warning("session watchdog killed family=%s card=%s reason=%s", family, card_key, reason)
    return outcome


@activity.defn
def dispatch_vm_chief_order(
    cfg: dict,
    family: str,
    order_path: str,
    card_key: str = "",
    attempt_key: str = "",
    conversation_id: str | None = None,
    task_id: str = "",
    capability_tier: str = "",
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    kaneo_poster: Callable[..., dict] | None = None,
    legacy_dispatch: Callable[[], dict] | None = None,
    kaneo_transport: Callable[..., tuple[int, dict]] | None = None,
    routing_decision: dict[str, Any] | None = None,
    visibility_store: Any = None,
    refusal_ledger: Any = None,
) -> dict:
    """Dispatch a family chief order inside the Linux VM and record outcome in Kaneo + Temporal."""
    vcfg = cfg["vm_dispatch"]
    if not vcfg.get("enabled", False):
        if legacy_dispatch is not None:
            res = dict(legacy_dispatch())
        else:
            res = {"orders": str(order_path), "action": "would_send", "gui_lock": "not_used"}
        res["mode"] = "legacy_dry_run"
        return res

    fam = validate_family(family, vcfg.get("families") or [])
    check_hold_markers(
        vcfg.get("hold_dir", "~/grok-handover/locks"),
        fam,
        card_key,
        vcfg.get("released_cards") or [],
    )

    idem_key = attempt_key or f"{card_key}:{order_path}:1"
    state_file = _resolve_state_file(vcfg.get("state_file", "var/vm_dispatch/idempotency.json"))
    existing = _load_idempotency_store(state_file).get(idem_key)
    if existing is not None:
        return {**existing, "idempotent_replay": True}

    context_dispatch_text = None
    if fam == "CON" and order_path:
        from . import ev_pnc_registry as _ev

        _op = pathlib.Path(os.path.expanduser(str(order_path)))
        if _op.is_file():
            _text = _op.read_text(encoding="utf-8", errors="replace")
            try:
                _resolved = _ev.resolve_text(_text, cfg, companion=_ev.companion_text(_op))
            except _ev.ContextResolutionError as exc:
                raise VmDispatchError(str(exc), {"action": "refused", "reason": "ev_pnc_context_routing"}) from exc
            if _resolved:
                _declared = re.findall(r"(?im)^Repository:[ \t]*(\S+)", _text)
                if any(v != _resolved for v in _declared):
                    raise VmDispatchError(
                        "ev_pnc_context_mismatch: order repository differs from resolved context repository",
                        {"action": "refused", "reason": "ev_pnc_context_routing"},
                    )
                if not _declared:
                    context_dispatch_text = _text.rstrip() + f"\nRepository: {_resolved}\n"

    cmd = build_dispatch_command(cfg, fam, order_path, conversation_id=conversation_id)
    timeout_s = int(vcfg.get("timeout_s", 2700))
    secret = load_vm_secret(vcfg.get("kaneo_secret_file", ""))
    exec_fn = runner or _default_runner
    ts_tsi = _now_tsi()
    from . import config as _cfg_mod
    import contextlib
    import inspect as _inspect
    import re as _re
    from . import locks as _locks
    from . import model_routing as _mr

    runner_accepts_env = (runner is None) or ("env" in _inspect.signature(exec_fn).parameters)
    dispatch_env: dict[str, str] = {**os.environ}
    routed: dict[str, Any] | None = None
    norm_tier = str(capability_tier or "").strip().lower()
    resolved_effort = ""

    effective_routing = routing_decision if routing_decision is not None else vcfg.get("routing_decision")
    if effective_routing is not None:
        try:
            routed = _mr.validate_routing_decision(effective_routing)
        except (_mr.InvalidRoutingAttributeError, _mr.MissingRoutingDecisionError) as exc:
            _mr.record_routing_refusal(card_key=card_key or fam, family=fam, reason=str(exc), ledger=refusal_ledger)
            raise
    elif visibility_store is not None:
        try:
            routed = _mr.require_routing_decision(card_key or fam, visibility_store=visibility_store)
        except (_mr.MissingRoutingDecisionError, _mr.InvalidRoutingAttributeError, _mr.RoutingVisibilityUnavailableError) as exc:
            _mr.record_routing_refusal(card_key=card_key or fam, family=fam, reason=str(exc), ledger=refusal_ledger)
            raise
    else:
        tier_map = _cfg_mod.chief_feed_env()["tier_effort_map"]
        if not norm_tier and order_path:
            op = pathlib.Path(os.path.expanduser(str(order_path)))
            if op.is_file():
                otxt = op.read_text(encoding="utf-8", errors="replace")
                tm = _re.search(r"(?im)^(?:CapabilityTier|Tier|Effort):\s*(\S+)", otxt)
                if tm:
                    norm_tier = tm.group(1).strip().lower()
        if norm_tier and norm_tier in tier_map:
            routed = _mr.resolve_routing_for_capability_tier(
                card_key=card_key or fam,
                family=fam,
                capability_tier=norm_tier,
                ledger=refusal_ledger,
            )
        elif runner_accepts_env or bool(vcfg.get("require_routed_tier")) or bool(vcfg.get("require_routing")):
            # Re-score from explicit sources (order Band header, effort label such as xhigh) before refusing.
            from . import missing_tier_recovery as _mtr
            rescored = _mtr.rescore_unrouted_card(
                {
                    "family": fam,
                    "card": {
                        "card_key": card_key or fam,
                        "order_path": str(order_path or ""),
                        "attempt_key": attempt_key or "",
                        "capability_tier": capability_tier or "",
                    },
                    "record_reauthor": False,
                }
            )
            if rescored.get("action") == "scored" and isinstance(rescored.get("routing_decision"), dict):
                routed = dict(rescored["routing_decision"])
            reason = (
                f"missing or unknown routed capability_tier {capability_tier!r} and no routing_decision "
                f"for {card_key or fam}; refusing default effort/model/thinking"
            )
            if routed is None and rescored.get("action") == "reauthor":
                reason += "; sent for order re-authoring"
            if routed is None:
                _mr.record_routing_refusal(card_key=card_key or fam, family=fam, reason=reason, ledger=refusal_ledger)
                raise MissingCapabilityTierError(reason)

    if routed is not None:
        from .order_debt_floor import preserve_order_debt_floor
        try:
            preserved_routing = preserve_order_debt_floor(routed, order_path)
        except _mr.InvalidRoutingAttributeError as exc:
            _mr.record_routing_refusal(card_key=card_key or fam, family=fam, reason=str(exc), ledger=refusal_ledger)
            raise
        if preserved_routing != routed:
            routed = preserved_routing
            norm_tier = str(routed["effort"]).lower()
        resolved_effort = str(routed["effort"])
        norm_tier = norm_tier or str(routed["tier"]).lower()
        try:
            concrete_model = _mr.resolve_adapter_model(str(routed["model"]), resolved_effort)
        except _mr.InvalidRoutingAttributeError as exc:
            _mr.record_routing_refusal(card_key=card_key or fam, family=fam, reason=str(exc), ledger=refusal_ledger)
            raise
        declared_concrete = str(routed.get("concrete_model") or "").strip()
        if declared_concrete and declared_concrete != concrete_model:
            err = _mr.InvalidRoutingAttributeError(
                f"routing_decision concrete_model {declared_concrete!r} disagrees with adapter resolution {concrete_model!r}"
            )
            _mr.record_routing_refusal(card_key=card_key or fam, family=fam, reason=str(err), ledger=refusal_ledger)
            raise err
        from . import agent_economics_ledger as _ael_complete

        try:
            routed = _ael_complete.complete_live_routing(
                {**routed, "concrete_model": concrete_model},
                evidence=_ael_complete.order_debt_evidence(order_path),
            )
        except (_mr.InvalidRoutingAttributeError, _mr.MissingRoutingDecisionError) as exc:
            _mr.record_routing_refusal(card_key=card_key or fam, family=fam, reason=str(exc), ledger=refusal_ledger)
            raise
        dispatch_env.update(
            {
                "AGY_MODEL": concrete_model,
                "AGY_LOGICAL_MODEL": str(routed["model"]),
                "AGY_EFFORT": resolved_effort,
                "AGY_THINKING_MODE": str(routed["thinking_mode"]),
                "AGY_THINKING_BUDGET": str(routed["thinking_budget"]),
                "AGY_MAX_OUTPUT_TOKENS": str(routed.get("max_output_tokens") or 4096),
                "AGY_QUOTA_BAND": str(routed.get("quota_band") or "GREEN"),
                "CHIEF_CAPABILITY_TIER": norm_tier,
            }
        )

    if routed is not None:
        # Golden rule: the routing record is persisted (append-only Postgres ledger) BEFORE agy starts.
        # A failed write refuses the dispatch (fail closed); the chief workflow routes the refusal to
        # debt/escalation instead of blocking the family.
        from . import agent_economics_ledger as _ael

        wf_id = run_id = None
        try:
            if activity.in_activity():
                _info = activity.info()
                wf_id, run_id = _info.workflow_id, _info.workflow_run_id
        except Exception:
            wf_id = run_id = None
        from . import quota_budget as _qb
        try:
            verdict = _qb.evaluate_admission({**dict(routed), "family": routed.get("family") or fam, "card_key": routed.get("card_key") or card_key or fam}, consume_pace=True)
        except Exception:
            verdict = {"admit": True, "wait": False, "reason": "budget_check_unavailable"}
        if verdict.get("wait"):
            try:
                if not str(verdict.get("reason") or "").startswith("pace_"):
                    _qb.PgBudgetStore().record_wait(
                        family=fam,
                        card_key=card_key or fam,
                        tier=str(verdict.get("tier") or ""),
                        band=str(verdict.get("band") or ""),
                        reason=str(verdict.get("reason") or ""),
                    )
            except Exception:
                pass
            return {
                "mode": "vm_dispatch",
                "family": fam,
                "order": str(order_path),
                "card_key": card_key,
                "attempt_key": idem_key,
                "status": "quota_wait",
                "reason": str(verdict.get("reason") or "quota_budget"),
                "tier": str(verdict.get("tier") or ""),
                "quota_band": str(verdict.get("band") or ""),
                "bucket": {
                    "running": verdict.get("running"),
                    "units_used_hour": verdict.get("units_used_hour"),
                    "hourly_budget": verdict.get("hourly_budget"),
                    "reason": verdict.get("reason"),
                },
                "waited_seconds": 0,
                "routing_decision": _mr.build_routing_memo(routed),
            }
        try:
            _ael.record_dispatch_routing(
                routed,
                ledger=refusal_ledger if isinstance(refusal_ledger, _ael.PgAgentEconomicsLedger) else None,
                family=fam,
                card_key=card_key or fam,
                workflow_id=wf_id,
                run_id=run_id,
                attempt_key=attempt_key or card_key or fam,
                capability_tier=norm_tier or None,
                status="dispatched",
            )
        except _ael.RoutingLedgerWriteError as exc:
            _mr.record_routing_refusal(
                card_key=card_key or fam, family=fam, reason=f"routing_ledger_write_failed: {exc}", ledger=refusal_ledger
            )
            raise

    lcfg = cfg.get("locks") or {}
    kill_decision = None
    rotation_service = None
    rotation_plan = None
    try:
        with contextlib.ExitStack() as stack:
            if lcfg.get("enabled"):
                lm = _locks.LockManager(lcfg)
                owner = f"vm_dispatch:{fam}:{idem_key}"
                stack.enter_context(lm.hold(_locks.resources.family_slot(fam), owner))
                if card_key:
                    stack.enter_context(lm.hold(_locks.resources.worktree(card_key), owner))
            if context_dispatch_text is not None:
                import tempfile

                _source = pathlib.Path(os.path.expanduser(str(order_path)))
                _fd, _derived = tempfile.mkstemp(prefix=".ev-context-", suffix=".md", dir=str(_source.parent))
                stack.callback(lambda name=_derived: pathlib.Path(name).unlink(missing_ok=True))
                with os.fdopen(_fd, "w", encoding="utf-8") as _fh:
                    _fh.write(context_dispatch_text)
                cmd = list(cmd)
                cmd[2] = _derived
            if runner is None:
                cmd = ensure_isolated_dispatch_command(cmd)
            rotation_cfg = vcfg.get("conversation_rotation") or {}
            if runner is None and _default_runner is _ORIGINAL_DEFAULT_RUNNER and rotation_cfg.get("enabled", True):
                from .conversation_rotation import RotationError
                from .conversation_rotation_adapters import production_service

                try:
                    rotation_service = production_service(dispatch_env, rotation_cfg, secret=secret)
                    rotation_wf = rotation_run = ""
                    try:
                        if activity.in_activity():
                            _rotation_info = activity.info()
                            rotation_wf, rotation_run = _rotation_info.workflow_id, _rotation_info.workflow_run_id
                    except Exception:
                        pass
                    rotation_plan = rotation_service.prepare(
                        fam,
                        conversation_id=conversation_id,
                        card_key=card_key,
                        workflow_id=rotation_wf,
                        run_id=rotation_run,
                    )
                    for _key in ("CHIEF_ROTATION_FRESH", "CHIEF_ROTATED_CONVERSATION", "CHIEF_HANDOFF_SUMMARY"):
                        dispatch_env.pop(_key, None)
                    if rotation_plan.fresh:
                        cmd = list(cmd[:3])
                        cmd = ensure_rotation_dispatch_command(cmd)
                        dispatch_env.update({
                            "CHIEF_ROTATION_FRESH": "1",
                            "CHIEF_ROTATED_CONVERSATION": rotation_plan.old_conversation,
                            "CHIEF_HANDOFF_SUMMARY": rotation_plan.summary,
                        })
                        LOG.info(
                            "chief conversation rotated: family=%s card=%s previous_context_tokens=%s summary_chars=%s",
                            fam, card_key, rotation_plan.context_tokens, len(rotation_plan.summary),
                        )
                except RotationError as exc:
                    raise VmDispatchError(str(exc), {"action": "refused", "reason": "conversation_rotation_failed"}) from exc
            kill_decision = None
            wcfg = vcfg.get("session_watchdog") or {}
            if runner is None and _default_runner is _ORIGINAL_DEFAULT_RUNNER and wcfg.get("enabled", True):
                from . import session_watchdog as _sw

                proc, kill_decision = _sw.run_monitored(
                    cmd,
                    timeout=timeout_s,
                    env=dispatch_env,
                    tier=_sw.tier_for(
                        (routed or {}).get("tier") or (routed or {}).get("routing_tier"),
                        (routed or {}).get("concrete_model") or dispatch_env.get("AGY_MODEL"),
                        resolved_effort or norm_tier,
                    ),
                    order_path=str(order_path),
                    cfg=wcfg,
                )
            elif runner_accepts_env:
                proc = exec_fn(cmd, timeout=timeout_s, env=dispatch_env)
            else:
                proc = exec_fn(cmd, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        outcome = _redact(
            {
                "mode": "vm_dispatch",
                "family": fam,
                "order": str(order_path),
                "card_key": card_key,
                "attempt_key": idem_key,
                "exit_code": -1,
                "conversation_id": conversation_id,
                "status": "timeout",
                "result_path": "",
                "timestamp_tsi": ts_tsi,
            },
            secret,
        )
        _save_idempotency_record(state_file, idem_key, outcome)
        comment = _redact(_format_kaneo_comment(fam, str(order_path), "timeout", "", ts_tsi), secret)
        k_ok, k_st = _record_kaneo(cfg, vcfg, secret, card_key, task_id, comment, kaneo_poster, kaneo_transport)
        outcome["kaneo_recorded"], outcome["kaneo_status"] = k_ok, k_st
        raise DispatchTimeoutError(f"VM dispatch timed out after {timeout_s}s", outcome=outcome) from exc

    if kill_decision is not None:
        from . import session_watchdog as _sw

        outcome = _record_watchdog_kill(
            cfg, vcfg, secret, kill_decision,
            family=fam, order_path=str(order_path), card_key=card_key, idem_key=idem_key,
            state_file=state_file, ts_tsi=ts_tsi, task_id=task_id, routed=routed,
            kaneo_poster=kaneo_poster, kaneo_transport=kaneo_transport,
            reauthor=_sw.order_caused_stall(str(order_path)),
        )
        raise VmDispatchFailure(
            f"VM dispatch killed by session watchdog: family={fam} card={card_key} reason={kill_decision.get('reason')}",
            outcome=outcome,
        )
    result_path = _extract_result_path(proc.stdout)
    parsed = _parse_result_file(result_path)
    exit_code = int(parsed["exit_code"])
    status = str(parsed["status"])
    ok = proc.returncode == 0 and exit_code == 0 and status == "ok"
    blocked_reason = agent_blocked_reason(parsed.get("result")) if ok else ""
    if blocked_reason:
        ok = False
    from . import quota_governor as _qg
    err_blob = f"{proc.stderr or ''}\n{proc.stdout or ''}\n{parsed.get('result') or ''}"
    quota_hit = (not ok) and _qg.is_quota_error_text(err_blob)
    final_status = "ok" if ok else ("agent_blocked" if blocked_reason else ("quota_backoff" if quota_hit else "failed"))

    if rotation_plan is not None and rotation_plan.fresh:
        try:
            rotation_service.complete(fam, rotation_plan, parsed.get("conversation_id"))
        except Exception as exc:
            # The next dispatch reconciles the pending handoff from the saved family pointer.
            LOG.warning("chief conversation handoff acknowledgement failed for %s: %s", fam, type(exc).__name__)

    outcome = _redact(
        {
            "mode": "vm_dispatch",
            "family": parsed["family"],
            "order": parsed["order"],
            "card_key": card_key,
            "attempt_key": idem_key,
            "exit_code": exit_code if exit_code != 0 else proc.returncode,
            "conversation_id": parsed["conversation_id"],
            "status": final_status,
            **({"agent_blocked_reason": blocked_reason} if blocked_reason else {}),
            "result": parsed["result"],
            "result_path": str(result_path),
            "timestamp_tsi": ts_tsi,
            "idempotent_replay": False,
            "capability_tier": norm_tier,
            "effort": resolved_effort,
            "routing_decision": _mr.build_routing_memo(routed) if routed is not None else None,
            **(
                {
                    "conversation_rotation": {
                        "previous_conversation_id": rotation_plan.old_conversation,
                        "previous_context_tokens": rotation_plan.context_tokens,
                        "summary": rotation_plan.summary,
                    }
                }
                if rotation_plan is not None and rotation_plan.fresh
                else {}
            ),
        },
        secret,
    )
    comment = _redact(_format_kaneo_comment(fam, str(order_path), final_status, str(result_path), ts_tsi), secret)
    k_ok, k_st = _record_kaneo(cfg, vcfg, secret, card_key, task_id, comment, kaneo_poster, kaneo_transport)
    outcome["kaneo_recorded"] = k_ok
    outcome["kaneo_status"] = k_st
    _save_idempotency_record(state_file, idem_key, outcome)
    LOG.info("vm_dispatch completed: family=%s card=%s status=%s", fam, card_key, final_status)

    if not ok:
        if quota_hit:
            raise QuotaExceededError(
                f"VM dispatch quota/429 backoff: family={fam} rc={proc.returncode} exit_code={exit_code} status={status}",
                outcome=outcome,
            )
        raise VmDispatchFailure(
            f"VM dispatch failed: family={fam} rc={proc.returncode} exit_code={exit_code} "
            f"status={final_status if blocked_reason else status}",
            outcome=outcome,
        )
    return outcome
