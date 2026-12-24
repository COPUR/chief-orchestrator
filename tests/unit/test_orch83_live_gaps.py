"""TDD unit tests for ORCH-83 (UC-PLT-05 / PLT-FS-04 / PLT-F05..F07): Multi-family live enablement & Linux VM portability."""
from __future__ import annotations

import pathlib
import yaml

from orchestrator import activities as A, config as C
from orchestrator.chiefs.registry import ChiefRegistry


def test_gap1_policy_chiefs_yaml_has_all_seven_families_without_keychain():
    root = pathlib.Path(__file__).resolve().parents[2]
    doc = yaml.safe_load((root / "policy" / "chiefs.yaml").read_text(encoding="utf-8"))
    chiefs = doc["chiefs"]
    for fam in ("DEN", "PLT", "CON", "OPF", "MSF", "LEND", "CBDC"):
        assert fam in chiefs
        assert chiefs[fam]["task_queue"] == f"chief-{fam.lower()}"
        assert chiefs[fam]["github_app"] == "linux-agent-host-pilot"
        assert "keychain_service" not in chiefs[fam]


def test_gap4_gh_env_uses_vm_github_app_no_keychain(tmp_path, monkeypatch):
    helper = tmp_path / "gh-app-token.sh"
    helper.write_text("#!/bin/sh\necho ghs_fake_token_123\n")
    helper.chmod(0o755)
    monkeypatch.setitem(A._C, "vm_github", {"token_helper": str(helper), "app_name": "linux-agent-host-pilot"})
    called = []
    monkeypatch.setattr(A, "_run", lambda cmd, **kw: (called.append(cmd) or (0, "ghs_fake_token_123\n", "")))

    env, ident = A._gh_env("PLT")
    assert ident == "gh-app:linux-agent-host-pilot"
    assert env["GH_TOKEN"] == "ghs_fake_token_123"
    assert called[0] == [str(helper)]
    assert "security" not in " ".join(called[0])


def test_gap5_linux_vm_guard_and_configurable_pg_container(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "GUARD", tmp_path / "nonexistent-mac-guard.sh")
    res = A.mac_guard()
    assert res["platform"] == "linux-vm"
    assert "ok" in res

    seen_cmds = []
    monkeypatch.setitem(A._C["release"], "pg_container", "ah-postgres")
    monkeypatch.setattr(A, "_run", lambda cmd, **kw: (seen_cmds.append(cmd) or (0, "t1\x1f83\x1fTitle\x1fto-do\x1fDesc\x1fORCH\n", "")))
    card = A.kaneo_card("ORCH-83")
    assert card["key"] == "ORCH-83"
    assert "ah-postgres" in seen_cmds[0]
    assert "agent-squads-postgres-1" not in seen_cmds[0]


def test_gap7_and_gap8_multi_family_heartbeats_fresh_in_registry(tmp_path):
    reg = ChiefRegistry(tmp_path / "chiefs", ttl_s=300)
    for fam in ("DEN", "PLT", "CON", "OPF", "MSF", "LEND", "CBDC"):
        cid = f"chief-{fam.lower()}"
        reg.register(cid, fam, f"chief-{fam.lower()}", ["tdd"], f"{fam.lower()}-agent", f"file:agent-host.{fam.lower()}", by="test")
        hb = reg.heartbeat(cid, by="test")
        assert hb["healthy"] is True
        assert hb["family"] == fam
