"""ORCH-54 (MLT-12): Neutral cost records with missing-field reporting and ordered capacity fallback within budget."""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys

import pytest

SRC = pathlib.Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from orchestrator import config as cfg_mod  # noqa: E402
from orchestrator.decision_llm.training_port import (  # noqa: E402
    BudgetRefused,
    CapabilityTier,
    CapacityUnavailable,
    CostRecord,
    FakeNeutralRuntimeAdapter,
    LocalArtifactStoreAdapter,
    RuntimeHandle,
    RuntimeSpec,
    RuntimeTrainingPort,
    StageHandle,
    StageSpec,
    TrainingController,
    cost_record_with_missing,
    to_neutral_units,
)


def _actor() -> dict:
    return {"user": "plt-chief", "role": "trainer"}


def _prepare_bundle(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    bundle = tmp_path / "bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "train.jsonl").write_text('{"prompt":"p","completion":"c"}\n', encoding="utf-8")
    eval_bytes = b'{"prompt":"eval-q","expected":"a"}\n'
    (bundle / "eval_locked.jsonl").write_bytes(eval_bytes)
    return bundle, hashlib.sha256(eval_bytes).hexdigest()


class _OrderedProbeAdapter(RuntimeTrainingPort):
    """Test adapter that tracks provision/release/verify calls and supports per-tier CapacityUnavailable & missing cost."""

    def __init__(
        self,
        adapter_id: str,
        tiers: list[CapabilityTier],
        *,
        fail_tiers: set[str] | None = None,
        fail_after_provision_tiers: set[str] | None = None,
        fail_verify_release: bool = False,
        missing_cost_readings: bool = False,
        before_cost_neutral: float = 0.0,
        after_cost_neutral: float = 1.5,
    ) -> None:
        self._id = adapter_id
        self._tiers = tiers
        self._fail_tiers = set(fail_tiers or ())
        self._fail_after_provision = set(fail_after_provision_tiers or ())
        self._fail_verify_release = fail_verify_release
        self._missing = missing_cost_readings
        self._before_neutral = before_cost_neutral
        self._after_neutral = after_cost_neutral
        self.calls: list[tuple[str, str]] = []
        self._released: set[str] = set()

    def capabilities(self) -> list[CapabilityTier]:
        return list(self._tiers)

    def provision(self, spec: RuntimeSpec) -> RuntimeHandle:
        tier = spec.tier_preference[0] if spec.tier_preference else self._tiers[0].tier_class
        self.calls.append(("provision", tier))
        if tier in self._fail_tiers:
            raise CapacityUnavailable(f"{self._id}:{tier} capacity unavailable")
        return RuntimeHandle(
            run_id=spec.run_id,
            adapter_id=self._id,
            session_id=f"{self._id}-{tier}-s1",
            tier_class=tier,
            billing_class=spec.billing_class,
        )

    def stage_data(self, handle: RuntimeHandle, bundle) -> dict:
        self.calls.append(("stage_data", handle.tier_class))
        if handle.tier_class in self._fail_after_provision:
            raise CapacityUnavailable(f"{self._id}:{handle.tier_class} lost capacity on stage")
        return {"staged": True}

    def run_stage(self, handle: RuntimeHandle, spec: StageSpec) -> StageHandle:
        self.calls.append(("run_stage", handle.tier_class))
        return StageHandle(
            run_id=handle.run_id,
            stage=spec.stage,
            status="ok",
            metrics={"eval_accuracy": 0.9},
            locked_eval_sha256="locked",
        )

    def health(self, handle: RuntimeHandle) -> dict:
        return {"alive": True, "stage": "ok"}

    def fetch_artifacts(self, handle: RuntimeHandle, names) -> dict:
        return {"files": {"metrics.json": b'{"eval_accuracy": 0.9}'}}

    def cost_snapshot(self, handle: RuntimeHandle, point: str) -> CostRecord:
        if self._missing:
            return CostRecord(
                adapter_id=self._id,
                tier_class=handle.tier_class,
                billing_class=handle.billing_class,
                provider_amount=None,
                provider_unit=None,
                neutral_units=None,
                wall_seconds=None,
                accelerator_seconds=None,
                point=point,
                measured=False,
                raw_evidence_ref="",
            )
        val = self._before_neutral if point == "before" else self._after_neutral
        return CostRecord(
            adapter_id=self._id,
            tier_class=handle.tier_class,
            billing_class=handle.billing_class,
            provider_amount=val * 2.0,
            provider_unit="compute_units",
            neutral_units=val,
            wall_seconds=60.0 if point == "after" else 0.0,
            accelerator_seconds=55.0 if point == "after" else 0.0,
            point=point,
            measured=True,
            raw_evidence_ref=f"ref:{handle.session_id}:{point}",
        )

    def release(self, handle: RuntimeHandle) -> dict:
        self.calls.append(("release", handle.tier_class))
        self._released.add(handle.session_id)
        handle.released = True
        return {"released": True}

    def verify_released(self, handle: RuntimeHandle) -> dict:
        self.calls.append(("verify_released", handle.tier_class))
        ok = (handle.session_id in self._released) and not self._fail_verify_release
        return {"released": ok, "active_count": 0 if ok else 1}


def test_neutral_cost_record_missing_readings_stay_empty_and_reported_as_missing(tmp_path):
    rec = CostRecord(
        adapter_id="rented_notebook_gpu",
        tier_class="gpu_24g",
        billing_class="included",
        provider_amount=None,
        provider_unit=None,
        neutral_units=None,
        wall_seconds=None,
        accelerator_seconds=None,
        point="after",
        measured=False,
        raw_evidence_ref="",
    )
    out = cost_record_with_missing(rec)
    assert out["provider_amount"] is None
    assert out["provider_unit"] is None
    assert out["neutral_units"] is None
    assert out["wall_seconds"] is None
    assert out["accelerator_seconds"] is None
    assert out["measured"] is False
    assert set(out["missing_fields"]) >= {
        "provider_amount",
        "provider_unit",
        "neutral_units",
        "wall_seconds",
        "accelerator_seconds",
        "raw_evidence_ref",
    }
    assert to_neutral_units(3600.0, reference_multiplier=1.0) == pytest.approx(1.0)
    assert to_neutral_units(None) is None


def test_ordered_capacity_fallback_releases_and_verifies_failed_attempt_before_trying_next(tmp_path):
    bundle, eval_sha = _prepare_bundle(tmp_path)
    cfg = cfg_mod.load(None, env={})
    cfg["training"]["store"]["dir"] = str(tmp_path / "store")
    cfg["training"]["locked_eval"]["sha256"] = eval_sha
    cfg["training"]["runtime"]["attempts"] = [
        {"adapter": "rented_notebook_gpu", "tier": "gpu_40g"},
        {"adapter": "rented_notebook_gpu", "tier": "gpu_24g"},
        {"adapter": "local_container", "tier": "cpu_16g"},
    ]

    rented = _OrderedProbeAdapter(
        "rented_notebook_gpu",
        tiers=[
            CapabilityTier("rented_notebook_gpu", "gpu_40g", "gpu", 40, True, "included", True, 3.0),
            CapabilityTier("rented_notebook_gpu", "gpu_24g", "gpu", 24, True, "included", True, 2.0),
        ],
        fail_after_provision_tiers={"gpu_40g"},
        missing_cost_readings=True,
    )
    local = _OrderedProbeAdapter(
        "local_container",
        tiers=[CapabilityTier("local_container", "cpu_16g", "cpu", 16, False, "free", True, 0.0)],
    )

    ctrl = TrainingController(
        cfg,
        adapters={"rented_notebook_gpu": rented, "local_container": local},
        artifact_store=LocalArtifactStoreAdapter(pathlib.Path(cfg["training"]["store"]["dir"])),
    )
    res = ctrl.run(actor=_actor(), run_id="run-fb-1", bundle_dir=bundle, leak_counts=(0, 0, 0), locked_eval_sha256=eval_sha, stages=("sft",))
    assert res["status"] == "completed"
    assert res["tier_class"] == "gpu_24g"
    assert res["release_verified"] is True
    assert len(res["attempts"]) == 2
    assert res["attempts"][0]["tier"] == "gpu_40g"
    assert res["attempts"][0]["status"] == "capacity_unavailable"
    assert res["attempts"][0]["release_verified"] is True
    assert res["attempts"][1]["tier"] == "gpu_24g"
    assert res["attempts"][1]["status"] == "completed"
    # Verify failed gpu_40g attempt released + verified before provisioning gpu_24g
    idx_rel = rented.calls.index(("release", "gpu_40g"))
    idx_ver = rented.calls.index(("verify_released", "gpu_40g"))
    idx_next = rented.calls.index(("provision", "gpu_24g"))
    assert idx_rel < idx_ver < idx_next
    # Missing readings stayed empty and are reported
    assert res["cost_records"][0]["neutral_units"] is None
    assert "neutral_units" in res["cost_records"][0]["missing_fields"]


def test_capacity_fallback_stops_if_failed_attempt_release_unverified_and_respects_budget_and_paid(tmp_path):
    bundle, eval_sha = _prepare_bundle(tmp_path)
    cfg = cfg_mod.load(None, env={})
    cfg["training"]["store"]["dir"] = str(tmp_path / "store2")
    cfg["training"]["locked_eval"]["sha256"] = eval_sha
    cfg["training"]["budget"]["neutral_units"] = 4.0
    cfg["training"]["budget"]["allow_paid"] = False
    cfg["training"]["runtime"]["attempts"] = [
        {"adapter": "rented_notebook_gpu", "tier": "gpu_40g"},
        {"adapter": "paid_gpu", "tier": "gpu_80g"},
        {"adapter": "expensive_inc", "tier": "gpu_40g"},
        {"adapter": "local_container", "tier": "cpu_16g"},
    ]
    cfg["training"]["runtime"]["adapters"]["paid_gpu"] = {
        "accelerator": "gpu",
        "billing_class": "paid",
        "provider_unit_per_hour": 10.0,
        "credential_ref": None,
    }
    cfg["training"]["runtime"]["adapters"]["expensive_inc"] = {
        "accelerator": "gpu",
        "billing_class": "included",
        "provider_unit_per_hour": 1.0,
        "credential_ref": None,
    }

    a1 = _OrderedProbeAdapter(
        "rented_notebook_gpu",
        tiers=[CapabilityTier("rented_notebook_gpu", "gpu_40g", "gpu", 40, True, "included", True, 2.0)],
        fail_after_provision_tiers={"gpu_40g"},
        before_cost_neutral=1.5,
        after_cost_neutral=1.5,
    )
    a_paid = _OrderedProbeAdapter(
        "paid_gpu",
        tiers=[CapabilityTier("paid_gpu", "gpu_80g", "gpu", 80, True, "paid", True, 1.0)],
    )
    a_exp = _OrderedProbeAdapter(
        "expensive_inc",
        tiers=[CapabilityTier("expensive_inc", "gpu_40g", "gpu", 40, True, "included", True, 3.5)],
    )
    a_loc = _OrderedProbeAdapter(
        "local_container",
        tiers=[CapabilityTier("local_container", "cpu_16g", "cpu", 16, False, "free", True, 0.0)],
    )

    ctrl = TrainingController(
        cfg,
        adapters={"rented_notebook_gpu": a1, "paid_gpu": a_paid, "expensive_inc": a_exp, "local_container": a_loc},
        artifact_store=LocalArtifactStoreAdapter(pathlib.Path(cfg["training"]["store"]["dir"])),
    )
    res = ctrl.run(actor=_actor(), run_id="run-fb-2", bundle_dir=bundle, leak_counts=(0, 0, 0), locked_eval_sha256=eval_sha, stages=("sft",))
    assert res["status"] == "completed"
    assert res["adapter_id"] == "local_container"
    statuses = [a["status"] for a in res["attempts"]]
    assert statuses == ["capacity_unavailable", "skipped_paid_not_approved", "skipped_over_budget", "completed"]
    assert a_paid.calls == []
    assert a_exp.calls == []

    # Unverified release on failed attempt must abort immediately instead of trying next fallback
    a_leak = _OrderedProbeAdapter(
        "rented_notebook_gpu",
        tiers=[CapabilityTier("rented_notebook_gpu", "gpu_40g", "gpu", 40, True, "included", True, 2.0)],
        fail_after_provision_tiers={"gpu_40g"},
        fail_verify_release=True,
    )
    ctrl2 = TrainingController(
        cfg,
        adapters={"rented_notebook_gpu": a_leak, "paid_gpu": a_paid, "expensive_inc": a_exp, "local_container": a_loc},
        artifact_store=LocalArtifactStoreAdapter(pathlib.Path(cfg["training"]["store"]["dir"])),
    )
    res2 = ctrl2.run(actor=_actor(), run_id="run-fb-3", bundle_dir=bundle, leak_counts=(0, 0, 0), locked_eval_sha256=eval_sha, stages=("sft",))
    assert res2["status"] == "failed_release_verification"
    assert res2["release_verified"] is False


def test_config_rejects_unknown_attempt_adapter_and_non_bool_gates_and_safe_store(tmp_path):
    bad1 = tmp_path / "bad1.yml"
    bad1.write_text(json.dumps({"training": {"runtime": {"attempts": [{"adapter": "does_not_exist", "tier": "gpu_24g"}]}}}), encoding="utf-8")
    with pytest.raises(cfg_mod.ConfigError):
        cfg_mod.load(path=bad1, env={})

    bad2 = tmp_path / "bad2.yml"
    bad2.write_text(json.dumps({"training": {"gates": {"verify_release_always": "yes"}}}), encoding="utf-8")
    with pytest.raises(cfg_mod.ConfigError):
        cfg_mod.load(path=bad2, env={})

    store = LocalArtifactStoreAdapter(tmp_path / "safe-store")
    for bad in (".", "manifest.json", "../escape"):
        with pytest.raises(ValueError):
            store.put("run-1", bad, b"x")


def test_training_cost_and_fallback_feature_parses_scenarios():
    feature = pathlib.Path(__file__).resolve().parents[2] / "tests" / "acceptance" / "features" / "plt" / "35_training_cost_and_capacity_fallback.feature"
    text = feature.read_text(encoding="utf-8")
    assert "@PLT-312" in text and "@ORCH-54" in text
    scenarios = [line.strip() for line in text.splitlines() if line.strip().startswith("Scenario:")]
    assert len(scenarios) == 4
