"""Locked journey (UC-PLT-81 / PLT-FS-32 / PLT-F126): Setup script intake colocation & VM config preservation.

Behaviour-based contract through the public CLI and config loader interface
(zero network, zero real Temporal or Kaneo — fakes and local scratch files only).
Copy byte-for-byte to `tests/journey/test_setup_intake_colocation_locked_journey.py`
with mode 0444. Never edit, delete, skip, xfail, or weaken this file.

Required public interface for `deploy/vm/setup-chief-workers.sh`:
1. `bash deploy/vm/setup-chief-workers.sh generate-config <src> <dst> [py] [existing_cfg]`
   (also honours `EXISTING_CFG` env var when `[existing_cfg]` is omitted, and
   `config()` passes existing `"$CFG"` before `mv -f "$CFG.new" "$CFG"`):
   - Always sets `intake.colocate_on = "chief-den"` (never `"chief-plt"`).
   - Keeps `profiles.live` without an `intake` section so `chief-plt` under
     `CHIEF_PROFILE=live` never runs the intake worker or logs
     `"source 'kaneo' is not enabled"`.
   - When `existing_cfg` exists, carries over `profiles.den`, `profile_by_queue`
     (ensuring `chief-den: den`), and `gate_a` verbatim.
   - On a fresh VM with no existing config, generates a valid config loading
     cleanly through `orchestrator.config.load` with `intake.colocate_on: chief-den`,
     `profile_by_queue: {chief-den: den}`, `profiles.den` enabling Kaneo intake,
     and a `gate_a` role-routing section (`drafter`, `gate_a_checker`,
     `subagent_worker` with separation of duties).
   - Keeps `vm_dispatch.timeout_s == 930` unchanged.
   - Repeated regeneration is idempotent.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "deploy" / "vm" / "setup-chief-workers.sh").is_file():
            return parent
    return Path.cwd()


def _run_generate(
    src: Path,
    dst: Path,
    *,
    existing_arg: Path | None = None,
    existing_env: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    repo = _repo_root()
    script = repo / "deploy" / "vm" / "setup-chief-workers.sh"
    cmd = ["bash", str(script), "generate-config", str(src), str(dst), sys.executable]
    if existing_arg is not None:
        cmd.append(str(existing_arg))
    env = dict(os.environ)
    env.pop("EXISTING_CFG", None)
    if existing_env is not None:
        env["EXISTING_CFG"] = str(existing_env)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)


def _synthetic_live_vm_doc() -> dict:
    return {
        "intake": {
            "colocate_on": "chief-den",
        },
        "profile_by_queue": {
            "chief-den": "den",
        },
        "profiles": {
            "den": {
                "kaneo": {"writes_enabled": True},
                "intake": {
                    "dry_run": False,
                    "colocate_on": "chief-den",
                    "handoff": {"mode": "chief_enqueue"},
                    "poll": {"max_items": 500},
                    "sources": {
                        "kaneo": {
                            "enabled": True,
                            "projects": ["DEN"],
                            "statuses": ["to-do"],
                            "via": "api",
                            "poll_interval_s": 90,
                        }
                    },
                },
            }
        },
        "gate_a": {
            "roles": {
                "drafter": {"provider": "role-provider-a", "model": "role-model-draft", "effort": "medium"},
                "gate_a_checker": {"provider": "role-provider-b", "model": "role-model-check", "effort": "high"},
                "subagent_worker": {"provider": "role-provider-a", "model": "role-model-work", "effort": "high"},
            }
        },
    }


# 1. Regenerating against a live VM config preserves intake colocation, profiles.den, profile_by_queue, and gate_a
def test_locked_regenerate_from_live_vm_config_preserves_vm_sections_and_timeout(tmp_path: Path) -> None:
    repo = _repo_root()
    live_doc = _synthetic_live_vm_doc()
    live_yaml = tmp_path / "live.orchestrator.vm.yaml"
    live_yaml.write_text(yaml.safe_dump(live_doc, sort_keys=False), encoding="utf-8")
    out_yaml = tmp_path / "regen.orchestrator.vm.yaml"

    proc = _run_generate(repo / "config" / "orchestrator.yaml", out_yaml, existing_arg=live_yaml)
    assert proc.returncode == 0, proc.stderr

    doc = yaml.safe_load(out_yaml.read_text(encoding="utf-8"))
    assert doc["intake"]["colocate_on"] == "chief-den"
    assert doc["profile_by_queue"]["chief-den"] == "den"
    assert doc["profiles"]["den"] == live_doc["profiles"]["den"]
    assert doc["gate_a"] == live_doc["gate_a"]
    assert "intake" not in (doc.get("profiles") or {}).get("live", {})
    assert doc["vm_dispatch"]["enabled"] is True
    assert doc["vm_dispatch"]["timeout_s"] == 930


# 2. Fresh VM with no existing config produces a valid config with intake on chief-den, profiles.den, and gate_a
def test_locked_fresh_vm_generation_produces_valid_chief_den_config(tmp_path: Path) -> None:
    from orchestrator import config as C

    repo = _repo_root()
    out_yaml = tmp_path / "fresh.orchestrator.vm.yaml"
    proc = _run_generate(repo / "config" / "orchestrator.yaml", out_yaml)
    assert proc.returncode == 0, proc.stderr

    doc = yaml.safe_load(out_yaml.read_text(encoding="utf-8"))
    assert doc["intake"]["colocate_on"] == "chief-den"
    assert doc["profile_by_queue"]["chief-den"] == "den"
    assert "den" in (doc.get("profiles") or {})
    assert doc["profiles"]["den"]["intake"]["sources"]["kaneo"]["enabled"] is True
    assert "intake" not in (doc.get("profiles") or {}).get("live", {})
    assert doc["vm_dispatch"]["timeout_s"] == 930

    gate_a_roles = (doc.get("gate_a") or {}).get("roles") or {}
    for role in ("drafter", "gate_a_checker", "subagent_worker"):
        entry = gate_a_roles.get(role) or {}
        assert entry.get("provider") and entry.get("model") and entry.get("effort"), f"missing gate_a role {role}"
    assert (gate_a_roles["drafter"]["provider"], gate_a_roles["drafter"]["model"]) != (
        gate_a_roles["gate_a_checker"]["provider"],
        gate_a_roles["gate_a_checker"]["model"],
    ), "drafter and gate_a_checker must have distinct (provider, model) pairs"

    loaded_den = C.load(path=out_yaml, env={"CHIEF_QUEUE": "chief-den"})
    assert loaded_den["profile"] == "den"
    assert loaded_den["intake"]["colocate_on"] == "chief-den"
    assert loaded_den["intake"]["sources"]["kaneo"]["enabled"] is True


# 3. PLT worker skips intake colocation (no disabled-kaneo poll) while DEN worker enables Kaneo intake and colocates
def test_locked_plt_worker_skips_intake_while_den_worker_colocates_with_kaneo_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestrator import config as C
    from orchestrator import worker as WKR
    from orchestrator.intake import bridge as IB
    from orchestrator.intake import worker as IW

    repo = _repo_root()
    out_yaml = tmp_path / "workers.orchestrator.vm.yaml"
    proc = _run_generate(repo / "config" / "orchestrator.yaml", out_yaml)
    assert proc.returncode == 0, proc.stderr

    monkeypatch.setattr(WKR, "Worker", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr(IW, "Worker", MagicMock(return_value=MagicMock()))

    loaded_plt = C.load(path=out_yaml, env={"CHIEF_QUEUE": "chief-plt", "CHIEF_PROFILE": "live"})
    assert loaded_plt["intake"]["colocate_on"] == "chief-den"
    assert loaded_plt["intake"]["sources"]["kaneo"]["enabled"] is False
    assert IB.should_colocate_intake("chief-plt", colocate_on=str(loaded_plt["intake"]["colocate_on"])) is False
    assert len(WKR.build_workers(MagicMock(), loaded_plt)) == 1

    loaded_den = C.load(path=out_yaml, env={"CHIEF_QUEUE": "chief-den"})
    assert loaded_den["profile"] == "den"
    assert loaded_den["intake"]["colocate_on"] == "chief-den"
    assert loaded_den["intake"]["sources"]["kaneo"]["enabled"] is True
    assert IB.should_colocate_intake("chief-den", colocate_on=str(loaded_den["intake"]["colocate_on"])) is True
    assert len(WKR.build_workers(MagicMock(), loaded_den)) == 2


# 4. EXISTING_CFG env carry-over and setup script config() wiring preserve VM sections and keep dispatch timeout intact
def test_locked_existing_cfg_env_and_script_config_step_preserve_sections_and_timeout(tmp_path: Path) -> None:
    repo = _repo_root()
    live_doc = _synthetic_live_vm_doc()
    live_yaml = tmp_path / "existing.vm.yaml"
    live_yaml.write_text(yaml.safe_dump(live_doc, sort_keys=False), encoding="utf-8")
    out_yaml = tmp_path / "env-carryover.vm.yaml"

    proc = _run_generate(repo / "config" / "orchestrator.yaml", out_yaml, existing_env=live_yaml)
    assert proc.returncode == 0, proc.stderr

    doc = yaml.safe_load(out_yaml.read_text(encoding="utf-8"))
    assert doc["intake"]["colocate_on"] == "chief-den"
    assert doc["profile_by_queue"]["chief-den"] == "den"
    assert doc["profiles"]["den"] == live_doc["profiles"]["den"]
    assert doc["gate_a"] == live_doc["gate_a"]
    assert doc["vm_dispatch"]["timeout_s"] == 930

    script_text = (repo / "deploy" / "vm" / "setup-chief-workers.sh").read_text(encoding="utf-8")
    assert 'intake["colocate_on"] = "chief-plt"' not in script_text
    assert "timeout_s: 930" in script_text
    for required in ("generate_vm_config", 'mv -f "$CFG.new" "$CFG"', "C.load()", "remotes()", "status()", "chiefs()"):
        assert required in script_text, f"missing {required!r} in setup-chief-workers.sh"


# 5. Repeated regeneration is idempotent across intake, profiles, profile_by_queue, gate_a, and vm_dispatch
def test_locked_regeneration_is_idempotent(tmp_path: Path) -> None:
    repo = _repo_root()
    live_doc = _synthetic_live_vm_doc()
    live_yaml = tmp_path / "seed.vm.yaml"
    live_yaml.write_text(yaml.safe_dump(live_doc, sort_keys=False), encoding="utf-8")

    out1 = tmp_path / "pass1.vm.yaml"
    out2 = tmp_path / "pass2.vm.yaml"

    p1 = _run_generate(repo / "config" / "orchestrator.yaml", out1, existing_arg=live_yaml)
    assert p1.returncode == 0, p1.stderr
    p2 = _run_generate(repo / "config" / "orchestrator.yaml", out2, existing_arg=out1)
    assert p2.returncode == 0, p2.stderr

    d1 = yaml.safe_load(out1.read_text(encoding="utf-8"))
    d2 = yaml.safe_load(out2.read_text(encoding="utf-8"))
    for key in ("temporal", "intake", "profiles", "profile_by_queue", "gate_a", "vm_dispatch"):
        assert key in d1 and key in d2, f"missing section {key!r} after regeneration"
        assert d1[key] == d2[key], f"section {key!r} drifted on second regeneration"
    assert d2["intake"]["colocate_on"] == "chief-den"
    assert d2["profile_by_queue"]["chief-den"] == "den"
