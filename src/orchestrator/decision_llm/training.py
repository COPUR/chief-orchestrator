"""TrainingPort, ColabCliAdapter (Pro+ background sessions, A100->L4/T4 fallback, budget cap, stop in finally) & FakeTrainingAdapter."""
from __future__ import annotations

import abc
import dataclasses
import hashlib
import json
import logging
import os
import pathlib
import subprocess

from . import masking, rbac, sovereignty_audit

log = logging.getLogger("chief.decision_llm.training")


class TrainingBudgetError(RuntimeError):
    pass


class TrainingAuthError(PermissionError):
    pass


class TrainingTimeoutError(TimeoutError):
    pass


class TrainingInputError(ValueError):
    pass


@dataclasses.dataclass
class BudgetStatus:
    balance_units: float
    monthly_used_units: float
    monthly_cap_units: float
    allowed: bool
    reason: str = "ok"


@dataclasses.dataclass
class TrainingJob:
    run_id: str
    dataset_path: str
    manifest_path: str
    base_model: str
    estimated_units: float = 10.0


@dataclasses.dataclass
class TrainingResult:
    run_id: str
    session_name: str
    status: str
    gpu_used: str
    units_used: float
    artifacts_dir: str
    log_excerpt: str = ""


class TrainingPort(abc.ABC):
    @abc.abstractmethod
    def check_budget(self, estimated_units: float = 0.0) -> BudgetStatus:
        """Return compute-unit budget status."""

    @abc.abstractmethod
    def run_training(self, job: TrainingJob, *, actor: dict | None) -> TrainingResult:
        """Run ephemeral training session and always stop it in finally."""

    @abc.abstractmethod
    def fetch_artifacts(self, run_id: str) -> dict:
        """Fetch downloaded artifacts for run_id."""

    @abc.abstractmethod
    def stop(self, session_name: str) -> None:
        """Stop an active Colab session."""


def _verify_masked_dataset(job: TrainingJob) -> dict:
    ds_p = pathlib.Path(job.dataset_path)
    mf_p = pathlib.Path(job.manifest_path)
    if not ds_p.exists() or not mf_p.exists():
        raise TrainingInputError("masked dataset or manifest missing")
    manifest = json.loads(mf_p.read_text(encoding="utf-8"))
    actual_sha = hashlib.sha256(ds_p.read_bytes()).hexdigest()
    if actual_sha != manifest.get("sha256"):
        raise TrainingInputError("dataset sha256 does not match manifest")
    records = [json.loads(line) for line in ds_p.read_text(encoding="utf-8").splitlines() if line.strip()]
    if masking.scan_masked_records(records):
        raise TrainingInputError("masked dataset failed secret scan")
    return manifest


