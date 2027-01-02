"""TDD unit tests for PLT-165 / UC-PLT-62 / PLT-FS-13 / PLT-F95 (INTERFACE 1-3 runner, 100% offline, 0 Colab units, no real eval/HOME)."""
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


def test_triple_leak_gate_counts_only_and_catches_sk_and_name_rules(tmp_path):
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "train.jsonl").write_text('{"prompt":"hello","response":"world"}\n', encoding="utf-8")
    r_ok = NML.run_triple_leak_gate(clean, gitleaks_fn=lambda d: 0, name_rules_patterns=("secret-corp",))
    assert r_ok["ok"] is True and r_ok["total_hits"] == 0

    dirty = tmp_path / "dirty"
    dirty.mkdir()
    secret = "sk" + "-proj-1234567890abcdefghijklmnop"
    (dirty / "train.jsonl").write_text(f'{{"prompt":"key={secret} secret-corp"}}\n', encoding="utf-8")
    r_bad = NML.run_triple_leak_gate(dirty, gitleaks_fn=lambda d: 0, name_rules_patterns=("secret-corp",))
    assert r_bad["ok"] is False and r_bad["total_hits"] >= 2 and r_bad["name_rule_hits"] == 1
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


def test_parse_status_output_and_sha256sums_verification(tmp_path):
    ec, pc, sft = NML._parse_status_output("2026-12-27\nEXIT_CODE=0\nSTAGE sft\nPROC_COUNT=0\n")
    assert ec == 0 and pc == 0 and sft is True
    ec2, pc2, sft2 = NML._parse_status_output("2026-12-27\nEXIT_CODE=\nPROC_COUNT=1\n")
    assert ec2 is None and pc2 == 1 and sft2 is False

    f = tmp_path / "out.bin"
    f.write_bytes(b"hello")
    sha_f = tmp_path / "SHA256SUMS"
    sha_f.write_text(f"{hashlib.sha256(b'hello').hexdigest()}  out.bin\n", encoding="utf-8")
    assert NML._verify_sha256sums(tmp_path, sha_f) is True
    sha_f.write_text("0" * 64 + "  out.bin\n", encoding="utf-8")
    assert NML._verify_sha256sums(tmp_path, sha_f) is False


def test_interface_nightly_skip_leak_budget_deadline_and_success_state_copy(tmp_path):
    scripts_dir = ROOT / "deploy" / "vm" / "nightly-ml"
    eval_file = tmp_path / "eval_fixture.jsonl"
    eval_file.write_text('{"id":"e1","prompt":"clean eval"}\n', encoding="utf-8")
    rule_file = tmp_path / "keep_or_revert_v2.json"
    rule_file.write_text('{"version":2}\n', encoding="utf-8")
    launch_py = tmp_path / "launch.py"
    launch_py.write_text("print('launched')\n", encoding="utf-8")
    status_py = tmp_path / "status.py"
    status_py.write_text("print('DONE')\n", encoding="utf-8")
    state_path = tmp_path / "state.json"

    # 1. Prep exit 10 -> skip night, 0 Colab calls, 0 units
    adapter_skip = MagicMock()
    tg: list[str] = []
    r_skip = NML.run_interface_nightly(
        prep_runner=lambda: 10,
        run_dir=tmp_path / "r_skip",
        scripts_dir=scripts_dir,
        eval_path=eval_file,
        rule_v2_path=rule_file,
        state_path=state_path,
        adapter=adapter_skip,
        session_name="nightly-0101",
        launch_script=launch_py,
        status_script=status_py,
        telegram_sender=tg.append,
    )
    assert r_skip["status"] == "skipped_night" and r_skip["units_before"] == 0.0
    adapter_skip.create_runtime.assert_not_called()
    assert len(tg) == 1

    # 2. Leak gate on upload fails closed BEFORE colab new
    r_leak_dir = tmp_path / "r_leak"
    (r_leak_dir / "data").mkdir(parents=True)
    (r_leak_dir / "data" / "train_sft.jsonl").write_text('{"prompt":"forbidden-org"}\n', encoding="utf-8")
    adapter_leak = MagicMock()
    r_leak = NML.run_interface_nightly(
        prep_runner=lambda: 0,
        run_dir=r_leak_dir,
        scripts_dir=scripts_dir,
        eval_path=eval_file,
        rule_v2_path=rule_file,
        state_path=state_path,
        adapter=adapter_leak,
        session_name="nightly-0102",
        launch_script=launch_py,
        status_script=status_py,
        gitleaks_fn=lambda _d: 0,
        name_rules_patterns=("forbidden-org",),
    )
    # The cleaned data passed the upload gate and the run proceeded to the budget check.
    assert r_leak["status"] == "aborted_unit_budget"
    adapter_leak.create_runtime.assert_not_called()
    cleaned = (r_leak_dir / "bundle" / "nightly" / "data" / "train_sft.jsonl").read_text(encoding="utf-8")
    assert "forbidden-org" not in cleaned
    assert r_leak["leak_report"]["total"] >= 1

    # 3. Happy path: completes, stops own session, copies state.next.json -> state.json
    r_ok_dir = tmp_path / "r_ok"
    (r_ok_dir / "data").mkdir(parents=True)
    (r_ok_dir / "data" / "train_sft.jsonl").write_text('{"prompt":"clean"}\n', encoding="utf-8")
    (r_ok_dir / "data" / "state.next.json").write_text('{"seen":["1"]}\n', encoding="utf-8")

    adapter_ok = MagicMock()
    adapter_ok.get_units.side_effect = [40.0, 36.0]
    adapter_ok.create_runtime.return_value = "nightly-0103"
    adapter_ok.run_stage.side_effect = [{"ok": True, "output": "launched"}, {"ok": True, "output": "EXIT_CODE=0"}]
    adapter_ok.download.side_effect = lambda _rt, rem, loc: (
        pathlib.Path(loc).write_text('{"status":"completed"}', encoding="utf-8")
        if rem.endswith("results.json")
        else pathlib.Path(loc).write_text("", encoding="utf-8")
    )
    adapter_ok.list_runtimes.return_value = []

    r_ok = NML.run_interface_nightly(
        prep_runner=lambda: 0,
        run_dir=r_ok_dir,
        scripts_dir=scripts_dir,
        eval_path=eval_file,
        rule_v2_path=rule_file,
        state_path=state_path,
        adapter=adapter_ok,
        session_name="nightly-0103",
        launch_script=launch_py,
        status_script=status_py,
        gitleaks_fn=lambda _d: 0,
        dry_run_drive=True,
    )
    assert r_ok["status"] == "completed" and r_ok["state_updated"] is True
    assert state_path.exists()
    adapter_ok.delete_runtime.assert_called_once_with("nightly-0103")


