"""Per-session sandbox isolation with default-deny egress allowlist, resource caps, and owner boundary confirmation.

Trace: UC-PLT-102 / PLT-FS-53 / PLT-F147 (PLT-218, epic PLT-204).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
import pathlib
import shutil
from typing import Any, Callable

from temporalio import workflow


class BoundaryConfirmationError(RuntimeError):
    """Raised when a model provider endpoint lacks owner code-context boundary confirmation."""


@dataclass(frozen=True)
class ResourceLimits:
    cpu_cores: float = 2.0
    memory_mb: int = 512
    max_pids: int = 64
    scratch_mb: int = 256
    wall_clock_s: int = 300


@dataclass(frozen=True)
class SandboxPolicy:
    allowlisted_endpoints: tuple[str, ...] = ()
    owner_boundary_confirmed: bool = False
    limits: ResourceLimits = field(default_factory=ResourceLimits)


class SessionSandbox:
    """Isolated per-attempt sandbox with default-deny egress, resource caps, and scratch teardown on exit."""

    def __init__(
        self,
        *,
        run_id: str,
        card_key: str,
        policy: SandboxPolicy,
        scratch_root: str | pathlib.Path,
        audit_sink: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.run_id = run_id
        self.card_key = card_key
        self.policy = policy
        self.scratch_dir = pathlib.Path(scratch_root) / f"{card_key}-{run_id}"
        self._audit_sink = audit_sink
        self.terminated = False
        self.termination_reason = ""

    def start(self) -> "SessionSandbox":
        if not self.policy.owner_boundary_confirmed:
            raise BoundaryConfirmationError(
                "Model-provider code-context boundary must be confirmed by owner in configuration before session start."
            )
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        return self

    def destroy(self) -> None:
        if self.scratch_dir.exists():
            shutil.rmtree(self.scratch_dir, ignore_errors=True)

    def __enter__(self) -> "SessionSandbox":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.destroy()

    def audit_metadata(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "card_key": self.card_key,
            "code_context_sent_to_provider": True,
            "owner_boundary_confirmed": self.policy.owner_boundary_confirmed,
            "allowlisted_count": len(self.policy.allowlisted_endpoints),
        }

    def request_egress(
        self,
        endpoint: str,
        *,
        category: str = "external",
        payload_secret: str | None = None,
    ) -> dict[str, Any]:
        _ = payload_secret  # never logged or persisted
        if self.terminated:
            return {"allowed": False, "reason": "sandbox_terminated"}
        if endpoint in self.policy.allowlisted_endpoints:
            return {"allowed": True, "endpoint": endpoint, "category": category}
        event = {
            "event": "egress_denied",
            "run_id": self.run_id,
            "card_key": self.card_key,
            "destination_category": category,
        }
        if callable(self._audit_sink):
            self._audit_sink(event)
        return {"allowed": False, "reason": "egress_denied", "category": category}

    def enforce_usage(
        self,
        *,
        memory_mb: int = 0,
        pids: int = 0,
        scratch_mb: int = 0,
        wall_clock_s: int = 0,
    ) -> dict[str, Any]:
        lim = self.policy.limits
        breaches: list[str] = []
        if memory_mb > lim.memory_mb:
            breaches.append(f"memory_mb:{memory_mb}>{lim.memory_mb}")
        if pids > lim.max_pids:
            breaches.append(f"pids:{pids}>{lim.max_pids}")
        if scratch_mb > lim.scratch_mb:
            breaches.append(f"scratch_mb:{scratch_mb}>{lim.scratch_mb}")
        if wall_clock_s > lim.wall_clock_s:
            breaches.append(f"wall_clock_s:{wall_clock_s}>{lim.wall_clock_s}")
        if breaches:
            self.terminated = True
            self.termination_reason = ",".join(breaches)
            self.destroy()
            return {"terminated": True, "reason": self.termination_reason}
        return {"terminated": False, "reason": ""}


@workflow.defn
class SandboxedSessionWorkflow:
    """Patched Temporal workflow executing an isolated session activity."""

    @workflow.run
    async def run(self, inp: dict[str, Any]) -> dict[str, Any]:
        if workflow.patched("plt-218-session-sandbox-v1"):
            return await workflow.execute_activity(
                "run_sandboxed_session_activity",
                inp,
                start_to_close_timeout=timedelta(seconds=300),
            )
        return {"status": "skipped", "card_key": inp.get("card_key", "")}
