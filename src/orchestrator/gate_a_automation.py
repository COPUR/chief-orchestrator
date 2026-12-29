"""Automated Gate A, dependency ordering, repo registry, stale reconcile, daily Telegram, and provider-agnostic role adapters."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

import yaml
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

DEFAULT_APPROVALS_PATH = "/etc/agent-host-agents/order-approvals.json"
DEFAULT_TELEGRAM_ENV_PATH = "/etc/agent-host/telegram.env"
APPROVED_BY_GATE_A = "orchestrator-gate-a"

_SECRET_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{12,}"),
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)(token|secret|password|api[_-]?key)\s*[:=]\s*\S+"),
)


def redact_secrets(text: str) -> str:
    out = text
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def build_workflow_id(feature_short: str, activity_name: str) -> str:
    return (
        "/plt/gate-a-automation/automated-gate-a-governance/mvp-1/"
        f"{feature_short}/v01/{activity_name}"
    )


@dataclass(frozen=True)
class RoleModelConfig:
    provider: str
    model: str
    effort: str


@dataclass(frozen=True)
class RolesConfig:
    drafter: RoleModelConfig
    gate_a_checker: RoleModelConfig
    subagent_worker: RoleModelConfig


def load_roles_config_from_yaml(config_path: str | Path) -> RolesConfig:
    data = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    raw_roles = (data.get("gate_a") or {}).get("roles") or {}
    required = ("drafter", "gate_a_checker", "subagent_worker")
    parsed: dict[str, RoleModelConfig] = {}
    for role in required:
        entry = raw_roles.get(role) or {}
        provider = str(entry.get("provider", "")).strip()
        model = str(entry.get("model", "")).strip()
        effort = str(entry.get("effort", "")).strip()
        if not provider or not model or not effort:
            raise ValueError(f"role '{role}' must define provider, model, and effort")
        parsed[role] = RoleModelConfig(provider=provider, model=model, effort=effort)
    return RolesConfig(
        drafter=parsed["drafter"],
        gate_a_checker=parsed["gate_a_checker"],
        subagent_worker=parsed["subagent_worker"],
    )


def check_separation_of_duties(roles: RolesConfig) -> str | None:
    if (roles.drafter.provider, roles.drafter.model) == (
        roles.gate_a_checker.provider,
        roles.gate_a_checker.model,
    ):
        return "separation_of_duties_violation"
    return None


class ProviderAdapter(Protocol):
    def run_checklist(self, role_cfg: RoleModelConfig, draft: "CardDraft") -> list[str]: ...
    def remediate_gap(self, role_cfg: RoleModelConfig, draft: "CardDraft", gap: str) -> bool: ...


class StubProviderAdapter:
    """Deterministic provider adapter for testing and config-driven provider swaps."""

    def run_checklist(self, role_cfg: RoleModelConfig, draft: "CardDraft") -> list[str]:
        return evaluate_checklist_gaps(draft)

    def remediate_gap(self, role_cfg: RoleModelConfig, draft: "CardDraft", gap: str) -> bool:
        if gap == "missing_gherkin_feature" and draft.feature_path:
            p = Path(draft.feature_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"Feature: Generated for {draft.card_key}\n", encoding="utf-8")
            return True
        if gap == "missing_aidlc_evidence":
            draft.aidlc_evidence_present = True
            return True
        return False


class MissingRegistryError(RuntimeError):
    """Raised when Gate A executes without an installed provider AdapterRegistry."""


class UnparseableCardIdError(ValueError):
    """Raised when a draft has a missing, zero, placeholder, or mismatched card key."""


class KaneoCardNotFoundError(RuntimeError):
    """Raised when a Kaneo task cannot be found (absent or HTTP 404)."""


_VALID_CARD_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]*-[1-9][0-9]*$")


def validate_card_key(card_key: str) -> str:
    key = (card_key or "").strip().upper()
    if not _VALID_CARD_KEY_RE.fullmatch(key):
        raise UnparseableCardIdError(f"invalid card key: {card_key!r}")
    return key


class AdapterRegistry:
    """Fail-closed provider registry: unknown providers raise KeyError; stub allowed only when allow_stub=True."""

    def __init__(self, *, allow_stub: bool = False) -> None:
        self._adapters: dict[str, ProviderAdapter] = {}
        if allow_stub:
            self._adapters["stub"] = StubProviderAdapter()

    def register(self, provider: str, adapter: ProviderAdapter) -> None:
        self._adapters[provider] = adapter

    def resolve(self, provider: str) -> ProviderAdapter:
        if provider not in self._adapters:
            raise KeyError(f"unknown provider: {provider}")
        return self._adapters[provider]


def order_drafting_topological(
    cards: dict[str, list[str]],
    done_keys: set[str],
) -> dict[str, Any]:
    """Return topological ready_order and deferred map; raise ValueError on cycle."""
    state: dict[str, int] = {}

    def dfs(node: str, stack: list[str]) -> None:
        state[node] = 1
        for dep in cards.get(node, []):
            if dep not in cards:
                continue
            if state.get(dep, 0) == 1:
                cycle = stack[stack.index(dep) :] + [dep]
                raise ValueError(f"Dependency cycle detected: {' -> '.join(cycle)}")
            if state.get(dep, 0) == 0:
                dfs(dep, stack + [dep])
        state[node] = 2

    for k in sorted(cards):
        if state.get(k, 0) == 0:
            dfs(k, [k])

    ready_order: list[str] = []
    satisfied = set(done_keys)
    remaining = set(cards.keys())

    while True:
        progressed = False
        for k in sorted(remaining):
            deps = cards[k]
            if all(d in satisfied for d in deps):
                ready_order.append(k)
                satisfied.add(k)
                remaining.remove(k)
                progressed = True
        if not progressed:
            break

    deferred = {
        k: [d for d in cards[k] if d not in satisfied]
        for k in sorted(remaining)
    }
    return {"ready_order": ready_order, "deferred": deferred}


CANONICAL_REPO_MAP: dict[str, set[str]] = {
    "LP": {"COPUR/LoanPayment_POC"},
    "LEND": {"COPUR/enhanced-loan-management"},
    "ELMS": {"COPUR/enhanced-loan-management", "COPUR/enterprise-loan-management-system"},
    "CBDC": {"COPUR/enterprise-loan-management-system"},
    "OPF": {"COPUR/OPF_Agentive_Platform_V4"},
    "DEN": {"COPUR/daily-ev-news-agent"},
    "MSF": {"COPUR/MasruFi_Framework"},
    "CON": {"COPUR/EV_PnC_Consent_decision"},
    "PLT": {"COPUR/chief-orchestrator", "COPUR/EV_PNC_docs"},
}


class RepoRegistry:
    def __init__(self, mapping: dict[str, set[str]]) -> None:
        self._mapping = {k.upper(): set(v) for k, v in mapping.items()}

    @classmethod
    def from_config_dict(cls, data: dict[str, Any] | None) -> "RepoRegistry":
        mapping: dict[str, set[str]] = {k: set(v) for k, v in CANONICAL_REPO_MAP.items()}
        for entry in (data or {}).get("repos") or []:
            if not isinstance(entry, dict):
                continue
            chief = str(entry.get("chief", "")).upper().strip()
            repo = str(entry.get("repo", "")).strip()
            if chief and repo:
                mapping.setdefault(chief, set()).add(repo)
        return cls(mapping)

    @classmethod
    def from_orchestrator_yaml(cls, config_path: str | Path) -> "RepoRegistry":
        data = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
        return cls.from_config_dict(data if isinstance(data, dict) else {})

    def validate(self, card_key: str, family: str, target_repo: str) -> tuple[bool, str]:
        prefix = card_key.split("-", 1)[0].upper() if "-" in card_key else ""
        fam = family.upper().strip()
        allowed = self._mapping.get(prefix) or self._mapping.get(fam)
        if not allowed:
            return False, f"unknown family/prefix ({prefix or fam})"
        if target_repo not in allowed:
            return False, f"repo mismatch for {card_key}: got {target_repo}, allowed {sorted(allowed)}"
        return True, "ok"


@dataclass
class StaleCardCandidate:
    card_key: str
    on_main: bool = False
    source_closed: bool = False
    evidence_ref: str = ""


def reconcile_stale_card(
    candidate: StaleCardCandidate,
    kaneo_comment: Callable[[str, str], None],
) -> dict[str, Any]:
    if not candidate.on_main and not candidate.source_closed:
        return {"card_key": candidate.card_key, "action": "kept_open", "reason": "active"}
    if not candidate.evidence_ref.strip():
        return {
            "card_key": candidate.card_key,
            "action": "kept_open",
            "reason": "missing_verifiable_evidence",
        }
    reason = "already_on_main" if candidate.on_main else "source_closed"
    comment = redact_secrets(
        f"Stale-card reconcile ({reason}): closed with evidence {candidate.evidence_ref}"
    )
    kaneo_comment(candidate.card_key, comment)
    return {
        "card_key": candidate.card_key,
        "action": "closed",
        "reason": reason,
        "evidence_ref": candidate.evidence_ref,
    }


@dataclass(frozen=True)
class HumanDecisionItem:
    card_key: str
    title: str
    requires_human_decision: bool


def format_turkish_human_decision_message(items: list[HumanDecisionItem]) -> str:
    human_only = [i for i in items if i.requires_human_decision]
    if not human_only:
        return ""
    lines = ["Gunluk insan karari bekleyen maddeler:"]
    for item in human_only:
        lines.append(f"- {item.card_key}: {item.title}")
    return "\n".join(lines)


def _load_telegram_env(env_path: Path) -> dict[str, str]:
    vals: dict[str, str] = {}
    if not env_path.exists():
        return vals
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


def _default_telegram_sender(
    token: str,
    chat_id: str,
    message: str,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": message}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    with opener(req, timeout=15) as resp:
        status = getattr(resp, "status", 200)
        if int(status) >= 400:
            raise RuntimeError(f"telegram_http_{status}")


def send_daily_human_decision_telegram(
    items: list[HumanDecisionItem],
    today: str,
    state_path: Path,
    env_path: Path = Path(DEFAULT_TELEGRAM_ENV_PATH),
    sender: Callable[[str, str, str], None] | None = None,
) -> dict[str, Any]:
    msg = format_turkish_human_decision_message(items)
    if not msg:
        return {"sent": False, "reason": "no_human_decision_items"}
    env_vals = _load_telegram_env(env_path)
    token = env_vals.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = env_vals.get("TELEGRAM_ALLOWED_CHAT_ID") or env_vals.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return {"sent": False, "reason": "missing_telegram_env"}
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state.get("last_sent_date") == today:
            return {"sent": False, "reason": "already_sent_today"}
    send_fn = sender or _default_telegram_sender
    try:
        send_fn(token, chat_id, msg)
    except Exception:
        return {"sent": False, "reason": "delivery_error"}
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"last_sent_date": today}), encoding="utf-8")
    return {"sent": True, "date": today, "count": len([i for i in items if i.requires_human_decision])}


@dataclass
class CardDraft:
    card_key: str
    family: str
    target_repo: str
    order_sha256: str
    feature_path: str
    aidlc_required: bool
    aidlc_evidence_present: bool
    dependencies: list[str] = field(default_factory=list)
    done_dependencies: list[str] = field(default_factory=list)
    mapping_chain_complete: bool = True
    card_text: str | None = None


def _has_embedded_gherkin(card_text: str | None) -> bool:
    txt = str(card_text or "")
    return bool(re.search(r"(?m)^\s*Feature:\s+\S", txt) and re.search(r"(?m)^\s*Scenario(?:\s+Outline)?:\s+\S", txt))


def _is_valid_repo_relative_feature(feature_path: str) -> bool:
    fp = str(feature_path or "").strip()
    if not fp or not fp.endswith(".feature"):
        return False
    if fp.startswith("/") or fp.startswith("~") or ".." in Path(fp).parts:
        return False
    return True


def evaluate_checklist_gaps(
    draft: CardDraft,
    registry: RepoRegistry | None = None,
    *,
    repo_registry: RepoRegistry | None = None,
) -> list[str]:
    gaps: list[str] = []
    fp = str(draft.feature_path or "").strip()
    # A relative feature must not be satisfied by stray files in the orchestrator's working directory.
    has_local = bool(fp and Path(fp).is_absolute() and Path(fp).exists())
    has_rel_embedded = _is_valid_repo_relative_feature(fp) and _has_embedded_gherkin(draft.card_text)
    if not has_local and not has_rel_embedded:
        gaps.append("missing_gherkin_feature")
    if draft.aidlc_required and not draft.aidlc_evidence_present:
        gaps.append("missing_aidlc_evidence")
    undone = [d for d in draft.dependencies if d not in set(draft.done_dependencies)]
    if undone:
        gaps.append(f"undone_dependencies:{','.join(sorted(undone))}")
    if not draft.mapping_chain_complete:
        gaps.append("incomplete_mapping_chain")
    reg = repo_registry or registry or RepoRegistry(CANONICAL_REPO_MAP)
    ok, _ = reg.validate(draft.card_key, draft.family, draft.target_repo)
    if not ok:
        gaps.append("invalid_target_repo")
    if draft.card_text is not None:
        sizing = check_card_sizing_estimate(draft.card_text)
        if not sizing["ok"]:
            for finding in sizing["findings"]:
                gaps.append(f"sizing_non_conforming:{finding}")
    return gaps


def write_approval_safe(
    approvals_path: Path,
    card_key: str,
    order_sha256: str,
    *,
    writer: Callable[[Path, str, str], None] | None = None,
) -> None:
    """Safely append an orchestrator-gate-a approval, preserving existing entries/notes and mode 0444."""
    if not card_key.strip() or not re.fullmatch(r"[0-9a-f]{64}", order_sha256.lower()):
        raise ValueError("invalid card_key or order_sha256")
    if writer is not None:
        writer(approvals_path, card_key, order_sha256)
        return

    approvals_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = approvals_path.parent / f".{approvals_path.name}.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            data: dict[str, Any] = {}
            if approvals_path.exists():
                raw = approvals_path.read_text(encoding="utf-8")
                try:
                    loaded = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"corrupt approvals JSON: {exc}") from exc
                if not isinstance(loaded, dict):
                    raise ValueError("approvals JSON root must be an object")
                data = loaded
                shutil.copyfile(approvals_path, approvals_path.with_suffix(".json.bak"))

            data[card_key] = {
                "approved_by": APPROVED_BY_GATE_A,
                "order_sha256": order_sha256,
                "approved_at": datetime.now(timezone.utc).isoformat(),
            }
            fd, tmp_name = tempfile.mkstemp(dir=str(approvals_path.parent), prefix=".approvals-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tmp_fh:
                    json.dump(data, tmp_fh, indent=2)
                    tmp_fh.write("\n")
                os.chmod(tmp_name, 0o444)
                os.replace(tmp_name, approvals_path)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _append_report(report_path: Path, record: dict[str, Any]) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def format_kaneo_decision_comment(result: dict[str, Any], roles: RolesConfig, order_sha256: str) -> str:
    status = result.get("status", "UNKNOWN")
    detail = result.get("reason") or (", ".join(result.get("gaps") or []) if result.get("gaps") else "ok")
    text = (
        f"[Gate A] status={status} role=gate_a_checker "
        f"provider={roles.gate_a_checker.provider} model={roles.gate_a_checker.model} "
        f"order_sha256={order_sha256} detail={detail}"
    )
    return redact_secrets(text)


@dataclass
class GateAChecklistInput:
    draft: CardDraft
    roles: RolesConfig
    approvals_path: str = DEFAULT_APPROVALS_PATH
    report_path: str = ""
    max_retries: int = 2
    config_path: str = ""
    activity_timeout_s: int = 300


def _emit_gate_a_heartbeat(detail: str) -> None:
    try:
        activity.heartbeat(detail)
    except RuntimeError:
        pass


async def execute_gate_a(
    inp: GateAChecklistInput,
    *,
    registry: AdapterRegistry | None = None,
    kaneo_comment: Callable[[str, str], None] | None = None,
    approval_writer: Callable[[Path, str, str], None] | None = None,
) -> dict[str, Any]:
    _emit_gate_a_heartbeat(f"start:{inp.draft.card_key}")
    try:
        validate_card_key(inp.draft.card_key)
    except UnparseableCardIdError as exc:
        res = {"card_key": inp.draft.card_key, "status": "needs_refinement", "reason": str(exc)}
        if inp.report_path:
            _append_report(Path(inp.report_path), res)
        return res

    sod_err = check_separation_of_duties(inp.roles)
    if sod_err:
        res = {"card_key": inp.draft.card_key, "status": "REFUSED", "reason": sod_err}
        if inp.report_path:
            _append_report(Path(inp.report_path), res)
        if kaneo_comment is not None:
            await asyncio.to_thread(
                kaneo_comment,
                inp.draft.card_key,
                format_kaneo_decision_comment(res, inp.roles, inp.draft.order_sha256),
            )
        return res

    if registry is None:
        raise MissingRegistryError("Gate A runtime provider registry is not installed")
    adapters = registry
    checker = adapters.resolve(inp.roles.gate_a_checker.provider)
    worker = adapters.resolve(inp.roles.subagent_worker.provider)

    subagent_actions: list[str] = []
    _emit_gate_a_heartbeat(f"checklist:{inp.draft.card_key}:0")
    gaps = await asyncio.to_thread(checker.run_checklist, inp.roles.gate_a_checker, inp.draft)
    attempt = 0
    while gaps and attempt < inp.max_retries:
        attempt += 1
        fixed_any = False
        for gap in list(gaps):
            _emit_gate_a_heartbeat(f"remediate:{inp.draft.card_key}:{attempt}:{gap}")
            if await asyncio.to_thread(worker.remediate_gap, inp.roles.subagent_worker, inp.draft, gap):
                subagent_actions.append(gap)
                fixed_any = True
        _emit_gate_a_heartbeat(f"checklist:{inp.draft.card_key}:{attempt}")
        gaps = await asyncio.to_thread(checker.run_checklist, inp.roles.gate_a_checker, inp.draft)
        if not fixed_any:
            break

    if not gaps:
        _emit_gate_a_heartbeat(f"approve:{inp.draft.card_key}")
        await asyncio.to_thread(
            write_approval_safe,
            Path(inp.approvals_path),
            inp.draft.card_key,
            inp.draft.order_sha256,
            writer=approval_writer,
        )
        res = {
            "card_key": inp.draft.card_key,
            "status": "APPROVED",
            "approved_by": APPROVED_BY_GATE_A,
            "subagent_actions": subagent_actions,
        }
    else:
        res = {
            "card_key": inp.draft.card_key,
            "status": "BLOCKED",
            "gaps": gaps,
            "subagent_actions": subagent_actions,
        }

    if inp.report_path:
        _append_report(Path(inp.report_path), res)
    if kaneo_comment is not None:
        _emit_gate_a_heartbeat(f"comment:{inp.draft.card_key}")
        await asyncio.to_thread(
            kaneo_comment,
            inp.draft.card_key,
            format_kaneo_decision_comment(res, inp.roles, inp.draft.order_sha256),
        )
    return res


_RUNTIME_HOOKS: dict[str, Any] = {}


def set_gate_a_runtime_hooks(
    *,
    registry: AdapterRegistry | None = None,
    kaneo_comment: Callable[[str, str], None] | None = None,
    approval_writer: Callable[[Path, str, str], None] | None = None,
    persist_verdicts: bool | None = None,
) -> None:
    if registry is not None:
        _RUNTIME_HOOKS["registry"] = registry
    if kaneo_comment is not None:
        _RUNTIME_HOOKS["kaneo_comment"] = kaneo_comment
    if approval_writer is not None:
        _RUNTIME_HOOKS["approval_writer"] = approval_writer
    if persist_verdicts is not None:
        _RUNTIME_HOOKS["persist_verdicts"] = persist_verdicts


def get_gate_a_runtime_hooks() -> dict[str, Any]:
    return dict(_RUNTIME_HOOKS)


def clear_gate_a_runtime_hooks() -> None:
    _RUNTIME_HOOKS.clear()


GATE_A_ACTIVITY_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    non_retryable_error_types=[
        "PermissionError",
        "KaneoAuthError",
        "KaneoCardNotFoundError",
        "MissingRegistryError",
        "UnparseableCardIdError",
        "ValueError",
        "KeyError",
    ],
)

_GATE_A_LOGGER = logging.getLogger("orchestrator.gate_a_worker")


def _record_terminal_failure_once(
    inp: GateAChecklistInput,
    err_type: str,
    msg: str,
    kaneo_comment: Callable[[str, str], None] | None,
) -> None:
    safe_msg = redact_secrets(msg)
    _GATE_A_LOGGER.error("[Gate A] terminal failure card=%s type=%s detail=%s", inp.draft.card_key, err_type, safe_msg)
    if kaneo_comment is not None:
        try:
            kaneo_comment(
                inp.draft.card_key,
                redact_secrets(f"[Gate A] status=FAILED type={err_type} order_sha256={inp.draft.order_sha256} detail={safe_msg}"),
            )
        except Exception:
            pass


GATE_A_NEGATIVE_STATUSES = ("BLOCKED", "REFUSED", "NEEDS_REFINEMENT")


def load_gate_a_verdicts() -> dict[str, Any]:
    from . import config as cfg_mod

    path = Path(cfg_mod.chief_feed_env()["gate_a_verdicts_path"])
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Gate A verdicts file must contain a JSON object")
    return data


def _update_gate_a_verdict(sha: str, update: Callable[[dict[str, Any] | None], dict[str, Any]]) -> dict[str, Any]:
    from . import config as cfg_mod

    path = Path(cfg_mod.chief_feed_env()["gate_a_verdicts_path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            data = load_gate_a_verdicts()
            existing = data.get(sha)
            result = update(existing if isinstance(existing, dict) else None)
            if result == existing:
                return result
            data[sha] = result
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".gate-a-verdicts-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2, sort_keys=True)
                    fh.write(chr(10))
                os.chmod(tmp, 0o644)
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            return result
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def record_gate_a_rejection(draft: CardDraft, result: dict[str, Any]) -> dict[str, Any]:
    """Persist a negative Gate A verdict as carry-forward debt and as the feed's redraft signal."""
    status = str(result.get("status") or "").upper()
    if status not in GATE_A_NEGATIVE_STATUSES:
        return result

    def update(existing: dict[str, Any] | None) -> dict[str, Any]:
        if existing and str(existing.get("status") or "").upper() in GATE_A_NEGATIVE_STATUSES:
            return existing
        from . import debt_escalation as de

        raw_gaps = result.get("gaps") or []
        gaps = [redact_secrets(str(g)) for g in raw_gaps] if isinstance(raw_gaps, list) else [redact_secrets(str(raw_gaps))]
        if not gaps:
            gaps = [redact_secrets(str(result.get("reason") or status.lower()))]
        debt = de.open_debt_store().record_debt(
            family=draft.family,
            repo=draft.target_repo,
            card_key=draft.card_key,
            gate="gate_a",
            finding="gate_a:" + "; ".join(gaps)[:500],
            severity="major",
            src_ref=f"gate-a:{draft.order_sha256}",
        )
        return {
            "card_key": draft.card_key,
            "family": draft.family,
            "status": status,
            "gaps": gaps,
            "debt_id": debt.get("debt_id", ""),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }

    return _update_gate_a_verdict(draft.order_sha256, update)


