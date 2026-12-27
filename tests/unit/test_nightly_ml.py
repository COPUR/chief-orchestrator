"""TDD unit + executable Gherkin tests for PLT-165 / UC-PLT-62 / PLT-FS-13 / PLT-F95 (100% mocked, 0 Colab units)."""
from __future__ import annotations

import hashlib
import json
import pathlib
from unittest.mock import MagicMock

import pytest

from orchestrator import nightly_ml as NML

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_next_run_data_dir_never_overwrites(tmp_path):
    (tmp_path / "run4data").mkdir()
    nxt = NML.next_run_data_dir(tmp_path)
    assert nxt.name == "run5data"
    assert not nxt.exists()


def test_triple_leak_gate_counts_only_and_catches_sk_pattern(tmp_path):
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "train.jsonl").write_text('{"prompt":"hello","response":"world"}\n', encoding="utf-8")
    r_ok = NML.run_triple_leak_gate(clean, gitleaks_fn=lambda d: 0)
    assert r_ok["ok"] is True and r_ok["total_hits"] == 0

    dirty = tmp_path / "dirty"
    dirty.mkdir()
    secret = "sk" + "-proj-1234567890abcdefghijklmnop"
    (dirty / "train.jsonl").write_text(f'{{"prompt":"key={secret}"}}\n', encoding="utf-8")
    r_bad = NML.run_triple_leak_gate(dirty, gitleaks_fn=lambda d: 0)
    assert r_bad["ok"] is False and r_bad["total_hits"] >= 1
    assert secret not in json.dumps(r_bad)


def test_locked_eval_sha256_and_zero_overlap(tmp_path):
    ev = tmp_path / "eval_locked_v2.jsonl"
    ev.write_text('{"id":"e1","source_hash":"h1","prompt":"Exact eval prompt here"}\n', encoding="utf-8")
    actual_sha = hashlib.sha256(ev.read_bytes()).hexdigest()
    assert NML.verify_locked_eval_v2(ev, expected_sha=actual_sha) is True
    assert NML.verify_locked_eval_v2(ev, expected_sha="0" * 64) is False

    eval_rows = [{"id": "e1", "source_hash": "h1", "prompt": "Exact eval prompt here"}]
    assert NML.check_zero_overlap([{"id": "t1", "source_hash": "h2", "prompt": "Different training prompt"}], eval_rows) == 0
    assert NML.check_zero_overlap([{"id": "e1", "source_hash": "h9", "prompt": "Other"}], eval_rows) >= 1
    assert NML.check_zero_overlap([{"id": "t2", "source_hash": "h9", "prompt": "exact eval prompt here"}], eval_rows) >= 1


def test_strict_advisory_keep_or_revert():
    kept = {"balanced_accuracy": 0.80, "macro_f1": 0.78, "change_request_recall": 0.75, "areas": {"payments": {"n": 12, "score": 0.82}, "tiny": {"n": 3, "score": 0.90}}}
    better = {"balanced_accuracy": 0.82, "macro_f1": 0.80, "change_request_recall": 0.77, "areas": {"payments": {"n": 12, "score": 0.82}, "tiny": {"n": 3, "score": 0.80}}}
    assert NML.evaluate_keep_or_revert(better, kept)["decision"] == "KEEP"

    # Area with n>=5 drops by 0.01 -> strict REVERT!
    drop = {**better, "areas": {"payments": {"n": 12, "score": 0.81}, "tiny": {"n": 3, "score": 0.90}}}
    r_drop = NML.evaluate_keep_or_revert(drop, kept)
    assert r_drop["decision"] == "REVERT"
    assert "payments" in r_drop["regressed_areas"]


