"""Workflow reset to a chosen point and saga compensation (PLT-214 / UC-PLT-98 / PLT-FS-49 / PLT-F143).

Provides operator-safe Temporal workflow reset with durable reverse saga compensation:
- Queries valid completed workflow-task reset points and post-event external side effects;
- Supports `--dry-run` (`dry_run=True`) previewing target event and reverse compensation plan with
  zero mutations to Temporal runs, branches, pull requests, cards, or dispatch records;
- Durable saga ledger registering forward side effects (`branch`, `pull_request`, `card_status`,
  `comment`) and tracking idempotent compensation completions keyed by
  `(run_id, reset_request_id, step_id)`;
- Executes post-event compensations in strict reverse chronological order BEFORE issuing Temporal
  reset, preserving all history non-destructively (linked new run, archived branch ref, closed
  superseded PR, restored Kaneo card status, superseded comment marker, and rewound dispatch record
  without fake failed entries);
- Fails closed before Temporal reset on unauthorized roles, invalid reset events, or failed
  compensations, writing secret-masked SHA-256 hash-chained audit records on every attempt.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
from typing import Any, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

GENESIS_HASH = "0" * 64
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)

REDACT_PATTERNS = (
    re.compile(r"(?:postgres(?:ql)?|mysql|redis|amqps?|mongodb(?:\+srv)?)://[^\s\"'<>]+", re.I),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"(?i)\b(?:token|api_key|apikey|password|passwd|secret)\s*=\s*[^\s,;\"')]+"),
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mask_secrets(text: str) -> str:
    masked = text
    for pat in REDACT_PATTERNS:
        masked = pat.sub("[REDACTED]", masked)
    return masked


@dataclasses.dataclass(frozen=True)
class WorkflowResetSagaPolicy:
    enabled: bool
    card_id: str
    default_namespace: str
    allowed_operator_roles: tuple[str, ...]
    archive_branch_prefix: str
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, env_cfg: Mapping[str, Any]) -> "WorkflowResetSagaPolicy":
        return cls(
            enabled=bool(env_cfg["enabled"]),
            card_id=str(env_cfg["card_id"]),
            default_namespace=str(env_cfg["default_namespace"]),
            allowed_operator_roles=tuple(str(r) for r in env_cfg["allowed_operator_roles"]),
            archive_branch_prefix=str(env_cfg["archive_branch_prefix"]),
            workflow_id_pattern=str(env_cfg["workflow_id_pattern"]),
        )


@dataclasses.dataclass(frozen=True)
class WorkflowResetRequest:
    reset_request_id: str
    operator_role: str
    namespace: str
    workflow_id: str
    run_id: str
    card_key: str
    target_event_id: int
    reason: str
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "WorkflowResetRequest":
        return cls(
            reset_request_id=str(raw["reset_request_id"]),
            operator_role=str(raw["operator_role"]),
            namespace=str(raw["namespace"]),
            workflow_id=str(raw["workflow_id"]),
            run_id=str(raw["run_id"]),
            card_key=str(raw["card_key"]),
            target_event_id=int(raw["target_event_id"]),
            reason=str(raw["reason"]),
            dry_run=bool(raw.get("dry_run", False)),
        )


@dataclasses.dataclass(frozen=True)
class WorkflowResetResult:
    ok: bool
    dry_run: bool
    run_id: str
    target_event_id: int
    new_run_id: str | None
    compensation_order: tuple[str, ...]
    compensation_results: tuple[dict[str, Any], ...]
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "dry_run": self.dry_run,
            "run_id": self.run_id,
            "target_event_id": self.target_event_id,
            "new_run_id": self.new_run_id,
            "compensation_order": list(self.compensation_order),
            "compensation_results": [dict(c) for c in self.compensation_results],
            "violations": list(self.violations),
        }


class SagaLedgerStore:
    """Durable JSON saga ledger recording forward side effects and idempotent compensation receipts."""

    def __init__(self, path: pathlib.Path) -> None:
        self._path = pathlib.Path(path)

    def _load(self) -> dict[str, Any]:
        if not self._path.is_file():
            return {"steps": {}, "compensated": {}}
        return json.loads(self._path.read_text(encoding="utf-8"))

    def _save(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self._path)

    def register_side_effect(
        self,
        *,
        run_id: str,
        step_id: str,
        after_event_id: int,
        kind: str,
        target: str,
        metadata: Mapping[str, Any],
    ) -> None:
        data = self._load()
        bucket: list[dict[str, Any]] = data["steps"].setdefault(run_id, [])
        for existing in bucket:
            if existing["step_id"] == step_id:
                return
        bucket.append(
            {
                "seq": len(bucket) + 1,
                "step_id": step_id,
                "after_event_id": int(after_event_id),
                "kind": kind,
                "target": target,
                "metadata": dict(metadata),
            }
        )
        self._save(data)

    def steps_after_event(self, run_id: str, event_id: int) -> list[dict[str, Any]]:
        bucket = self._load()["steps"].get(run_id, ())
        matched = [dict(s) for s in bucket if int(s["after_event_id"]) >= int(event_id)]
        matched.sort(key=lambda s: int(s["seq"]))
        return matched

    @staticmethod
    def _comp_key(run_id: str, reset_request_id: str, step_id: str) -> str:
        return f"{run_id}:{reset_request_id}:{step_id}"

    def is_compensated(self, run_id: str, reset_request_id: str, step_id: str) -> bool:
        return self._comp_key(run_id, reset_request_id, step_id) in self._load()["compensated"]

    def mark_compensated(
        self,
        run_id: str,
        reset_request_id: str,
        step_id: str,
        outcome: Mapping[str, Any],
    ) -> None:
        data = self._load()
        data["compensated"][self._comp_key(run_id, reset_request_id, step_id)] = dict(outcome)
        self._save(data)


class InMemoryExternalEffectsAdapter:
    """Non-destructive adapter for branches, pull requests, Kaneo cards/comments, and dispatch sync."""

    def __init__(self) -> None:
        self.branches: dict[tuple[str, str], dict[str, Any]] = {}
        self.prs: dict[tuple[str, int], dict[str, Any]] = {}
        self.cards: dict[str, dict[str, Any]] = {}
        self.comments: dict[tuple[str, str], dict[str, Any]] = {}
        self.dispatch_records: dict[str, dict[str, Any]] = {}
        self.execution_trace: list[str] = []
        self.fail_once_on_kind: str | None = None

    def seed_branch(self, repository: str, branch: str, *, head_sha: str) -> None:
        self.branches[(repository, branch)] = {
            "repository": repository,
            "branch": branch,
            "head_sha": head_sha,
            "archived": False,
            "archive_ref": None,
        }

    def seed_pr(self, repository: str, pr_number: int, *, branch: str, state: str = "open") -> None:
        self.prs[(repository, int(pr_number))] = {
            "repository": repository,
            "pr_number": int(pr_number),
            "branch": branch,
            "state": state,
        }

    def seed_card(self, card_key: str, *, status: str, previous_status: str = "planned") -> None:
        self.cards[card_key] = {"card_key": card_key, "status": status, "previous_status": previous_status}

    def seed_comment(self, card_key: str, comment_id: str, *, body: str) -> None:
        self.comments[(card_key, comment_id)] = {"id": comment_id, "body": body}

    def seed_dispatch_record(self, card_key: str, *, run_id: str, state: str) -> None:
        self.dispatch_records[card_key] = {"card_key": card_key, "run_id": run_id, "state": state, "fake_failed": False}

    def compensate_step(self, step: Mapping[str, Any], *, archive_prefix: str) -> dict[str, Any]:
        kind = str(step["kind"])
        if self.fail_once_on_kind == kind:
            self.fail_once_on_kind = None
            raise RuntimeError(f"transient timeout compensating {kind}")

        meta = step["metadata"]
        if kind == "comment":
            ckey = (str(meta["card_key"]), str(meta["comment_id"]))
            rec = self.comments.get(ckey)
            if rec is not None and not rec["body"].startswith("[SUPERSEDED BY WORKFLOW RESET]"):
                rec["body"] = f"[SUPERSEDED BY WORKFLOW RESET] {rec['body']}"
            self.execution_trace.append(f"comment:{meta['comment_id']}")
            return {"kind": kind, "status": "superseded_in_place"}

        if kind == "card_status":
            card_key = str(meta["card_key"])
            restore = str(meta.get("restore_status", "planned"))
            if card_key in self.cards:
                self.cards[card_key]["status"] = restore
            if card_key in self.dispatch_records:
                self.dispatch_records[card_key]["state"] = "rewound"
                self.dispatch_records[card_key]["fake_failed"] = False
            self.execution_trace.append(f"card_status:{card_key}")
            return {"kind": kind, "status": f"restored:{restore}"}

        if kind == "pull_request":
            pkey = (str(meta["repository"]), int(meta["pr_number"]))
            if pkey in self.prs:
                self.prs[pkey]["state"] = "closed_superseded"
            self.execution_trace.append(f"pull_request:{meta['pr_number']}")
            return {"kind": kind, "status": "closed_superseded"}

        if kind == "branch":
            bkey = (str(meta["repository"]), str(meta["branch"]))
            if bkey in self.branches:
                self.branches[bkey]["archived"] = True
                self.branches[bkey]["archive_ref"] = f"{archive_prefix}/{meta['branch']}"
            self.execution_trace.append(f"branch:{meta['branch']}")
            return {"kind": kind, "status": "archived_non_destructive"}

        raise ValueError(f"unsupported compensation kind: {kind}")


class InMemoryTemporalResetAdapter:
    """In-memory Temporal reset boundary preserving original run histories and spawning linked runs."""

    def __init__(self) -> None:
        self.runs: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        self.reset_calls: list[dict[str, Any]] = []

    def seed_run(
        self,
        *,
        namespace: str,
        workflow_id: str,
        run_id: str,
        valid_reset_events: tuple[int, ...],
    ) -> None:
        wf_runs = self.runs.setdefault((namespace, workflow_id), {})
        wf_runs[run_id] = {
            "run_id": run_id,
            "valid_reset_events": tuple(sorted(int(e) for e in valid_reset_events)),
            "parent_run_id": None,
        }

    def get_valid_reset_events(self, *, namespace: str, workflow_id: str, run_id: str) -> tuple[int, ...]:
        wf_runs = self.runs.get((namespace, workflow_id), {})
        rec = wf_runs.get(run_id)
        if rec is None:
            return ()
        return tuple(rec["valid_reset_events"])

    def reset_workflow_execution(
        self,
        *,
        namespace: str,
        workflow_id: str,
        run_id: str,
        event_id: int,
        reason: str,
    ) -> str:
        wf_runs = self.runs[(namespace, workflow_id)]
        new_run_id = f"{run_id}-reset-ev{event_id}-{len(self.reset_calls) + 1}"
        wf_runs[new_run_id] = {
            "run_id": new_run_id,
            "valid_reset_events": tuple(e for e in wf_runs[run_id]["valid_reset_events"] if e <= event_id),
            "parent_run_id": run_id,
        }
        self.reset_calls.append(
            {
                "namespace": namespace,
                "workflow_id": workflow_id,
                "run_id": run_id,
                "event_id": int(event_id),
                "reason": mask_secrets(reason),
                "new_run_id": new_run_id,
            }
        )
        return new_run_id


class WorkflowResetSagaEngine:
    """Operator workflow reset engine running reverse saga compensations before Temporal reset."""

    def __init__(
        self,
        *,
        policy: WorkflowResetSagaPolicy,
        ledger: SagaLedgerStore,
        external: InMemoryExternalEffectsAdapter,
        temporal_reset: InMemoryTemporalResetAdapter,
        audit_log_path: pathlib.Path,
    ) -> None:
        self.policy = policy
        self._ledger = ledger
        self._external = external
        self._temporal = temporal_reset
        self._audit_path = pathlib.Path(audit_log_path)

    def _append_audit(self, action: str, details: dict[str, Any]) -> None:
        self._audit_path.parent.mkdir(parents=True, exist_ok=True)
        prev_hash = GENESIS_HASH
        if self._audit_path.is_file():
            lines = [ln for ln in self._audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                prev_hash = json.loads(lines[-1]).get("entry_hash", GENESIS_HASH)
        entry: dict[str, Any] = {
            "action": action,
            "card_id": self.policy.card_id,
            "details": json.loads(mask_secrets(_canonical_json(details))),
            "prev_hash": prev_hash,
        }
        entry["entry_hash"] = _sha256_text(_canonical_json(entry))
        with self._audit_path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(entry) + "\n")

    def verify_audit_chain(self) -> list[str]:
        if not self._audit_path.is_file():
            return []
        errors: list[str] = []
        expected_prev = GENESIS_HASH
        for idx, raw in enumerate(self._audit_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                errors.append(f"AUDIT_JSON_CORRUPT:line={idx}")
                continue
            if rec.get("prev_hash") != expected_prev:
                errors.append(f"AUDIT_PREV_HASH_MISMATCH:line={idx}")
            recorded = rec.pop("entry_hash", "")
            computed = _sha256_text(_canonical_json(rec))
            if recorded != computed:
                errors.append(f"AUDIT_ENTRY_HASH_MISMATCH:line={idx}")
            expected_prev = recorded
        return errors

    def list_reset_points(self, *, namespace: str, workflow_id: str, run_id: str) -> list[dict[str, Any]]:
        events = self._temporal.get_valid_reset_events(
            namespace=namespace,
            workflow_id=workflow_id,
            run_id=run_id,
        )
        out: list[dict[str, Any]] = []
        for ev_id in events:
            forward_steps = self._ledger.steps_after_event(run_id, ev_id)
            out.append(
                {
                    "event_id": ev_id,
                    "reverse_compensations": list(reversed(forward_steps)),
                }
            )
        return out

    def execute_reset(self, req: WorkflowResetRequest) -> WorkflowResetResult:
        if not self.policy.enabled:
            self._append_audit("reset_rejected", {"run_id": req.run_id, "reason": "disabled"})
            return WorkflowResetResult(
                ok=False,
                dry_run=req.dry_run,
                run_id=req.run_id,
                target_event_id=req.target_event_id,
                new_run_id=None,
                compensation_order=(),
                compensation_results=(),
                violations=("WF_RESET_DISABLED_FAIL_CLOSED",),
            )

        if req.operator_role not in self.policy.allowed_operator_roles:
            v = f"UNAUTHORIZED_OPERATOR_ROLE:{req.operator_role}"
            self._append_audit(
                "reset_rejected",
                {"operator_role": req.operator_role, "run_id": req.run_id, "violations": [v]},
            )
            return WorkflowResetResult(
                ok=False,
                dry_run=req.dry_run,
                run_id=req.run_id,
                target_event_id=req.target_event_id,
                new_run_id=None,
                compensation_order=(),
                compensation_results=(),
                violations=(v,),
            )

        valid_events = self._temporal.get_valid_reset_events(
            namespace=req.namespace,
            workflow_id=req.workflow_id,
            run_id=req.run_id,
        )
        if req.target_event_id not in valid_events:
            v = f"INVALID_RESET_EVENT:{req.target_event_id}"
            self._append_audit(
                "reset_rejected",
                {
                    "operator_role": req.operator_role,
                    "namespace": req.namespace,
                    "workflow_id": req.workflow_id,
                    "run_id": req.run_id,
                    "target_event_id": req.target_event_id,
                    "reason": mask_secrets(req.reason),
                    "violations": [v],
                },
            )
            return WorkflowResetResult(
                ok=False,
                dry_run=req.dry_run,
                run_id=req.run_id,
                target_event_id=req.target_event_id,
                new_run_id=None,
                compensation_order=(),
                compensation_results=(),
                violations=(v,),
            )

        reverse_steps = list(reversed(self._ledger.steps_after_event(req.run_id, req.target_event_id)))
        order_kinds = tuple(str(s["kind"]) for s in reverse_steps)

        if req.dry_run:
            preview = tuple(
                {"step_id": str(s["step_id"]), "kind": str(s["kind"]), "status": "dry_run_planned"}
                for s in reverse_steps
            )
            return WorkflowResetResult(
                ok=True,
                dry_run=True,
                run_id=req.run_id,
                target_event_id=req.target_event_id,
                new_run_id=None,
                compensation_order=order_kinds,
                compensation_results=preview,
            )

        comp_results: list[dict[str, Any]] = []
        for step in reverse_steps:
            step_id = str(step["step_id"])
            if self._ledger.is_compensated(req.run_id, req.reset_request_id, step_id):
                comp_results.append({"step_id": step_id, "kind": str(step["kind"]), "status": "already_compensated"})
                continue
            try:
                outcome = self._external.compensate_step(
                    step,
                    archive_prefix=self.policy.archive_branch_prefix,
                )
            except Exception as exc:
                err = f"COMPENSATION_FAILED:{step_id}:{mask_secrets(str(exc))}"
                self._append_audit(
                    "reset_failed_compensation",
                    {
                        "operator_role": req.operator_role,
                        "workflow_id": req.workflow_id,
                        "run_id": req.run_id,
                        "target_event_id": req.target_event_id,
                        "compensation_results": comp_results,
                        "error": err,
                    },
                )
                return WorkflowResetResult(
                    ok=False,
                    dry_run=False,
                    run_id=req.run_id,
                    target_event_id=req.target_event_id,
                    new_run_id=None,
                    compensation_order=order_kinds,
                    compensation_results=tuple(comp_results),
                    violations=(err,),
                )
            rec = {"step_id": step_id, **outcome}
            self._ledger.mark_compensated(req.run_id, req.reset_request_id, step_id, rec)
            comp_results.append(rec)

        new_run_id = self._temporal.reset_workflow_execution(
            namespace=req.namespace,
            workflow_id=req.workflow_id,
            run_id=req.run_id,
            event_id=req.target_event_id,
            reason=req.reason,
        )
        self._append_audit(
            "reset_completed",
            {
                "operator_role": req.operator_role,
                "namespace": req.namespace,
                "workflow_id": req.workflow_id,
                "run_id": req.run_id,
                "target_event_id": req.target_event_id,
                "reason": mask_secrets(req.reason),
                "compensation_results": comp_results,
                "new_run_id": new_run_id,
            },
        )
        return WorkflowResetResult(
            ok=True,
            dry_run=False,
            run_id=req.run_id,
            target_event_id=req.target_event_id,
            new_run_id=new_run_id,
            compensation_order=order_kinds,
            compensation_results=tuple(comp_results),
        )


class WorkflowResetSagaActivities:
    """Temporal activities wrapping reverse saga compensation and Temporal reset execution."""

    def __init__(self, engine: WorkflowResetSagaEngine) -> None:
        self._engine = engine

    @activity.defn(name="execute_workflow_reset_saga")
    async def execute_workflow_reset_saga(self, payload: dict[str, Any]) -> dict[str, Any]:
        req = WorkflowResetRequest.from_dict(payload)
        return self._engine.execute_reset(req).to_dict()


@workflow.defn(name="WorkflowResetSagaWorkflow", sandboxed=False)
class WorkflowResetSagaWorkflow:
    """Deterministic workflow (`workflow.patched` guarded) executing reverse saga reset."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=3,
        )
        if workflow.patched("plt-214-reset-saga-v1"):
            return await workflow.execute_activity(
                "execute_workflow_reset_saga",
                payload,
                start_to_close_timeout=datetime.timedelta(seconds=60),
                retry_policy=retry_policy,
            )
        return await workflow.execute_activity(
            "execute_workflow_reset_saga",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=60),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-214",
    "UC-PLT-98",
    "PLT-FS-49",
    "PLT-F143",
    "WorkflowResetSagaWorkflow",
    "dry_run",
    "INVALID_RESET_EVENT",
    "UNAUTHORIZED_OPERATOR_ROLE",
    "closed_superseded",
    "CHIEF_WF_RESET_ALLOWED_ROLES",
    "[REDACTED]",
)


def validate_workflow_reset_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-214 adoption dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    for pat in REDACT_PATTERNS[:4]:
        if pat.search(markdown_text):
            errors.append("secret leak violation: token-like pattern detected")
    return errors
