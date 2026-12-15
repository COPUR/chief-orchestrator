"""RED unit tests for ORCH-17: single config loader settings & RBAC for decision_llm and training."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest
import yaml

from orchestrator import auth as A, config as C
from orchestrator.decision_llm import rbac


def _write_cfg(tmp_path, doc):
    p = tmp_path / "orch.yaml"
    p.write_text(yaml.safe_dump(doc))
    return p


def test_decision_llm_and_training_defaults_live_in_single_loader():
    c = C.load(env={})
    dl = c["decision_llm"]
    assert dl["adapter"] == "container"
    assert dl["shadow_mode"] is False
    assert dl["darwin"]["host"] == "127.0.0.1"
    assert dl["darwin"]["model_id"] == "Qwen3.5-9B"
    assert dl["darwin"]["fallback_model_id"] == "Qwen3.5-4B"
    assert dl["resource_gate"]["min_reclaimable_gib"] >= 10.0
    assert dl["resource_gate"]["max_swap_mb"] <= 512.0
    assert dl["resource_gate"]["min_free_disk_gb"] >= 15.0
    assert dl["resource_gate"]["max_load1"] <= 40.0
    assert dl["eval"]["min_gain_pct"] == 2.0
    assert dl["eval"]["max_per_type_drop_pct"] == 3.0
    assert dl["io_budget"]["max_reads"] >= 1
    assert dl["io_budget"]["max_writes"] >= 1
    assert dl["io_budget"]["max_network_calls"] >= 1
    assert dl["io_budget"]["max_latency_ms"] >= 1

    tr = c["training"]
    assert tr["adapter"] == "fake"
    assert tr["enabled"] is False
    assert tr["colab"]["gpu"] == "A100"
    assert tr["colab"]["gpu_fallbacks"] == ["A100", "L4", "T4"]
    assert tr["colab"]["background"] is True
    assert tr["colab"]["auth_mode"] == "oauth2"
    assert tr["colab"]["monthly_budget_cap_units"] > 0
    assert tr["colab"]["per_run_budget_cap_units"] > 0


def test_env_overrides_for_decision_llm_and_training_in_single_loader(tmp_path):
    env = {
        "CHIEF_DECISION_ADAPTER": "darwin",
        "CHIEF_DECISION_MODEL_VERSION": "v3",
        "CHIEF_TRAINING_ADAPTER": "colab_cli",
        "CHIEF_TRAINING_MONTHLY_CAP": "80",
    }
    c = C.load(env=env)
    assert c["decision_llm"]["adapter"] == "darwin"
    assert c["decision_llm"]["active_model_version"] == "v3"
    assert c["training"]["adapter"] == "colab_cli"
    assert c["training"]["colab"]["monthly_budget_cap_units"] == 80.0


@pytest.mark.parametrize(
    "patch,msg",
    [
        ({"decision_llm": {"adapter": "remote-cloud"}}, "decision_llm.adapter"),
        ({"decision_llm": {"darwin": {"host": "0.0.0.0"}}}, "loopback"),
        ({"decision_llm": {"darwin": {"port": 80}}}, "port"),
        ({"decision_llm": {"resource_gate": {"min_reclaimable_gib": 2.0}}}, "min_reclaimable_gib"),
        ({"decision_llm": {"io_budget": {"max_reads": 0}}}, "io_budget"),
        ({"training": {"adapter": "magic"}}, "training.adapter"),
        ({"training": {"colab": {"auth_mode": "password"}}}, "auth_mode"),
        ({"training": {"colab": {"gpu": "H100"}}}, "gpu"),
        ({"training": {"colab": {"monthly_budget_cap_units": 0}}}, "monthly_budget_cap_units"),
    ],
)
def test_validation_rejects_invalid_decision_and_training_config(tmp_path, patch, msg):
    with pytest.raises(C.ConfigError, match=msg):
        C.load(path=_write_cfg(tmp_path, patch), env={})


def test_rbac_separates_orchestrator_lead_and_training_roles():
    assert A.can("orchestrator", "decision.advise") is True
    assert A.can("orchestrator", "decision.record") is True
    assert A.can("orchestrator", "decision.label") is False
    assert A.can("orchestrator", "model.promote") is False
    assert A.can("orchestrator", "model.rollback") is False
    assert A.can("orchestrator", "training.run") is False

    assert A.can("lead", "decision.label") is True
    assert A.can("lead", "model.promote") is True
    assert A.can("lead", "model.rollback") is True

    assert A.can("trainer", "training.run") is True
    assert A.can("trainer", "decision.advise") is False

    with pytest.raises(PermissionError):
        rbac.require_role({"user": "orch-1", "role": "orchestrator"}, "model.promote")
    with pytest.raises(PermissionError):
        rbac.require_role({"user": "dec-1", "role": "orchestrator"}, "training.run")
    with pytest.raises(PermissionError):
        rbac.require_role(None, "decision.advise")