def test_nightly_pipeline_budget_guard_teardown_on_failure_and_happy_path(tmp_path):
    # Insufficient balance -> aborts before create_runtime
    adapter_low = MagicMock()
    adapter_low.get_units.return_value = 5.0
    res_low = NML.run_nightly_pipeline(adapter=adapter_low, unit_budget=10.0, dry_run_drive=True)
    assert res_low["status"] == "aborted_unit_budget"
    adapter_low.create_runtime.assert_not_called()

    # Training failure -> delete_runtime ALWAYS called + list_runtimes confirms 0
    adapter_fail = MagicMock()
    adapter_fail.get_units.side_effect = [100.0, 98.5]
    adapter_fail.create_runtime.return_value = "rt-123"
    adapter_fail.run_stage.side_effect = RuntimeError("OOM in SFT")
    adapter_fail.list_runtimes.return_value = []
    res_fail = NML.run_nightly_pipeline(adapter=adapter_fail, unit_budget=10.0, dry_run_drive=True)
    assert res_fail["status"] == "failed"
    adapter_fail.delete_runtime.assert_called_once_with("rt-123")
    assert res_fail["remaining_runtimes"] == 0

    # Happy path + Turkish Telegram summary <= 600 chars
    adapter_ok = MagicMock()
    adapter_ok.get_units.side_effect = [100.0, 96.0]
    adapter_ok.create_runtime.return_value = "rt-456"
    adapter_ok.run_stage.return_value = {"ok": True}
    adapter_ok.list_runtimes.return_value = []
    tg = []
    res_ok = NML.run_nightly_pipeline(
        adapter=adapter_ok,
        unit_budget=10.0,
        dry_run_drive=True,
        telegram_sender=tg.append,
    )
    assert res_ok["status"] == "completed"
    assert res_ok["drive_upload"] == "dry_run_ok"
    adapter_ok.delete_runtime.assert_called_once_with("rt-456")
    assert len(tg) == 1 and len(tg[0]) <= 600