class ColabCliAdapter(TrainingPort):
    """Wraps official google-colab-cli (`colab`) for Colab Pro+ background sessions."""

    def __init__(
        self,
        training_cfg: dict,
        *,
        run=None,
        artifact_dir: str | pathlib.Path | None = None,
        sovereignty_cfg: dict | None = None,
    ):
        self.cfg = training_cfg
        self.colab_cfg = training_cfg["colab"]
        self.cli = os.path.expanduser(self.colab_cfg["cli_bin"])
        self.run = run or self._default_run
        self.artifact_dir = pathlib.Path(artifact_dir or self.colab_cfg["artifact_dir"])
        self.sovereignty_cfg = sovereignty_cfg

    @staticmethod
    def _default_run(cmd, timeout=120, env=None):
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, p.stdout, p.stderr

    def _exec_cli(self, args: list[str], *, timeout: int = 120) -> tuple[int, str, str]:
        rc, out, err = self.run([self.cli, *args], timeout=timeout)
        return rc, masking.mask_text(out or ""), masking.mask_text(err or "")

    def check_budget(self, estimated_units: float = 0.0) -> BudgetStatus:
        try:
            rc, out, err = self._exec_cli(["usage", "--json"])
        except subprocess.TimeoutExpired as exc:
            raise TrainingTimeoutError("colab usage timed out") from exc
        if rc != 0:
            if "auth" in err.lower() or "login" in err.lower():
                raise TrainingAuthError("colab usage authentication failed")
            raise RuntimeError(f"colab usage failed: {err}")
        try:
            data = json.loads(out)
        except ValueError as exc:
            raise RuntimeError(f"malformed colab usage output: {out[:120]}") from exc
        balance = float(data.get("balance", 0.0))
        monthly_used = float(data.get("monthly_used", 0.0))
        monthly_cap = float(self.colab_cfg["monthly_budget_cap_units"])
        per_run_cap = float(self.colab_cfg["per_run_budget_cap_units"])
        min_bal = float(self.colab_cfg["min_balance_units"])

        if balance < min_bal:
            return BudgetStatus(balance, monthly_used, monthly_cap, False, "balance_below_min")
        if estimated_units > per_run_cap:
            return BudgetStatus(balance, monthly_used, monthly_cap, False, "exceeds_per_run_cap")
        if monthly_used + estimated_units > monthly_cap:
            return BudgetStatus(balance, monthly_used, monthly_cap, False, "exceeds_monthly_cap")
        return BudgetStatus(balance, monthly_used, monthly_cap, True, "ok")

    def _start_with_fallback(self, session: str) -> str:
        fallbacks = list(self.colab_cfg.get("gpu_fallbacks") or [self.colab_cfg["gpu"]])
        for gpu in fallbacks:
            args = ["new", "-s", session, "--gpu", gpu]
            if self.colab_cfg.get("high_mem") and gpu in ("A100", "L4"):
                args.append("--high-mem")
            rc, _, _ = self._exec_cli(args)
            if rc == 0:
                return gpu
        raise RuntimeError(f"no Colab GPU available from {fallbacks}")

    def run_training(self, job: TrainingJob, *, actor: dict | None) -> TrainingResult:
        rbac.require_role(actor, "training.run")
        _verify_masked_dataset(job)
        budget = self.check_budget(job.estimated_units)
        if not budget.allowed:
            raise TrainingBudgetError(f"training refused: {budget.reason}")

        session = f"{self.colab_cfg['session_prefix']}-{job.run_id}"
        run_artifacts = self.artifact_dir / job.run_id
        run_artifacts.mkdir(parents=True, exist_ok=True)
        gpu_used = ""
        units_used = 0.0
        excerpt = ""
        try:
            gpu_used = self._start_with_fallback(session)
            ds_sha, ds_bytes = sovereignty_audit.compute_file_sha256(job.dataset_path)
            rc_up, _, err_up = self._exec_cli(["upload", "-s", session, job.dataset_path, "masked_decisions.jsonl"])
            if rc_up != 0:
                sovereignty_audit.record_if_configured(
                    self.sovereignty_cfg,
                    run_id=job.run_id,
                    step="upload",
                    actor=actor,
                    content_sha256=ds_sha,
                    target="masked_decisions.jsonl",
                    outcome="failed",
                    byte_count=ds_bytes,
                    session_name=session,
                )
                raise RuntimeError(f"upload failed: {err_up}")
            sovereignty_audit.record_if_configured(
                self.sovereignty_cfg,
                run_id=job.run_id,
                step="upload",
                actor=actor,
                content_sha256=ds_sha,
                target="masked_decisions.jsonl",
                outcome="succeeded",
                byte_count=ds_bytes,
                session_name=session,
                metadata={"gpu": gpu_used, "base_model": job.base_model},
            )
            exec_args = ["exec", "-s", session]
            if self.colab_cfg.get("background", True):
                exec_args.append("--background")
            exec_args.extend(["-f", "train.py"])
            try:
                rc_ex, out_ex, err_ex = self._exec_cli(exec_args, timeout=int(self.colab_cfg["activity_timeout_s"]))
            except subprocess.TimeoutExpired as exc:
                raise TrainingTimeoutError("colab exec timed out") from exc
            if rc_ex != 0:
                raise RuntimeError(f"exec failed: {err_ex}")
            excerpt = masking.mask_text(out_ex)[:500]
            try:
                meta = json.loads(out_ex)
                units_used = float(meta.get("units_used", job.estimated_units))
            except ValueError:
                units_used = float(job.estimated_units)
            adapter_dest = run_artifacts / "adapter.gguf"
            rc_dl, _, err_dl = self._exec_cli(["download", "-s", session, "adapter.gguf", str(adapter_dest)])
            if rc_dl != 0:
                raise RuntimeError(f"download failed: {err_dl}")
            if adapter_dest.is_file():
                dl_sha, dl_bytes = sovereignty_audit.compute_file_sha256(adapter_dest)
            else:
                dl_sha, dl_bytes = sovereignty_audit.compute_sha256_bytes(b""), 0
            sovereignty_audit.record_if_configured(
                self.sovereignty_cfg,
                run_id=job.run_id,
                step="download",
                actor=actor,
                content_sha256=dl_sha,
                target="adapter.gguf",
                outcome="succeeded",
                byte_count=dl_bytes,
                session_name=session,
                metadata={"gpu": gpu_used, "units_used": units_used},
            )
        finally:
            self.stop(session)

        return TrainingResult(
            run_id=job.run_id,
            session_name=session,
            status="succeeded",
            gpu_used=gpu_used,
            units_used=units_used,
            artifacts_dir=str(run_artifacts),
            log_excerpt=excerpt,
        )

    def fetch_artifacts(self, run_id: str) -> dict:
        d = self.artifact_dir / run_id
        return {"run_id": run_id, "exists": d.exists(), "dir": str(d)}

    def stop(self, session_name: str) -> None:
        for attempt in range(1, 3):
            try:
                rc, _, err = self._exec_cli(["stop", "-s", session_name])
                if rc == 0:
                    return
                log.warning("colab stop %s attempt %d failed (rc=%s): %s", session_name, attempt, rc, err)
            except (subprocess.TimeoutExpired, OSError) as exc:
                log.warning("colab stop %s attempt %d error: %s", session_name, attempt, type(exc).__name__)