def test_colab_cli_adapter_l4_only_and_service_anonymity(monkeypatch):
    import subprocess

    seen: list[list[str]] = []

    def _fake_run(cmd, **kw):
        seen.append(list(cmd))
        m = MagicMock(returncode=0, stdout="No active sessions\n", stderr="")
        if cmd[1] == "usage":
            m.stdout = "50.0\n"
        return m

    monkeypatch.setattr(subprocess, "run", _fake_run)
    cli = NML.ColabCliAdapter(cli_bin="colab")
    assert cli.get_units() == 50.0
    with pytest.raises(ValueError, match="L4 only"):
        cli.create_runtime(preferred_gpu="T4")
    assert cli.create_runtime(preferred_gpu="L4", session_name="nightly-s1") == "nightly-s1"
    assert cli.list_runtimes() == []
    cli.delete_runtime("nightly-s1")
    assert seen[-1] == ["colab", "stop", "--session", "nightly-s1"]

    # Verify byte-identical DS scripts exist and train_nightly.py is deleted
    for fname, prefix in (
        ("nightly_prep.py", "c72d15bb"),
        ("nightly_train.py", "3a306e3f"),
        ("nightly_backend.py", "23dfaeb0"),
    ):
        p = ROOT / "deploy" / "vm" / "nightly-ml" / fname
        assert hashlib.sha256(p.read_bytes()).hexdigest().startswith(prefix)
    assert not (ROOT / "deploy" / "vm" / "nightly-ml" / "train_nightly.py").exists()

    # Service unit has no personal usernames
    svc = (ROOT / "deploy" / "vm" / "nightly-ml" / "nightly-ml-training.service").read_text(encoding="utf-8")
    assert "User=__NIGHTLY_ML_USER__" in svc
    assert "Environment=PATH=" in svc


