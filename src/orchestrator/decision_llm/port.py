"""DecisionPort and adapters (container rules-only, darwin loopback model + slot lock, linux stub)."""
from __future__ import annotations

import abc
import contextlib
import dataclasses
import fcntl
import json
import os
import pathlib
import urllib.error
import urllib.request

from .store import DECISION_TYPES

ALLOWED_SUGGESTIONS: dict[str, frozenset[str]] = {
    "card_readiness": frozenset({"ready", "not_ready"}),
    "route_to_chief": frozenset({"PLT", "DEN", "CON", "OPF", "LEND", "CBDC", "MSF", "ORCH"}),
    "rework_or_escalate": frozenset({"rework", "escalate"}),
    "prioritization": frozenset({"p0", "p1", "p2", "park"}),
    "dod_check": frozenset({"pass_suggested", "fail_suggested"}),
    "owner_question": frozenset({"needs_owner_yes", "needs_owner_no"}),
}


@dataclasses.dataclass
class DecisionRequest:
    decision_type: str
    subject: dict
    facts: dict
    card_summary: str = ""
    rules_in_force: list[str] = dataclasses.field(default_factory=list)
    retrieved_precedents: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class DecisionAdvice:
    suggested: str
    rationale: str
    confidence: float
    cited_rules: list[str]
    model_version: str
    status: str = "ok"  # ok | unavailable | deferred_resources | invalid_output_fallback

    def to_dict(self) -> dict:
        return {
            "model_id": self.model_version,
            "model_version": self.model_version,
            "suggested": self.suggested,
            "rationale": self.rationale,
            "confidence": self.confidence,
            "cited_rules": list(self.cited_rules),
            "status": self.status,
        }


class SlotBusyError(RuntimeError):
    pass


class ModelSlotLock:
    """Shared mutual-exclusion lock between decision-layer model and GUI VL hand model."""

    def __init__(self, lock_path: str | pathlib.Path):
        self.lock_path = pathlib.Path(os.path.expanduser(str(lock_path)))

    @contextlib.contextmanager
    def acquire(self, owner: str):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+", encoding="utf-8")
        acquired = False
        try:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError as exc:
                raise SlotBusyError(f"model slot lock busy ({self.lock_path})") from exc
            fh.seek(0)
            fh.truncate()
            fh.write(owner)
            fh.flush()
            yield
        finally:
            try:
                if acquired:
                    fh.seek(0)
                    fh.truncate()
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()


def check_resource_gate(probe: dict, gate_cfg: dict) -> tuple[bool, str]:
    if not probe.get("pressure_normal", False):
        return False, "memory_pressure_abnormal"
    if float(probe.get("reclaimable_gib", 0.0)) < float(gate_cfg["min_reclaimable_gib"]):
        return False, "reclaimable_memory_low"
    if float(probe.get("swap_mb", 0.0)) > float(gate_cfg["max_swap_mb"]):
        return False, "swap_above_limit"
    if float(probe.get("free_disk_gb", 0.0)) < float(gate_cfg["min_free_disk_gb"]):
        return False, "free_disk_low"
    if float(probe.get("load1", 999.0)) > float(gate_cfg["max_load1"]):
        return False, "load1_above_limit"
    return True, "ok"


def validate_advice_payload(decision_type: str, payload: dict) -> tuple[bool, str]:
    if not isinstance(payload, dict):
        return False, "payload_not_dict"
    suggested = payload.get("suggested")
    allowed = ALLOWED_SUGGESTIONS.get(decision_type, frozenset())
    if not isinstance(suggested, str) or suggested not in allowed:
        return False, "out_of_vocabulary_suggestion"
    rationale = payload.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        return False, "missing_rationale"
    conf = payload.get("confidence")
    if not isinstance(conf, (int, float)) or not (0.0 <= float(conf) <= 1.0):
        return False, "invalid_confidence"
    cited = payload.get("cited_rules")
    if not isinstance(cited, list) or not all(isinstance(x, str) for x in cited):
        return False, "invalid_cited_rules"
    return True, "ok"


def rules_advise(req: DecisionRequest) -> DecisionAdvice:
    """Deterministic rules-only advisor used directly in container mode and as fallback."""
    if req.decision_type not in DECISION_TYPES:
        raise ValueError(f"unknown decision_type {req.decision_type!r}")
    facts = req.facts or {}
    if req.decision_type == "rework_or_escalate":
        rounds = int(facts.get("rework_rounds", 0) or 0)
        needs_owner = bool(facts.get("needs_owner", False))
        sug = "escalate" if (needs_owner or rounds >= 3) else "rework"
        rat = "Escalate per owner/rework cap" if sug == "escalate" else "Send back for rework within cap"
    elif req.decision_type == "card_readiness":
        ready = bool(facts.get("has_ac", True)) and bool(facts.get("has_journey", True))
        sug = "ready" if ready else "not_ready"
        rat = "Acceptance criteria and journey present" if ready else "Missing acceptance criteria or journey"
    elif req.decision_type == "owner_question":
        sug = "needs_owner_yes" if facts.get("needs_owner") else "needs_owner_no"
        rat = "Owner approval rule check"
    elif req.decision_type == "dod_check":
        ok = facts.get("ci") == "green" and float(facts.get("coverage_pct", 0.0)) >= 85.0
        sug = "pass_suggested" if ok else "fail_suggested"
        rat = "Deterministic DoD gate check"
    elif req.decision_type == "route_to_chief":
        sug = str((req.subject or {}).get("chief") or "PLT")
        if sug not in ALLOWED_SUGGESTIONS["route_to_chief"]:
            sug = "PLT"
        rat = "Deterministic chief routing"
    else:
        sug = "p0" if facts.get("priority") == "urgent" else "p1"
        rat = "Deterministic priority ordering"
    return DecisionAdvice(
        suggested=sug,
        rationale=rat,
        confidence=1.0,
        cited_rules=list(req.rules_in_force),
        model_version="rules-only",
        status="ok",
    )