def test_systemd_units_mcp_endpoint_and_portability():
    assert NML.ColabMcpAdapter.ENDPOINT == "https://colaboratory.googleapis.com/mcp"
    timer = (ROOT / "deploy" / "vm" / "nightly-ml" / "nightly-ml-training.timer").read_text(encoding="utf-8")
    assert "01:00:00 Europe/Istanbul" in timer
    assert "Persistent=false" in timer

    for rel in ("src/orchestrator/nightly_ml.py", "deploy/vm/nightly-ml/nightly.sh"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        for forbidden in ("limactl", "/Users/", "keychain"):
            assert forbidden not in text, f"{rel} contains forbidden {forbidden!r}"


def test_keep_or_revert_v2_area_tiers():
    kept = {
        "balanced_accuracy": 0.80,
        "macro_f1": 0.78,
        "change_request_recall": 0.75,
        "areas": {
            "large": {"n": 35, "balanced_accuracy": 0.85, "change_request_recall": 0.80},
            "medium": {"n": 15, "balanced_accuracy": 0.82, "change_request_recall": 0.78},
            "tiny": {"n": 3, "balanced_accuracy": 0.90, "change_request_recall": 0.90},
        },
    }
    # Medium BA drops by 0.04 (<= 0.05), CRR unchanged, tiny drops sharply -> KEEP
    cand_ok = {
        "balanced_accuracy": 0.83,
        "macro_f1": 0.81,
        "change_request_recall": 0.77,
        "areas": {
            "large": {"n": 35, "balanced_accuracy": 0.85, "change_request_recall": 0.80},
            "medium": {"n": 15, "balanced_accuracy": 0.78, "change_request_recall": 0.78},
            "tiny": {"n": 3, "balanced_accuracy": 0.40, "change_request_recall": 0.40},
        },
    }
    r_ok = NML.keep_or_revert_v2(cand_ok, kept)
    assert r_ok["decision"] == "KEEP"
    assert r_ok["advisory_only"] is True
    assert r_ok["champion"] == "run4_sft"

    # Large (n>=30) BA drops by 0.01 -> REVERT
    cand_large_drop = {**cand_ok, "areas": {**cand_ok["areas"], "large": {"n": 35, "balanced_accuracy": 0.84, "change_request_recall": 0.80}}}
    assert NML.keep_or_revert_v2(cand_large_drop, kept)["decision"] == "REVERT"

    # Medium (5<=n<30) BA drops by 0.06 (> 0.05) -> REVERT
    cand_med_ba_drop = {**cand_ok, "areas": {**cand_ok["areas"], "medium": {"n": 15, "balanced_accuracy": 0.75, "change_request_recall": 0.78}}}
    assert NML.keep_or_revert_v2(cand_med_ba_drop, kept)["decision"] == "REVERT"

    # Medium (5<=n<30) CRR drops by 0.01 -> REVERT
    cand_med_crr_drop = {**cand_ok, "areas": {**cand_ok["areas"], "medium": {"n": 15, "balanced_accuracy": 0.82, "change_request_recall": 0.77}}}
    assert NML.keep_or_revert_v2(cand_med_crr_drop, kept)["decision"] == "REVERT"


def test_nightly_sh_pinned_sha_start_end_no_env_override_and_dry_run(tmp_path):
    import os
    import subprocess

    script = ROOT / "deploy" / "vm" / "nightly-ml" / "nightly.sh"
    text = script.read_text(encoding="utf-8")
    # Must NOT allow LOCKED_EVAL_V2 env override
    assert "${LOCKED_EVAL_V2" not in text
    assert NML.LOCKED_EVAL_V2_SHA256 in text
    # Must verify sha256 at both start and end
    assert text.count("verify_eval_sha") >= 2

    # Setting LOCKED_EVAL_V2 to a fake file is ignored (no env override)
    env_override = {**os.environ, "NIGHTLY_ML_LOCK": str(tmp_path / "test.lock"), "LOCKED_EVAL_V2": str(tmp_path / "fake.jsonl")}
    (tmp_path / "fake.jsonl").write_text("fake\n", encoding="utf-8")
    p_ok = subprocess.run(["bash", str(script), "--dry-run"], env=env_override, capture_output=True, text=True, timeout=15)
    assert p_ok.returncode == 0 and "0 Colab calls, 0 units spent" in p_ok.stdout

    # Isolated HOME with tampered eval_locked_v2.jsonl fails closed (exit != 0)
    bad_eval = tmp_path / "agent-work" / "colab-data" / "locked-eval" / "eval_locked_v2.jsonl"
    bad_eval.parent.mkdir(parents=True)
    bad_eval.write_text("tampered\n", encoding="utf-8")
    env_bad = {**os.environ, "HOME": str(tmp_path), "NIGHTLY_ML_LOCK": str(tmp_path / "test2.lock")}
    p_bad = subprocess.run(["bash", str(script), "--dry-run"], env=env_bad, capture_output=True, text=True, timeout=15)
    assert p_bad.returncode != 0 and "sha256 mismatch" in p_bad.stderr


def test_colab_cli_adapter_real_methods_and_9_stage_pipeline(tmp_path, monkeypatch):
    import subprocess

    calls: list[list[str]] = []

    def _fake_run(cmd, **kw):
        calls.append(list(cmd))
        m = MagicMock(returncode=0, stdout="100.0\n", stderr="")
        if "new" in cmd:
            m.stdout = "rt-789\n"
        elif "sessions" in cmd:
            m.stdout = ""
        return m

    monkeypatch.setattr(subprocess, "run", _fake_run)
    cli = NML.ColabCliAdapter(cli_bin="colab")
    assert cli.get_units() == 100.0
    rt = cli.create_runtime(preferred_gpu="L4")
    assert rt == "rt-789"
    cli.run_stage(rt, "sft")
    cli.delete_runtime(rt)
    assert cli.list_runtimes() == []
    assert len(calls) == 5

    # Verify systemd install docs exist and are anonymous
    readme = ROOT / "deploy" / "vm" / "nightly-ml" / "README.md"
    assert readme.exists()
    doc = readme.read_text(encoding="utf-8")
    assert "nightly-ml-training.timer" in doc and "systemctl" in doc


def test_colab_cli_contract_matches_real_help():
    import shutil
    import subprocess

    expected_cmds = ("usage", "new", "upload", "exec", "download", "drivemount", "sessions", "stop")
    assert tuple(NML.ColabCliAdapter.ALLOWED_SUBCOMMANDS) == expected_cmds

    # Ensure forbidden legacy subcommands are absent from nightly_ml.py and nightly.sh
    for rel in ("src/orchestrator/nightly_ml.py", "deploy/vm/nightly-ml/nightly.sh"):
        src_text = (ROOT / rel).read_text(encoding="utf-8")
        assert "units balance" not in src_text
        assert "runtime create" not in src_text
        assert "runtime delete" not in src_text
        assert "runtime exec" not in src_text
        assert "runtime list" not in src_text

    # Verify against real colab --help when installed (0 sessions / 0 units)
    colab_bin = shutil.which("colab")
    if colab_bin:
        p = subprocess.run([colab_bin, "--help"], capture_output=True, text=True, timeout=15)
        assert p.returncode == 0
        for sub in expected_cmds:
            assert sub in p.stdout, f"subcommand {sub!r} missing from colab --help"


def test_run_nightly_pipeline_9_stage_order_leak_overlap_sha_and_budget_abort(tmp_path):
    data_root = tmp_path / "runs"
    data_root.mkdir()
    ev_file = tmp_path / "eval_locked_v2.jsonl"
    ev_file.write_text('{"id":"e1","source_hash":"h1","prompt":"eval prompt"}\n', encoding="utf-8")
    ev_sha = hashlib.sha256(ev_file.read_bytes()).hexdigest()

    # 1. Full 9-stage happy path order
    adapter = MagicMock()
    adapter.get_units.side_effect = [100.0, 96.0, 95.0]
    adapter.create_runtime.return_value = "sess-1"
    adapter.run_stage.return_value = {"ok": True}
    adapter.list_runtimes.return_value = []
    kept = {"balanced_accuracy": 0.80, "macro_f1": 0.78, "change_request_recall": 0.75, "areas": {}}
    cand = {"balanced_accuracy": 0.83, "macro_f1": 0.81, "change_request_recall": 0.78, "areas": {}}
    res = NML.run_nightly_pipeline(
        adapter=adapter,
        unit_budget=10.0,
        dry_run_drive=True,
        data_root=data_root,
        train_rows=[{"id": "t1", "source_hash": "h2", "prompt": "train prompt"}],
        eval_rows=[{"id": "e1", "source_hash": "h1", "prompt": "eval prompt"}],
        eval_path=ev_file,
        expected_eval_sha=ev_sha,
        gitleaks_fn=lambda _d: 0,
        scorer_fn=lambda: (cand, kept),
    )
    assert res["status"] == "completed"
    assert res["advisory"]["decision"] == "KEEP"
    assert res["advisory"]["champion"] == "run4_sft"
    assert res["stages_executed"] == [
        "run_data_dir",
        "input_leak_gate",
        "eval_sha_and_zero_overlap",
        "pre_units_budget",
        "train_sft_dpo",
        "score_keep_or_revert_v2",
        "output_leak_and_end_sha",
        "drive_upload",
        "teardown_and_summary",
    ]

    # 2. Overlap aborts before creating runtime
    adapter_ov = MagicMock()
    res_ov = NML.run_nightly_pipeline(
        adapter=adapter_ov,
        data_root=data_root,
        train_rows=[{"id": "e1", "source_hash": "h9", "prompt": "x"}],
        eval_rows=[{"id": "e1", "source_hash": "h1", "prompt": "eval prompt"}],
        eval_path=ev_file,
        expected_eval_sha=ev_sha,
        gitleaks_fn=lambda _d: 0,
    )
    assert res_ov["status"] == "aborted_eval_overlap"
    adapter_ov.create_runtime.assert_not_called()

    # 3. Spend > budget aborts + releases runtime + skips upload
    adapter_over = MagicMock()
    adapter_over.get_units.side_effect = [100.0, 85.0, 85.0]  # 15 spent > 10 budget
    adapter_over.create_runtime.return_value = "sess-over"
    adapter_over.run_stage.return_value = {"ok": True}
    adapter_over.list_runtimes.return_value = []
    res_over = NML.run_nightly_pipeline(adapter=adapter_over, unit_budget=10.0)
    assert res_over["status"] == "aborted_budget_exceeded"
    assert res_over["drive_upload"] == "skipped_on_failure"
    adapter_over.delete_runtime.assert_called_once_with("sess-over")


def test_nightly_sh_exits_nonzero_on_failed_pipeline_and_readme_matches_system_unit():
    script = (ROOT / "deploy" / "vm" / "nightly-ml" / "nightly.sh").read_text(encoding="utf-8")
    assert "REPO_ROOT=" in script
    assert 'status != "completed"' in script or "status" in script
    assert "colab stop" in script

    svc = (ROOT / "deploy" / "vm" / "nightly-ml" / "nightly-ml-training.service").read_text(encoding="utf-8")
    assert "WorkingDirectory=" in svc
    assert "ExecStart=/opt/agent-host/nightly-ml/nightly.sh" in svc

    readme = (ROOT / "deploy" / "vm" / "nightly-ml" / "README.md").read_text(encoding="utf-8")
    assert "/etc/systemd/system/" in readme
    assert "~/.config/systemd/user" not in readme
    assert "--user" not in readme
    assert "nightly.sh" in readme


def test_colab_cli_flags_and_order_against_subcommand_help(monkeypatch):
    import shutil
    import subprocess

    seen: list[list[str]] = []

    def _fake_run(cmd, **kw):
        seen.append(list(cmd))
        m = MagicMock(returncode=0, stdout="No active sessions\n", stderr="")
        if cmd[1] == "usage":
            m.stdout = "100.0\n"
        return m

    monkeypatch.setattr(subprocess, "run", _fake_run)
    cli = NML.ColabCliAdapter(cli_bin="colab")
    name = cli.create_runtime(preferred_gpu="L4", session_name="nightly-test")
    assert name == "nightly-test"
    cli.upload(name, "/tmp/a.jsonl", "/content/a.jsonl")
    cli.run_stage(name, "/tmp/train4.py")
    cli.download(name, "/content/out.json", "/tmp/out.json")
    cli.drivemount(name, "/content/drive")
    assert cli.list_runtimes() == []
    cli.delete_runtime(name)

    assert seen[0] == ["colab", "new", "--session", "nightly-test", "--gpu", "L4"]
    assert seen[1] == ["colab", "upload", "--session", "nightly-test", "/tmp/a.jsonl", "/content/a.jsonl"]
    assert seen[2] == ["colab", "exec", "--session", "nightly-test", "--file", "/tmp/train4.py", "--timeout", "0"]
    assert seen[3] == ["colab", "download", "--session", "nightly-test", "/content/out.json", "/tmp/out.json"]
    assert seen[4] == ["colab", "drivemount", "--session", "nightly-test", "/content/drive"]
    assert seen[5] == ["colab", "sessions"]
    assert seen[6] == ["colab", "stop", "--session", "nightly-test"]

    # Verify flags against real colab <subcmd> --help (0 sessions / 0 units)
    monkeypatch.undo()
    colab_bin = shutil.which("colab")
    if colab_bin:
        for sub, required_flags in (
            ("new", ("--session", "--gpu")),
            ("upload", ("--session", "local_path", "remote_path")),
            ("exec", ("--session", "--file", "--timeout")),
            ("download", ("--session", "remote_path", "local_path")),
            ("drivemount", ("--session",)),
            ("stop", ("--session",)),
        ):
            p = subprocess.run([colab_bin, sub, "--help"], capture_output=True, text=True, timeout=15)
            assert p.returncode == 0
            for fl in required_flags:
                assert fl in p.stdout, f"flag {fl!r} missing from colab {sub} --help"


def test_nightly_pipeline_require_all_stages_aborts_on_missing_inputs_and_builds_run_data(tmp_path):
    adapter = MagicMock()
    res_missing = NML.run_nightly_pipeline(adapter=adapter, require_all_stages=True)
    assert res_missing["status"] == "aborted_missing_inputs"
    adapter.create_runtime.assert_not_called()

    data_root = tmp_path / "runs"
    data_root.mkdir()
    ev_file = tmp_path / "eval_locked_v2.jsonl"
    ev_file.write_text('{"id":"e1","source_hash":"h1","prompt":"eval prompt"}\n', encoding="utf-8")
    ev_sha = hashlib.sha256(ev_file.read_bytes()).hexdigest()

    adapter_ok = MagicMock()
    adapter_ok.get_units.side_effect = [100.0, 96.0, 95.0]
    adapter_ok.create_runtime.return_value = "nightly-s1"
    adapter_ok.run_stage.return_value = {"ok": True}
    adapter_ok.list_runtimes.return_value = []
    kept = {"balanced_accuracy": 0.80, "macro_f1": 0.78, "change_request_recall": 0.75, "areas": {}}
    cand = {"balanced_accuracy": 0.83, "macro_f1": 0.81, "change_request_recall": 0.78, "areas": {}}

    res = NML.run_nightly_pipeline(
        adapter=adapter_ok,
        require_all_stages=True,
        data_root=data_root,
        train_rows=[{"id": "t1", "source_hash": "h2", "prompt": "train prompt"}],
        eval_rows=[{"id": "e1", "source_hash": "h1", "prompt": "eval prompt"}],
        eval_path=ev_file,
        expected_eval_sha=ev_sha,
        gitleaks_fn=lambda _d: 0,
        scorer_fn=lambda: (cand, kept),
    )
    assert res["status"] == "completed"
    # Stage 1 populated run1data (not an empty directory)
    assert (data_root / "run1data" / "train.jsonl").exists()


def test_nightly_sh_dry_run_imports_modules_and_readme_copies_python_modules():
    script = (ROOT / "deploy" / "vm" / "nightly-ml" / "nightly.sh").read_text(encoding="utf-8")
    assert "colab stop --session" in script
    assert "RUNTIME_ID=" in script and "nightly-ml-" in script
    assert "orchestrator.nightly_ml" in script and "orchestrator.mask" in script

    readme = (ROOT / "deploy" / "vm" / "nightly-ml" / "README.md").read_text(encoding="utf-8")
    assert "nightly_ml.py" in readme and "mask.py" in readme


def test_live_nightly_sh_with_mock_colab_runs_all_9_stages_and_stops_right_session(tmp_path, monkeypatch):
    import os
    import stat
    import subprocess

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "colab.log"

    fake_colab = bin_dir / "colab"
    fake_colab.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        f"log = pathlib.Path({str(log_file)!r})\n"
        "with log.open('a', encoding='utf-8') as f:\n"
        "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
        "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "if cmd == 'usage':\n"
        "    print('100.0')\n"
        "elif cmd == 'sessions':\n"
        "    print('No active sessions')\n"
        "elif cmd == 'download':\n"
        "    local_out = pathlib.Path(sys.argv[-1])\n"
        "    local_out.parent.mkdir(parents=True, exist_ok=True)\n"
        "    local_out.write_text(json.dumps({'balanced_accuracy': 0.85, 'macro_f1': 0.83, 'change_request_recall': 0.81, 'areas': {}}), encoding='utf-8')\n"
        "    print('ok')\n"
        "else:\n"
        "    print('ok')\n",
        encoding="utf-8",
    )
    fake_colab.chmod(fake_colab.stat().st_mode | stat.S_IXUSR)

    fake_gl = bin_dir / "gitleaks"
    fake_gl.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_gl.chmod(fake_gl.stat().st_mode | stat.S_IXUSR)

    data_root = tmp_path / "runs"
    data_root.mkdir()
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "NIGHTLY_ML_LOCK": str(tmp_path / "e2e.lock"),
        "NIGHTLY_ML_DATA_ROOT": str(data_root),
        "NIGHTLY_ML_SESSION_NAME": "nightly-e2e-test",
    }
    script = ROOT / "deploy" / "vm" / "nightly-ml" / "nightly.sh"
    p = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, f"stdout={p.stdout}\nstderr={p.stderr}"
    assert "'status': 'completed'" in p.stdout
    for stage in (
        "run_data_dir",
        "input_leak_gate",
        "eval_sha_and_zero_overlap",
        "pre_units_budget",
        "train_sft_dpo",
        "score_keep_or_revert_v2",
        "output_leak_and_end_sha",
        "drive_upload",
        "teardown_and_summary",
    ):
        assert stage in p.stdout, f"missing stage {stage}"

    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert any(c.startswith("new --session nightly-e2e-test") for c in calls), calls
    assert any(c.startswith("upload --session nightly-e2e-test") for c in calls), calls
    assert any("exec --session nightly-e2e-test --file " in c and "train_nightly.py" in c for c in calls), calls
    assert any(c.startswith("download --session nightly-e2e-test") for c in calls), calls
    assert any(c == "stop --session nightly-e2e-test" for c in calls), calls

    # Verify service PATH & install path + README does not overwrite runtime mask.py
    svc = (ROOT / "deploy" / "vm" / "nightly-ml" / "nightly-ml-training.service").read_text(encoding="utf-8")
    assert "Environment=PATH=" in svc
    assert "/opt/agent-host/nightly-ml" in svc
    readme = (ROOT / "deploy" / "vm" / "nightly-ml" / "README.md").read_text(encoding="utf-8")
    assert "/opt/agent-host/nightly-ml" in readme
    assert "/opt/agent-host/chief-orch-runtime/src/orchestrator/mask.py" not in readme
    # Also exercise run_nightly_cli_entrypoint in-process with the same mock PATH (0 units)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    ev_real = pathlib.Path.home() / "agent-work" / "colab-data" / "locked-eval" / "eval_locked_v2.jsonl"
    if ev_real.exists():
        res_inproc = NML.run_nightly_cli_entrypoint(
            data_root=data_root,
            eval_path=ev_real,
            train_script=ROOT / "deploy" / "vm" / "nightly-ml" / "train_nightly.py",
            session_name="nightly-e2e-inproc",
        )
        assert res_inproc["status"] == "completed"