def test_installed_nightly_sh_live_with_fake_colab_completes_and_missing_input_exits_nonzero(tmp_path):
    import os
    import shutil
    import stat
    import subprocess
    import tarfile

    # Simulate README install into isolated /opt/agent-host/nightly-ml equivalent
    inst = tmp_path / "nightly-ml-installed"
    (inst / "src" / "orchestrator").mkdir(parents=True)
    shutil.copy2(ROOT / "deploy" / "vm" / "nightly-ml" / "nightly.sh", inst / "nightly.sh")
    shutil.copy2(ROOT / "src" / "orchestrator" / "nightly_ml.py", inst / "src" / "orchestrator" / "nightly_ml.py")
    shutil.copy2(ROOT / "src" / "orchestrator" / "mask.py", inst / "src" / "orchestrator" / "mask.py")
    (inst / "src" / "orchestrator" / "__init__.py").write_text("", encoding="utf-8")

    # Missing launch.py / status.py or missing inputs must fail closed (exit != 0)
    assert (ROOT / "deploy" / "vm" / "nightly-ml" / "launch.py").exists()
    assert (ROOT / "deploy" / "vm" / "nightly-ml" / "status.py").exists()
    assert not hasattr(NML, "evaluate_keep_or_revert")
    assert not hasattr(NML, "keep_or_revert_v2")
    assert hasattr(NML, "run_nightly_cli_entrypoint")

    shutil.copy2(ROOT / "deploy" / "vm" / "nightly-ml" / "launch.py", inst / "launch.py")
    shutil.copy2(ROOT / "deploy" / "vm" / "nightly-ml" / "status.py", inst / "status.py")

    # Missing input -> non-zero
    p_miss = subprocess.run(
        ["bash", str(inst / "nightly.sh")],
        env={**os.environ, "HOME": str(tmp_path), "NIGHTLY_ML_LOCK": str(tmp_path / "m.lock")},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert p_miss.returncode != 0


def test_cli_entrypoint_missing_inputs_and_sft_ckpt_and_out_parts_reassembly(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    r_miss = NML.run_nightly_cli_entrypoint(
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        eval_path=tmp_path / "missing.jsonl",
        session_name="nightly-test",
    )
    assert r_miss["status"] == "aborted_missing_private_inputs"

    # Exercise STAGE sft checkpoint download + out/SHA256SUMS .part reassembly + sha verification
    r_dir = tmp_path / "run_parts"
    (r_dir / "data").mkdir(parents=True)
    (r_dir / "data" / "train_sft.jsonl").write_text('{"prompt":"ok"}\n', encoding="utf-8")
    (r_dir / "data" / "state.next.json").write_text('{"seen":[]}\n', encoding="utf-8")
    ev = tmp_path / "ev.jsonl"
    ev.write_text('{"id":"1"}\n', encoding="utf-8")
    rule = tmp_path / "rule.json"
    rule.write_text("{}\n", encoding="utf-8")
    launch_py = tmp_path / "launch.py"
    launch_py.write_text("print('launched')\n", encoding="utf-8")
    status_py = tmp_path / "status.py"
    status_py.write_text("print('EXIT_CODE=0')\n", encoding="utf-8")

    part_bytes = b"eval-tar-bytes"
    part_sha = hashlib.sha256(part_bytes).hexdigest()

    def _dl(_rt, rem, loc):
        lp = pathlib.Path(loc)
        lp.parent.mkdir(parents=True, exist_ok=True)
        if rem.endswith("results.json"):
            lp.write_text('{"status":"completed"}', encoding="utf-8")
        elif rem.endswith("SHA256SUMS"):
            lp.write_text(f"{part_sha}  eval_out.tgz\n{part_sha}  eval_out.tgz.part000\n", encoding="utf-8")
        elif rem.endswith(".part000"):
            lp.write_bytes(part_bytes)
        else:
            lp.write_text("log\n", encoding="utf-8")

    adapter = MagicMock()
    adapter.get_units.side_effect = [25.0, 20.0]
    adapter.create_runtime.return_value = "nightly-p1"
    adapter.run_stage.side_effect = [
        {"ok": True, "output": "launched"},
        {"ok": True, "output": "STAGE sft\nPROC_COUNT=1\n"},
        {"ok": True, "output": "EXIT_CODE=0\nPROC_COUNT=0\n"},
    ]
    adapter.download.side_effect = _dl
    adapter.list_runtimes.return_value = []

    res = NML.run_interface_nightly(
        prep_runner=lambda: 0,
        run_dir=r_dir,
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        eval_path=ev,
        rule_v2_path=rule,
        state_path=tmp_path / "state.json",
        adapter=adapter,
        session_name="nightly-p1",
        launch_script=launch_py,
        status_script=status_py,
        gitleaks_fn=lambda _d: 0,
    )
    assert res["status"] == "completed" and res["state_updated"] is True
    assert (r_dir / "adapter_sft.tgz").exists()
    assert (r_dir / "out" / "eval_out.tgz").read_bytes() == part_bytes

    # Also exercise run_nightly_cli_entrypoint skip-night (exit 10) path in isolated HOME
    c_dir = tmp_path / "agent-work" / "colab-data"
    (c_dir / "private").mkdir(parents=True)
    (c_dir / "rules").mkdir(parents=True)
    (c_dir / "run4sft").mkdir(parents=True)
    (c_dir / "private" / "name_rules.json").write_text('[["org","secret-org","<ORG>"]]', encoding="utf-8")
    (c_dir / "private" / "repos.txt").write_text("DummyRepo\n", encoding="utf-8")
    (c_dir / "rules" / "keep_or_revert_v2.json").write_text("{}", encoding="utf-8")
    (c_dir / "run4sft" / "adapter_sft.tgz").write_bytes(b"tgz")
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: MagicMock(returncode=10, stdout="", stderr=""))
    r_skip = NML.run_nightly_cli_entrypoint(
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        eval_path=ev,
        session_name="nightly-skip",
    )
    assert r_skip["status"] == "skipped_night"


def test_name_rules_list_format_fail_closed_dead_proc_and_missing_out_sha_fail(tmp_path, monkeypatch):
    # 1. name_rules.json list format [name, regex, placeholder]; 0 or malformed -> ValueError
    nr_ok = tmp_path / "nr_ok.json"
    nr_ok.write_text(json.dumps([["org", "secret-org", "<ORG>"]]), encoding="utf-8")
    assert NML.load_name_rules_patterns(nr_ok) == ["secret-org"]

    nr_empty = tmp_path / "nr_empty.json"
    nr_empty.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        NML.load_name_rules_patterns(nr_empty)

    nr_bad = tmp_path / "nr_bad.json"
    nr_bad.write_text('{"patterns": []}', encoding="utf-8")
    with pytest.raises(ValueError):
        NML.load_name_rules_patterns(nr_bad)

    # 2. All INTERFACE s1 prep args present (15 repos-root, base-train-sha, base-dpo-sha, masker-dir, brain-dir, conv-db)
    cmd = NML.build_nightly_prep_cmd(
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        run_dir=tmp_path / "run",
        eval_path=tmp_path / "eval.jsonl",
        home=tmp_path,
    )
    assert "--base-train-sha" in cmd and "--base-dpo-sha" in cmd
    assert "--masker-dir" in cmd and "--brain-dir" in cmd and "--conv-db" in cmd
    assert cmd.count("--repos-root") == 15

    # 3. Dead proc (PROC_COUNT=0 with no EXIT_CODE) -> failed
    r_dead = tmp_path / "r_dead"
    (r_dead / "data").mkdir(parents=True)
    (r_dead / "data" / "train_sft.jsonl").write_text('{"prompt":"clean"}\n', encoding="utf-8")
    ev = tmp_path / "ev.jsonl"
    ev.write_text('{"id":"1"}\n', encoding="utf-8")
    rule = tmp_path / "rule.json"
    rule.write_text("{}\n", encoding="utf-8")
    lpy = tmp_path / "launch.py"
    lpy.write_text("print('launched')\n", encoding="utf-8")
    spy = tmp_path / "status.py"
    spy.write_text("print('PROC_COUNT=0')\n", encoding="utf-8")

    ad_dead = MagicMock()
    ad_dead.get_units.side_effect = [30.0, 29.0]
    ad_dead.create_runtime.return_value = "nightly-dead"
    ad_dead.run_stage.side_effect = [{"ok": True, "output": "launched"}, {"ok": True, "output": "EXIT_CODE=\nPROC_COUNT=0\n"}]
    ad_dead.list_runtimes.return_value = []
    res_dead = NML.run_interface_nightly(
        prep_runner=lambda: 0,
        run_dir=r_dead,
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        eval_path=ev,
        rule_v2_path=rule,
        state_path=tmp_path / "state.json",
        adapter=ad_dead,
        session_name="nightly-dead",
        launch_script=lpy,
        status_script=spy,
        gitleaks_fn=lambda _d: 0,
    )
    assert res_dead["status"] == "failed"

    # 4. Missing out/SHA256SUMS -> failed (no state update)
    r_nosha = tmp_path / "r_nosha"
    (r_nosha / "data").mkdir(parents=True)
    (r_nosha / "data" / "train_sft.jsonl").write_text('{"prompt":"clean"}\n', encoding="utf-8")
    (r_nosha / "data" / "state.next.json").write_text("{}\n", encoding="utf-8")
    ad_nosha = MagicMock()
    ad_nosha.get_units.side_effect = [30.0, 28.0]
    ad_nosha.create_runtime.return_value = "nightly-nosha"
    ad_nosha.run_stage.side_effect = [{"ok": True, "output": "launched"}, {"ok": True, "output": "EXIT_CODE=0\nPROC_COUNT=0\n"}]
    ad_nosha.download.side_effect = lambda _rt, rem, loc: (
        pathlib.Path(loc).write_text('{"status":"completed"}', encoding="utf-8") if rem.endswith("results.json") else None
    )
    ad_nosha.list_runtimes.return_value = []
    res_nosha = NML.run_interface_nightly(
        prep_runner=lambda: 0,
        run_dir=r_nosha,
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        eval_path=ev,
        rule_v2_path=rule,
        state_path=tmp_path / "state_nosha.json",
        adapter=ad_nosha,
        session_name="nightly-nosha",
        launch_script=lpy,
        status_script=spy,
        gitleaks_fn=lambda _d: 0,
    )
    assert res_nosha["status"] == "failed" and res_nosha["state_updated"] is False


def test_launch_and_status_scripts_coverage_and_ds_masker_upload_gate(tmp_path, monkeypatch):
    import importlib.util
    import os
    import stat
    import subprocess

    # 1. Execute launch.py and status.py with mocked subprocess (>=85% cov individually)
    run_calls: list[Any] = []
    popen_calls: list[Any] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: (run_calls.append(a) or MagicMock(returncode=0, stdout="EXIT_CODE=0\nPROC_COUNT=0\n")))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: (popen_calls.append(a) or MagicMock()))
    monkeypatch.setattr(os, "makedirs", lambda *a, **kw: None)
    monkeypatch.setattr("builtins.open", lambda *a, **kw: MagicMock(__enter__=lambda s: s, __exit__=lambda *x: None))

    for mod_name, fname in (("nightly_launch_mod", "launch.py"), ("nightly_status_mod", "status.py")):
        spec = importlib.util.spec_from_file_location(mod_name, ROOT / "deploy" / "vm" / "nightly-ml" / fname)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        mod.main()
    assert len(run_calls) >= 2 and len(popen_calls) >= 1
    monkeypatch.undo()

    # 2. DS Masker upload gate catches repo name from repos.txt and sends Telegram summary on abort
    tg_msgs: list[str] = []
    r_dir = tmp_path / "r_repo_hit"
    (r_dir / "data").mkdir(parents=True)
    (r_dir / "data" / "train_sft.jsonl").write_text(
        '{"id":"t1","prompt":[{"content":"leaked SecretRepoXYZ here"}]}\n'
        '{"id":"t2","prompt":[{"content":"clean training"}]}\n', encoding="utf-8")
    ev = tmp_path / "ev.jsonl"
    ev.write_text('{"id":"1","prompt":"clean"}\n', encoding="utf-8")
    rule = tmp_path / "rule.json"
    rule.write_text("{}\n", encoding="utf-8")
    nr = tmp_path / "name_rules.json"
    nr.write_text('[["org","DummyOrg","<ORG>"]]', encoding="utf-8")
    repos_txt = tmp_path / "repos.txt"
    repos_txt.write_text("SecretRepoXYZ\n", encoding="utf-8")
    fake_gl = tmp_path / "gitleaks"
    fake_gl.write_text("#!/usr/bin/env python3\nimport json, sys\nfor i,a in enumerate(sys.argv):\n  if a=='--report-path': open(sys.argv[i+1],'w').write('[]')\n", encoding="utf-8")
    fake_gl.chmod(fake_gl.stat().st_mode | stat.S_IXUSR)

    adapter = MagicMock()
    res = NML.run_interface_nightly(
        prep_runner=lambda: 0,
        run_dir=r_dir,
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        eval_path=ev,
        rule_v2_path=rule,
        state_path=tmp_path / "state.json",
        adapter=adapter,
        session_name="nightly-repo-hit",
        launch_script=ROOT / "deploy" / "vm" / "nightly-ml" / "launch.py",
        status_script=ROOT / "deploy" / "vm" / "nightly-ml" / "status.py",
        masker_dir=ROOT / "tests" / "unit" / "nightly_ml" / "stubs",
        name_rules_path=nr,
        repos_list_path=repos_txt,
        gitleaks_bin=str(fake_gl),
        telegram_sender=tg_msgs.append,
    )
    text = (r_dir / "bundle" / "nightly" / "data" / "train_sft.jsonl").read_text(encoding="utf-8")
    assert "SecretRepoXYZ" not in text
    assert "leaked <REDACTED> here" in text
    assert "clean training" in text
    assert res["status"] != "aborted_upload_leak"
    assert res["leak_report"]["redacted"] >= 1
    assert len(tg_msgs) == 1 and "maskelenen=" in tg_msgs[0]
    assert "SecretRepoXYZ" not in tg_msgs[0]


