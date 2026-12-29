"""TDD unit + executable Gherkin tests for PLT-162 / UC-PLT-59 / PLT-FS-11 / PLT-F92."""
from __future__ import annotations

import pathlib
import subprocess

import pytest

from orchestrator import gate_b as GB, mergegates as MG
from orchestrator.intake import bridge as B

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _green_inputs():
    ci = {"ok": True}
    tdd = {"ok": True, "violations": [], "metrics": {"coverage_lines": 85.0, "min_module_coverage": 85.0, "ignore_pragmas_added": 0, "inherited_missing": 0}}
    sec = {"ok": True, "violations": []}
    pol = {"ok": True, "violations": []}
    return ci, tdd, sec, pol


def test_scenario1_and_2_per_order_model_effort_validation(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        B.validate_effort(None)
    assert B.validate_effort("high") == "high"
    with pytest.raises(ValueError):
        B.validate_effort("ultra")

    seen_cmds = []
    def fake_run(cmd, **kw):
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="# PLT-162 UC-PLT-59 PLT-FS-11 PLT-F92\n", stderr="")

    monkeypatch.setattr(B.subprocess, "run", fake_run)
    out_path = tmp_path / "order.md"
    B._default_agy_drafter("prompt", out_path, 900, model="gemini-helium-high", effort="high")
    assert "--model" in seen_cmds[0] and "gemini-helium-high" in seen_cmds[0]
    assert "--effort" in seen_cmds[0] and "high" in seen_cmds[0]

    # deploy/vm/agy_dispatch.sh rejects invalid effort fail-closed
    monkeypatch.undo()
    script = ROOT / "deploy" / "vm" / "agy_dispatch.sh"
    assert script.exists()
    r = subprocess.run(["bash", str(script), "PLT", str(out_path)], env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "AGY_EFFORT": "ultra"}, capture_output=True, text=True, timeout=10)
    assert r.returncode != 0


def test_scenario3_4_10_11_gate_b_evaluation_rules():
    ci, tdd, sec, pol = _green_inputs()
    g = MG.gate_b_automerge_gates(ci, tdd, sec, pol, mergeable=True)
    assert MG.blocking(g) == []

    # Scenario 4: min-module < 85% blocks even when bundle is 92%
    tdd_low_mod = {**tdd, "metrics": {**tdd["metrics"], "coverage_lines": 92.0, "min_module_coverage": 84.9}}
    g_mod = MG.gate_b_automerge_gates(ci, tdd_low_mod, sec, pol, mergeable=True)
    assert "coverage_ge_85_bundle_and_modules" in MG.blocking(g_mod)

    # Scenario 10: unmergeable blocks
    g_unm = MG.gate_b_automerge_gates(ci, tdd, sec, pol, mergeable=False)
    assert "mergeable" in MG.blocking(g_unm)

    # Scenario 11: test_removed fails manifest
    tdd_del = {**tdd, "violations": [{"code": "test_removed"}]}
    g_del = MG.gate_b_automerge_gates(ci, tdd_del, sec, pol, mergeable=True)
    assert "cumulative_manifest_pass" in MG.blocking(g_del)


def test_scenario5_6_7_8_9_gate_b_automerge_drift_idempotency_red_and_masking(tmp_path):
    store = GB.GateBDecisionStore(tmp_path / "decisions.json")
    ci, tdd, sec, pol = _green_inputs()
    merges, tg, kaneo, pr_cmts, routed = [], [], [], [], []

    # Scenario 5: all green -> squash-merge + report-only notifications
    res = GB.evaluate_and_execute_gate_b(
        repo="COPUR/chief-orchestrator",
        pr_number=47,
        head_sha="abc1234",
        card_key="PLT-162",
        owning_chief="PLT",
        ci=ci, tdd=tdd, sec=sec, pol=pol, mergeable=True,
        store=store,
        head_sha_fetcher=lambda r, p: "abc1234",
        squash_merger=lambda r, p, s: (merges.append((r, p, s)) or {"merged": True, "merge_sha": "m999"}),
        telegram_sender=lambda msg: tg.append(msg),
        kaneo_commenter=lambda card, msg: kaneo.append((card, msg)),
        pr_commenter=lambda r, p, msg: pr_cmts.append((r, p, msg)),
        fix_router=lambda fam, order: routed.append((fam, order)),
    )
    assert res["action"] == "merged"
    assert merges == [("COPUR/chief-orchestrator", 47, "abc1234")]
    assert len(tg) == 1 and len(kaneo) == 1 and len(pr_cmts) == 1 and len(routed) == 0

    # Scenario 7: idempotent replay
    res2 = GB.evaluate_and_execute_gate_b(
        repo="COPUR/chief-orchestrator",
        pr_number=47,
        head_sha="abc1234",
        card_key="PLT-162",
        owning_chief="PLT",
        ci=ci, tdd=tdd, sec=sec, pol=pol, mergeable=True,
        store=store,
        head_sha_fetcher=lambda r, p: "abc1234",
        squash_merger=lambda r, p, s: merges.append((r, p, s)),
        telegram_sender=lambda msg: tg.append(msg),
    )
    assert res2["action"] == "idempotent_replay"
    assert len(merges) == 1 and len(tg) == 1

    # Scenario 6: head SHA drifted before merge -> abort
    res_drift = GB.evaluate_and_execute_gate_b(
        repo="COPUR/chief-orchestrator",
        pr_number=48,
        head_sha="abc1234",
        card_key="PLT-162",
        owning_chief="PLT",
        ci=ci, tdd=tdd, sec=sec, pol=pol, mergeable=True,
        store=store,
        head_sha_fetcher=lambda r, p: "def5678",
        squash_merger=lambda r, p, s: merges.append((r, p, s)),
    )
    assert res_drift["action"] == "head_sha_drifted"
    assert len(merges) == 1

    # Scenario 8 & 9: red gate -> no merge, masked blocker report, routed to owning chief
    secret_tok = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    res_red = GB.evaluate_and_execute_gate_b(
        repo="COPUR/consent-management-service",
        pr_number=12,
        head_sha="red9999",
        card_key="CON-5",
        owning_chief="CON",
        ci={"ok": False, "detail": f"token={secret_tok}"},
        tdd=tdd, sec=sec, pol=pol, mergeable=True,
        store=store,
        head_sha_fetcher=lambda r, p: "red9999",
        squash_merger=lambda r, p, s: merges.append((r, p, s)),
        telegram_sender=lambda msg: tg.append(msg),
        kaneo_commenter=lambda card, msg: kaneo.append((card, msg)),
        pr_commenter=lambda r, p, msg: pr_cmts.append((r, p, msg)),
        fix_router=lambda fam, order: routed.append((fam, order)),
    )
    assert res_red["action"] == "blocked"
    assert len(merges) == 1
    assert routed and routed[0][0] == "CON"
    assert secret_tok not in tg[-1]


def test_scenario12_portability_no_mac_dependencies():
    for rel in ("src/orchestrator/gate_b.py", "deploy/vm/agy_dispatch.sh"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        for forbidden in ("limactl", "/Users/", "keychain"):
            assert forbidden not in text, f"{rel} contains forbidden {forbidden!r}"
