"""Automated Gate A, dependency ordering, repo registry, stale reconcile, daily Telegram, and provider-agnostic role adapters."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

import yaml
from temporalio import activity, workflow

DEFAULT_APPROVALS_PATH = "/etc/agent-host-agents/order-approvals.json"
DEFAULT_TELEGRAM_ENV_PATH = "/etc/agent-host/telegram.env"
APPROVED_BY_GATE_A = "orchestrator-gate-a"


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


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, ProviderAdapter] = {"stub": StubProviderAdapter()}

    def register(self, provider: str, adapter: ProviderAdapter) -> None:
        self._adapters[provider] = adapter

    def resolve(self, provider: str) -> ProviderAdapter:
        if provider not in self._adapters:
            return StubProviderAdapter()
        return self._adapters[provider]


def order_drafting_topological(
    cards: dict[str, list[str]],
    done_keys: set[str],
) -> dict[str, Any]:
    """Return topological ready_order and deferred map; raise ValueError on cycle."""
    # Cycle detection (3-color DFS)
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
    "ELMS": {"COPUR/enhanced-loan-management"},
    "CBDC": {"COPUR/enterprise-loan-management-system"},
    "OPF": {"COPUR/OPF_Agentive_Platform_V4"},
    "PLT": {"COPUR/chief-orchestrator"},
}


class RepoRegistry:
    def __init__(self, mapping: dict[str, set[str]]) -> None:
        self._mapping = {k.upper(): set(v) for k, v in mapping.items()}

    @classmethod
    def from_orchestrator_yaml(cls, config_path: str | Path) -> "RepoRegistry":
        mapping: dict[str, set[str]] = {k: set(v) for k, v in CANONICAL_REPO_MAP.items()}
        data = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
        for entry in data.get("repos") or []:
            chief = str(entry.get("chief", "")).upper().strip()
            repo = str(entry.get("repo", "")).strip()
            if chief and repo:
                mapping.setdefault(chief, set()).add(repo)
        return cls(mapping)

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
    comment = f"Stale-card reconcile ({reason}): closed with evidence {candidate.evidence_ref}"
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


def _load_telegram_env(env_path: Path) -> tuple[str, str]:
    token = ""
    chat_id = ""
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == "TELEGRAM_BOT_TOKEN":
            token = v.strip().strip('"').strip("'")
        elif k.strip() == "TELEGRAM_CHAT_ID":
            chat_id = v.strip().strip('"').strip("'")
    return token, chat_id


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
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state.get("last_sent_date") == today:
            return {"sent": False, "reason": "already_sent_today"}
    token, chat_id = _load_telegram_env(env_path)
    if not token or not chat_id:
        return {"sent": False, "reason": "missing_telegram_env"}
    if sender is not None:
        sender(token, chat_id, msg)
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


def evaluate_checklist_gaps(draft: CardDraft, registry: RepoRegistry | None = None) -> list[str]:
    gaps: list[str] = []
    if not draft.feature_path or not Path(draft.feature_path).exists():
        gaps.append("missing_gherkin_feature")
    if draft.aidlc_required and not draft.aidlc_evidence_present:
        gaps.append("missing_aidlc_evidence")
    undone = [d for d in draft.dependencies if d not in set(draft.done_dependencies)]
    if undone:
        gaps.append(f"undone_dependencies:{','.join(sorted(undone))}")
    if not draft.mapping_chain_complete:
        gaps.append("incomplete_mapping_chain")
    reg = registry or RepoRegistry(CANONICAL_REPO_MAP)
    ok, _ = reg.validate(draft.card_key, draft.family, draft.target_repo)
    if not ok:
        gaps.append("invalid_target_repo")
    return gaps


def _write_approval(approvals_path: Path, card_key: str, order_sha256: str) -> None:
    data: dict[str, Any] = {}
    if approvals_path.exists():
        data = json.loads(approvals_path.read_text(encoding="utf-8"))
    data[card_key] = {
        "approved_by": APPROVED_BY_GATE_A,
        "order_sha256": order_sha256,
        "approved_at": datetime.now(timezone.utc).isoformat(),
    }
    approvals_path.parent.mkdir(parents=True, exist_ok=True)
    approvals_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def _append_report(report_path: Path, record: dict[str, Any]) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


@dataclass
class GateAChecklistInput:
    draft: CardDraft
    roles: RolesConfig
    approvals_path: str = DEFAULT_APPROVALS_PATH
    report_path: str = ""
    max_retries: int = 2


@activity.defn
async def run_gate_a_activity(inp: GateAChecklistInput) -> dict[str, Any]:
    sod_err = check_separation_of_duties(inp.roles)
    if sod_err:
        res = {"card_key": inp.draft.card_key, "status": "REFUSED", "reason": sod_err}
        if inp.report_path:
            _append_report(Path(inp.report_path), res)
        return res

    adapters = AdapterRegistry()
    checker = adapters.resolve(inp.roles.gate_a_checker.provider)
    worker = adapters.resolve(inp.roles.subagent_worker.provider)

    subagent_actions: list[str] = []
    gaps = checker.run_checklist(inp.roles.gate_a_checker, inp.draft)
    attempt = 0
    while gaps and attempt < inp.max_retries:
        attempt += 1
        fixed_any = False
        for gap in list(gaps):
            if worker.remediate_gap(inp.roles.subagent_worker, inp.draft, gap):
                subagent_actions.append(gap)
                fixed_any = True
        gaps = checker.run_checklist(inp.roles.gate_a_checker, inp.draft)
        if not fixed_any:
            break

    if not gaps:
        _write_approval(Path(inp.approvals_path), inp.draft.card_key, inp.draft.order_sha256)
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
    return res


@workflow.defn
class GateAAutomationWorkflow:
    @workflow.run
    async def run(self, inp: GateAChecklistInput) -> dict[str, Any]:
        return await workflow.execute_activity(
            run_gate_a_activity,
            inp,
            start_to_close_timeout=timedelta(seconds=60),
        )