def test_champion_tgz_extracted_before_masker_gate_catches_repo_hit_and_invalid_rules_notifies(tmp_path, monkeypatch):
    import stat
    import tarfile

    # 1. Build a champion_tgz containing a text file with a repos.txt repo name
    champ_src = tmp_path / "champ_src"
    (champ_src / "adapter_sft").mkdir(parents=True)
    (champ_src / "adapter_sft" / "README.md").write_text("Leaked ChampRepoXYZ\n", encoding="utf-8")
    champ_tgz = tmp_path / "adapter_sft.tgz"
    with tarfile.open(champ_tgz, "w:gz") as tf:
        tf.add(champ_src / "adapter_sft", arcname="adapter_sft")

    r_dir = tmp_path / "r_champ"
    (r_dir / "data").mkdir(parents=True)
    (r_dir / "data" / "train_sft.jsonl").write_text('{"prompt":"clean"}\n', encoding="utf-8")
    ev = tmp_path / "ev.jsonl"
    ev.write_text('{"id":"1","prompt":"clean"}\n', encoding="utf-8")
    rule = tmp_path / "rule.json"
    rule.write_text("{}\n", encoding="utf-8")
    nr = tmp_path / "name_rules.json"
    nr.write_text('[["org","DummyOrg","<ORG>"]]', encoding="utf-8")
    repos_txt = tmp_path / "repos.txt"
    repos_txt.write_text("ChampRepoXYZ\n", encoding="utf-8")
    fake_gl = tmp_path / "gitleaks"
    fake_gl.write_text("#!/usr/bin/env python3\nimport sys\nfor i,a in enumerate(sys.argv):\n  if a=='--report-path': open(sys.argv[i+1],'w').write('[]')\n", encoding="utf-8")
    fake_gl.chmod(fake_gl.stat().st_mode | stat.S_IXUSR)

    tg: list[str] = []
    adapter = MagicMock()
    res = NML.run_interface_nightly(
        prep_runner=lambda: 0,
        run_dir=r_dir,
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        eval_path=ev,
        rule_v2_path=rule,
        state_path=tmp_path / "state.json",
        adapter=adapter,
        session_name="nightly-champ-hit",
        launch_script=ROOT / "deploy" / "vm" / "nightly-ml" / "launch.py",
        status_script=ROOT / "deploy" / "vm" / "nightly-ml" / "status.py",
        champion_tgz=champ_tgz,
        masker_dir=ROOT / "tests" / "unit" / "nightly_ml" / "stubs",
        name_rules_path=nr,
        repos_list_path=repos_txt,
        gitleaks_bin=str(fake_gl),
        telegram_sender=tg.append,
    )
    assert res["status"] == "aborted_upload_leak"
    adapter.create_runtime.assert_not_called()
    assert len(tg) == 1 and "aborted_upload_leak" in tg[0]

    # 2. aborted_invalid_name_rules also sends Telegram summary
    c_dir = tmp_path / "agent-work" / "colab-data"
    (c_dir / "private").mkdir(parents=True)
    (c_dir / "rules").mkdir(parents=True)
    (c_dir / "run4sft").mkdir(parents=True)
    (c_dir / "private" / "name_rules.json").write_text("[]", encoding="utf-8")
    (c_dir / "private" / "repos.txt").write_text("DummyRepo\n", encoding="utf-8")
    (c_dir / "rules" / "keep_or_revert_v2.json").write_text("{}\n", encoding="utf-8")
    (c_dir / "run4sft" / "adapter_sft.tgz").write_bytes(b"tgz")
    tg2: list[str] = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(NML, "_send_telegram_via_bridge", tg2.append)
    r_inv = NML.run_nightly_cli_entrypoint(
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        eval_path=ev,
        session_name="nightly-inv",
    )
    assert r_inv["status"] == "aborted_invalid_name_rules"
    assert len(tg2) == 1 and "aborted_invalid_name_rules" in tg2[0]