class FakeTrainingAdapter(TrainingPort):
    """In-memory fake for local TDD & CI without Colab calls."""

    def __init__(self, training_cfg: dict, *, balance_units: float = 100.0, monthly_used: float = 0.0, simulate_failure: str | None = None):
        self.cfg = training_cfg
        self.colab_cfg = training_cfg["colab"]
        self.balance_units = float(balance_units)
        self.monthly_used = float(monthly_used)
        self.simulate_failure = simulate_failure
        self.stopped_sessions: list[str] = []
        self.runs: dict[str, TrainingResult] = {}

    def check_budget(self, estimated_units: float = 0.0) -> BudgetStatus:
        cap = float(self.colab_cfg["monthly_budget_cap_units"])
        per_run = float(self.colab_cfg["per_run_budget_cap_units"])
        min_bal = float(self.colab_cfg["min_balance_units"])
        allowed = self.balance_units >= min_bal and estimated_units <= per_run and (self.monthly_used + estimated_units) <= cap
        reason = "ok" if allowed else "budget_exceeded"
        return BudgetStatus(self.balance_units, self.monthly_used, cap, allowed, reason)

    def run_training(self, job: TrainingJob, *, actor: dict | None) -> TrainingResult:
        rbac.require_role(actor, "training.run")
        _verify_masked_dataset(job)
        b = self.check_budget(job.estimated_units)
        if not b.allowed:
            raise TrainingBudgetError(b.reason)
        session = f"{self.colab_cfg['session_prefix']}-{job.run_id}"
        try:
            if self.simulate_failure == "timeout":
                raise TrainingTimeoutError("simulated colab timeout")
            if self.simulate_failure == "error":
                raise RuntimeError("simulated colab failure")
            res = TrainingResult(
                run_id=job.run_id,
                session_name=session,
                status="succeeded",
                gpu_used=self.colab_cfg["gpu"],
                units_used=float(job.estimated_units),
                artifacts_dir=str(pathlib.Path(self.colab_cfg["artifact_dir"]) / job.run_id),
                log_excerpt="fake run complete",
            )
            self.monthly_used += float(job.estimated_units)
            self.runs[job.run_id] = res
            return res
        finally:
            self.stop(session)

    def fetch_artifacts(self, run_id: str) -> dict:
        res = self.runs.get(run_id)
        return {"run_id": run_id, "exists": res is not None, "dir": res.artifacts_dir if res else ""}

    def stop(self, session_name: str) -> None:
        self.stopped_sessions.append(session_name)