@activity.defn
async def run_gate_a_activity(inp: GateAChecklistInput) -> dict[str, Any]:
    kaneo_cb = _RUNTIME_HOOKS.get("kaneo_comment")
    try:
        result = await execute_gate_a(
            inp,
            registry=_RUNTIME_HOOKS.get("registry"),
            kaneo_comment=kaneo_cb,
            approval_writer=_RUNTIME_HOOKS.get("approval_writer"),
        )
        if _RUNTIME_HOOKS.get("persist_verdicts"):
            try:
                await asyncio.to_thread(record_gate_a_rejection, inp.draft, result)
            except Exception as exc:
                # The watcher reconciles completed Temporal workflows and retries persistence.
                _GATE_A_LOGGER.error(
                    "[Gate A] verdict persistence failed card=%s type=%s", inp.draft.card_key, type(exc).__name__
                )
        return result
    except MissingRegistryError as exc:
        raise ApplicationError(redact_secrets(str(exc)), type="MissingRegistryError", non_retryable=True) from exc
    except KaneoCardNotFoundError as exc:
        raise ApplicationError(redact_secrets(str(exc)), type="KaneoCardNotFoundError", non_retryable=True) from exc
    except PermissionError as exc:
        _record_terminal_failure_once(inp, "PermissionError", str(exc), kaneo_cb)
        raise ApplicationError(redact_secrets(str(exc)), type="PermissionError", non_retryable=True) from exc
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            _record_terminal_failure_once(inp, "KaneoAuthError", f"HTTP {exc.code}", kaneo_cb)
            raise ApplicationError(f"Kaneo auth error HTTP {exc.code}", type="KaneoAuthError", non_retryable=True) from exc
        raise


@workflow.defn
class GateAAutomationWorkflow:
    @workflow.run
    async def run(self, inp: GateAChecklistInput) -> dict[str, Any]:
        timeout_s = max(300, int(getattr(inp, "activity_timeout_s", 300) or 300))
        return await workflow.execute_activity(
            run_gate_a_activity,
            inp,
            start_to_close_timeout=timedelta(seconds=timeout_s),
            retry_policy=GATE_A_ACTIVITY_RETRY_POLICY,
        )


def check_card_sizing_estimate(card_text: str) -> dict[str, Any]:
    """Gate A estimation check: verify COSMIC / ISO 19761 CFP + E/X/R/W breakdown and SP grooming/velocity-only label."""
    from .sizing_skill import validate_card_sizing_estimate

    return validate_card_sizing_estimate(card_text)