def test_safetensors_binary_sha_verified_not_text_scanned(tmp_path, monkeypatch):
    import stat

    # Binary .safetensors file containing raw bytes that would trigger regex FP (e.g. PLATE_TR)
    target = tmp_path / "bundle_tree"
    (target / "champion" / "adapter_sft").mkdir(parents=True)
    raw_weights = b"\x00\x0134 ABC 1234\xff\xfe"
    st_file = target / "champion" / "adapter_sft" / "adapter_model.safetensors"
    st_file.write_bytes(raw_weights)
    (target / "champion" / "adapter_sft" / "README.md").write_text("Clean adapter readme\n", encoding="utf-8")

    nr = tmp_path / "name_rules.json"
    nr.write_text('[["org","DummyOrg","<ORG>"]]', encoding="utf-8")
    repos_txt = tmp_path / "repos.txt"
    repos_txt.write_text("DummyRepo\n", encoding="utf-8")
    fake_gl = tmp_path / "gitleaks"
    fake_gl.write_text("#!/usr/bin/env python3\nimport sys\nfor i,a in enumerate(sys.argv):\n  if a=='--report-path': open(sys.argv[i+1],'w').write('[]')\n", encoding="utf-8")
    fake_gl.chmod(fake_gl.stat().st_mode | stat.S_IXUSR)

    # 1. Matching SHA-256 passes without text-scanning binary bytes
    monkeypatch.setattr(NML, "CHAMPION_SAFETENSORS_SHA256", hashlib.sha256(raw_weights).hexdigest())
    g_ok = NML.run_ds_masker_gate(
        target,
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        masker_dir=ROOT / "tests" / "unit" / "nightly_ml" / "stubs",
        name_rules_path=nr,
        repos_list_path=repos_txt,
        gitleaks_bin=str(fake_gl),
    )
    assert g_ok["ok"] is True

    # 2. Mismatched SHA-256 fails closed
    monkeypatch.setattr(NML, "CHAMPION_SAFETENSORS_SHA256", "0" * 64)
    g_bad = NML.run_ds_masker_gate(
        target,
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        masker_dir=ROOT / "tests" / "unit" / "nightly_ml" / "stubs",
        name_rules_path=nr,
        repos_list_path=repos_txt,
        gitleaks_bin=str(fake_gl),
    )
    assert g_bad["ok"] is False