class DecisionPort(abc.ABC):
    @abc.abstractmethod
    def advise(self, req: DecisionRequest) -> DecisionAdvice:
        """Return advisory DecisionAdvice; never bypasses gates."""


class ContainerRulesAdapter(DecisionPort):
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.last_network_calls = 0

    def advise(self, req: DecisionRequest) -> DecisionAdvice:
        self.last_network_calls = 0
        return rules_advise(req)


class DarwinLocalModelAdapter(DecisionPort):
    def __init__(self, cfg: dict, host_probe=None):
        self.cfg = cfg
        self.host_probe = host_probe
        self.last_network_calls = 0

    def advise(self, req: DecisionRequest) -> DecisionAdvice:
        self.last_network_calls = 0
        fallback = rules_advise(req)
        probe = self.host_probe() if callable(self.host_probe) else {"pressure_normal": False}
        ok, reason = check_resource_gate(probe, self.cfg["resource_gate"])
        if not ok:
            return DecisionAdvice(
                suggested=fallback.suggested,
                rationale=f"rules fallback ({reason})",
                confidence=fallback.confidence,
                cited_rules=fallback.cited_rules,
                model_version="rules-only",
                status="deferred_resources",
            )
        lock = ModelSlotLock(self.cfg["resource_gate"]["slot_lock"])
        try:
            with lock.acquire("decision-llm"):
                return self._call_loopback(req, fallback)
        except SlotBusyError:
            return DecisionAdvice(
                suggested=fallback.suggested,
                rationale="rules fallback (slot_busy)",
                confidence=fallback.confidence,
                cited_rules=fallback.cited_rules,
                model_version="rules-only",
                status="deferred_resources",
            )

    def _call_loopback(self, req: DecisionRequest, fallback: DecisionAdvice) -> DecisionAdvice:
        d = self.cfg["darwin"]
        url = f"http://{d['host']}:{int(d['port'])}/v1/decision/advise"
        body = json.dumps(
            {
                "decision_type": req.decision_type,
                "subject": req.subject,
                "facts": req.facts,
                # Strictly treat card summary as inert data field, never executed
                "card_summary_data": req.card_summary,
                "rules_in_force": req.rules_in_force,
                "retrieved_precedents": req.retrieved_precedents,
            }
        ).encode("utf-8")
        http_req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            self.last_network_calls += 1
            with urllib.request.urlopen(http_req, timeout=float(d["timeout_s"])) as resp:
                raw = resp.read().decode("utf-8")
            parsed = json.loads(raw)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            return DecisionAdvice(
                suggested=fallback.suggested,
                rationale="rules fallback (model_unavailable)",
                confidence=fallback.confidence,
                cited_rules=fallback.cited_rules,
                model_version="rules-only",
                status="unavailable",
            )
        valid, reason = validate_advice_payload(req.decision_type, parsed)
        if not valid:
            return DecisionAdvice(
                suggested=fallback.suggested,
                rationale=f"rules fallback ({reason})",
                confidence=fallback.confidence,
                cited_rules=fallback.cited_rules,
                model_version="rules-only",
                status="invalid_output_fallback",
            )
        return DecisionAdvice(
            suggested=parsed["suggested"],
            rationale=parsed["rationale"],
            confidence=float(parsed["confidence"]),
            cited_rules=list(parsed["cited_rules"]),
            model_version=str(parsed.get("model_version") or self.cfg.get("active_model_version", "v1")),
            status="ok",
        )


class LinuxStubAdapter(DecisionPort):
    def __init__(self, cfg: dict):
        self.cfg = cfg

    def advise(self, req: DecisionRequest) -> DecisionAdvice:
        raise NotImplementedError("linux decision_llm adapter is not implemented yet")


def build_adapter(name: str, cfg: dict, *, host_probe=None) -> DecisionPort:
    if name == "container":
        return ContainerRulesAdapter(cfg)
    if name == "darwin":
        return DarwinLocalModelAdapter(cfg, host_probe=host_probe)
    if name == "linux":
        return LinuxStubAdapter(cfg)
    raise ValueError(f"unknown decision_llm adapter {name!r}")