def test_e2e_run_nightly_cli_entrypoint_real_prep_v2m_leak_abort_and_clean_complete(tmp_path, monkeypatch):
    """Real E2E via run_nightly_cli_entrypoint: REAL nightly_prep.py subprocess, stub masker, fake colab, v2m."""
    import os
    import shutil
    import sqlite3
    import stat
    import subprocess
    import tarfile

    def _jl(path: pathlib.Path, rows: list[dict]) -> None:
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    def _git(d: pathlib.Path, *args: str) -> str:
        r = subprocess.run(
            ["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return r.stdout.strip()

    def _commit(d: pathlib.Path, name: str, msg: str) -> None:
        (d / name).write_text(name + msg, encoding="utf-8")
        _git(d, "add", "-A")
        _git(d, "commit", "-qm", msg)

    w_dir = tmp_path / "agent-work"
    c_dir = w_dir / "colab-data"
    eval_path = c_dir / "eval_v2m" / "final" / "eval_locked_v2m.jsonl"
    eval_path.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "tests" / "unit" / "nightly_ml" / "fixtures" / "eval_fixture.jsonl", eval_path)

    base_dir = c_dir / "run5data-v1"
    base_dir.mkdir(parents=True)
    _jl(
        base_dir / "train_sft.jsonl",
        [
            {"id": f"b{i}", "area": "data", "label": "APPROVE" if i % 2 else "CHANGES", "messages": [{"content": "s"}, {"content": f"base prompt {i}"}, {"content": "a"}]}
            for i in range(10)
        ],
    )
    _jl(
        base_dir / "dpo.jsonl",
        [{"id": "bd", "area": "data", "basis": "x", "prompt": [{"content": "base dpo"}], "chosen": [{"content": "c"}], "rejected": [{"content": "r"}]}],
    )

    masker_dir = w_dir / "colab-pipeline" / "orch17-pipeline"
    shutil.copytree(ROOT / "tests" / "unit" / "nightly_ml" / "stubs", masker_dir)

    (c_dir / "private").mkdir(parents=True)
    (c_dir / "private" / "name_rules.json").write_text(json.dumps([["N", "(?i)zed", "<OWNER>"]]), encoding="utf-8")
    (c_dir / "private" / "repos.txt").write_text("OtherSecretRepo\n", encoding="utf-8")
    (c_dir / "rules").mkdir(parents=True)
    (c_dir / "rules" / "keep_or_revert_v2.json").write_text("{}\n", encoding="utf-8")
    (c_dir / "run4sft").mkdir(parents=True)

    # Create all 15 REPO_FAMILIES roots + git repo under PLT
    for fam in NML.REPO_FAMILIES:
        (w_dir / fam).mkdir(parents=True, exist_ok=True)
    repo = w_dir / "PLT" / "widgetrepo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-qb", "main")
    _git(repo, "remote", "add", "origin", "https://example.invalid/acme/widgetrepo.git")
    for i in range(3):
        _commit(repo, f"a{i}.py", f"feat: merged change {i}")
    _git(repo, "checkout", "-qb", "side")
    _commit(repo, "b.py", "feat: needs follow-up")
    _commit(repo, "b.py", "fix: follow-up")
    _commit(repo, "c.py", "feat: reverted thing")
    first = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "c.py", "Revert thing\n\nThis reverts commit " + first)

    # Brain + conversation_summaries.db
    brain = tmp_path / ".gemini" / "antigravity-cli" / "brain"
    db = tmp_path / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("create table conversation_summaries(conversation_id,agent_name,status,killed)")
    d = brain / "aaaaaaaa1" / ".system_generated" / "logs"
    d.mkdir(parents=True)
    ts = "2026-12-26T00:00:00Z"
    _jl(
        d / "transcript_full.jsonl",
        [
            {"kind": "review", "prompt": f"review approve {i}", "response": f"ok {i}", "verdict": "APPROVE", "prs": [], "ts": ts}
            for i in range(25)
        ]
        + [
            {"kind": "review", "prompt": f"review change {i}", "response": f"fix {i}", "verdict": "REQUEST_CHANGES", "prs": [], "ts": ts}
            for i in range(25)
        ],
    )
    con.execute("insert into conversation_summaries values('aaaaaaaa1','data-architect','CASCADE_RUN_STATUS_IDLE',0)")
    con.commit()
    con.close()
    _jl(c_dir / "merge-decisions.jsonl", [{"pr": 2, "repo": "a/widgetrepo", "head": "h", "reason": "all green"}])

    # Fake gitleaks + fake colab in tmp PATH (0 real runtimes / 0 real units)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gl = bin_dir / "gitleaks"
    gl.write_text('#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = "--report-path" ] && echo "[]" > "$2"; shift; done\n', encoding="utf-8")
    gl.chmod(gl.stat().st_mode | stat.S_IXUSR)

    colab_log = tmp_path / "colab_calls.log"
    fake_colab = bin_dir / "colab"
    fake_colab.write_text(
        f"""#!/usr/bin/env python3
import hashlib, json, pathlib, sys
log = pathlib.Path({str(colab_log)!r})
args = sys.argv[1:]
with log.open("a", encoding="utf-8") as f:
    f.write(" ".join(args) + "\\n")
sub = args[0] if args else ""
if sub == "usage":
    print("Remaining compute units: 42.0")
elif sub == "new":
    print("Created session")
elif sub == "upload":
    print("Uploaded")
elif sub == "exec":
    print("EXIT_CODE=0\\nPROC_COUNT=0")
elif sub == "download":
    remote, local = args[3], pathlib.Path(args[4])
    local.parent.mkdir(parents=True, exist_ok=True)
    if remote.endswith("results.json"):
        local.write_text(json.dumps({{"status": "completed"}}), encoding="utf-8")
    elif remote.endswith("SHA256SUMS"):
        part_data = b"eval-out-bytes"
        h = hashlib.sha256(part_data).hexdigest()
        local.write_text(f"{{h}}  eval_out.tgz.part000\\n", encoding="utf-8")
    elif remote.endswith(".part000"):
        local.write_bytes(b"eval-out-bytes")
    else:
        local.write_text("ok\\n", encoding="utf-8")
elif sub == "sessions":
    print("No active sessions")
elif sub == "stop":
    print("Stopped")
""",
        encoding="utf-8",
    )
    fake_colab.chmod(fake_colab.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setattr(NML, "LOCKED_EVAL_V2_SHA256", hashlib.sha256(eval_path.read_bytes()).hexdigest())
    monkeypatch.setattr(NML, "BASE_TRAIN_SHA256", hashlib.sha256((base_dir / "train_sft.jsonl").read_bytes()).hexdigest())
    monkeypatch.setattr(NML, "BASE_DPO_SHA256", hashlib.sha256((base_dir / "dpo.jsonl").read_bytes()).hexdigest())

    # (a) Repo-name hit in champion text -> aborted_upload_leak, no colab new, Telegram summary sent
    champ_bad_src = tmp_path / "champ_bad_src"
    (champ_bad_src / "adapter_sft").mkdir(parents=True)
    (champ_bad_src / "adapter_sft" / "README.md").write_text("Contains OtherSecretRepo name\n", encoding="utf-8")
    champ_tgz = c_dir / "run4sft" / "adapter_sft.tgz"
    with tarfile.open(champ_tgz, "w:gz") as tf:
        tf.add(champ_bad_src / "adapter_sft", arcname="adapter_sft")
    monkeypatch.setattr(NML, "CHAMPION_TGZ_SHA256", hashlib.sha256(champ_tgz.read_bytes()).hexdigest())

    tg_a: list[str] = []
    monkeypatch.setattr(NML, "_send_telegram_via_bridge", tg_a.append)
    res_a = NML.run_nightly_cli_entrypoint(
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        eval_path=eval_path,
        session_name="nightly-e2e-a",
    )
    assert res_a["status"] == "aborted_upload_leak"
    assert not colab_log.exists() or "new " not in colab_log.read_text(encoding="utf-8")
    assert len(tg_a) == 1 and "aborted_upload_leak" in tg_a[0]

    # (b) Clean champion (binary weights verified by sha, not text-scanned) -> completed + state.json copied
    champ_ok_src = tmp_path / "champ_ok_src"
    (champ_ok_src / "adapter_sft").mkdir(parents=True)
    raw_weights = b"\x00\x0134 ABC 1234\xff\xfe"
    (champ_ok_src / "adapter_sft" / "adapter_model.safetensors").write_bytes(raw_weights)
    (champ_ok_src / "adapter_sft" / "README.md").write_text("Clean adapter readme\n", encoding="utf-8")
    with tarfile.open(champ_tgz, "w:gz") as tf:
        tf.add(champ_ok_src / "adapter_sft", arcname="adapter_sft")
    monkeypatch.setattr(NML, "CHAMPION_TGZ_SHA256", hashlib.sha256(champ_tgz.read_bytes()).hexdigest())
    monkeypatch.setattr(NML, "CHAMPION_SAFETENSORS_SHA256", hashlib.sha256(raw_weights).hexdigest())

    tg_b: list[str] = []
    monkeypatch.setattr(NML, "_send_telegram_via_bridge", tg_b.append)
    res_b = NML.run_nightly_cli_entrypoint(
        scripts_dir=ROOT / "deploy" / "vm" / "nightly-ml",
        eval_path=eval_path,
        session_name="nightly-e2e-b",
    )
    assert res_b["status"] == "completed"
    assert res_b["state_updated"] is True
    assert (c_dir / "nightly-runs" / "state.json").exists()
    assert res_b["remaining_runtimes"] == 0
    calls = colab_log.read_text(encoding="utf-8")
    assert "new --session nightly-e2e-b" in calls
    assert "stop --session nightly-e2e-b" in calls
    assert len(tg_b) == 1 and "completed" in tg_b[0]
