"""Regression tests: every uploaded nightly file is clean, and exit cleanup stops only opened sessions."""
from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile

import pytest

from orchestrator import nightly_ml as NML

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "deploy" / "vm" / "nightly-ml"
SYNTHETIC_NAME = "SyntheticApprover"
SYNTHETIC_SECRET = "SYNTHETIC" + "_TEST_CREDENTIAL"


def _executable(path: pathlib.Path, body: str) -> pathlib.Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def bundle_env(tmp_path, monkeypatch):
    masker_dir = tmp_path / "masker"
    masker_dir.mkdir()
    (masker_dir / "mask.py").write_text(
        """import json, pathlib, sys

def mask_text(s):
    return s.replace("SYNTHETIC" + "_MASK_ME", "<MASKED>")

if __name__ == "__main__":
    if sys.argv[1] == "selftest":
        print(json.dumps({"result": "PASS"}))
    else:
        root = pathlib.Path(sys.argv[sys.argv.index("--in") + 1])
        count = sum(p.read_text(encoding="utf-8", errors="replace").count("SYNTHETIC" + "_MASK_ME")
                    for p in root.iterdir() if p.is_file())
        print(json.dumps({"regex_findings": count}))
""",
        encoding="utf-8",
    )
    monkeypatch.setitem(sys.modules, "mask", None)
    monkeypatch.delitem(sys.modules, "mask")
    monkeypatch.setattr(sys, "path", list(sys.path))

    gl = _executable(
        tmp_path / "fake-gitleaks",
        """#!/usr/bin/env python3
import json, pathlib, sys
root = pathlib.Path(sys.argv[2])
report = pathlib.Path(sys.argv[sys.argv.index("--report-path") + 1])
hits = [str(p.name) for p in root.rglob("*") if p.is_file()
        and "SYNTHETIC" + "_TEST_CREDENTIAL" in p.read_text(encoding="utf-8", errors="replace")]
report.write_text(json.dumps(hits))
""",
    )
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    rule = rules_dir / "keep_or_revert_v2.json"
    rule.write_text(
        json.dumps(
            {
                "version": 2,
                "notes": {"approved_by": "nested metadata stays unchanged"},
                "approved_by": SYNTHETIC_NAME + ", review decision",
                "thresholds": {"minimum_gain": 0.01},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    rule.chmod(0o444)

    names = tmp_path / "name_rules.json"
    names.write_text(json.dumps([["FIRSTNAME", "(?i)" + SYNTHETIC_NAME, "<OWNER>"]]), encoding="utf-8")
    repos = tmp_path / "repos.txt"
    repos.write_text("SyntheticPrivateRepo\n", encoding="utf-8")
    ev = tmp_path / "eval_locked_v2m.jsonl"
    ev.write_text('{"id":"e1","prompt":"clean eval"}\n', encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    (data / "train_sft.jsonl").write_text('{"id":"t1","prompt":"clean training"}\n', encoding="utf-8")
    (data / "dpo.jsonl").write_text('{"id":"d1","prompt":"clean preference"}\n', encoding="utf-8")
    (data / "counts.json").write_text('{"train":1}\n', encoding="utf-8")

    weights = b"\x00synthetic weights"
    monkeypatch.setattr(NML, "CHAMPION_SAFETENSORS_SHA256", hashlib.sha256(weights).hexdigest())
    champion = tmp_path / "champion.tgz"
    with tarfile.open(champion, "w:gz") as tf:
        for name, content in (
            ("adapter_sft/adapter_model.safetensors", weights),
            ("adapter_sft/adapter_config.json", b'{"rank": 4}'),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))

    bundle = tmp_path / "bundle"

    def build():
        return NML.build_upload_bundle(
            bundle_dir=bundle,
            data_dir=data,
            scripts_dir=SCRIPTS,
            eval_path=ev,
            rule_v2_path=rule,
            champion_tgz=champion,
            expected_champion_sha=hashlib.sha256(champion.read_bytes()).hexdigest(),
            masker_dir=masker_dir,
            name_rules_path=names,
            repos_list_path=repos,
            gitleaks_bin=str(gl),
        )

    def scan(directory):
        return NML.run_ds_masker_gate(
            directory,
            scripts_dir=SCRIPTS,
            masker_dir=masker_dir,
            name_rules_path=names,
            repos_list_path=repos,
            gitleaks_bin=str(gl),
        )

    return {
        "build": build,
        "scan": scan,
        "rule": rule,
        "data": data,
        "bundle": bundle,
        "tmp": tmp_path,
    }


def _assert_every_file_clean(env, directory):
    files = [p for p in sorted(directory.rglob("*")) if p.is_file()]
    assert files
    checked = []
    for i, p in enumerate(files):
        rel = p.relative_to(directory)
        single = env["tmp"] / "single-scan" / str(i)
        single.mkdir(parents=True)
        shutil.copy2(p, single / p.name)
        result = env["scan"](single)
        assert result["pass"], (str(rel), result)
        for gate in result["dirs"].values():
            assert isinstance(gate, dict)
            assert (gate["masker_scan"], gate["gitleaks"], gate["extended"]) == (0, 0, 0), (str(rel), gate)
        checked.append(rel.as_posix())
    return checked


def test_every_upload_bundle_file_including_rules_passes_leak_gate(bundle_env):
    env = bundle_env
    original = env["rule"].read_bytes()

    result = env["build"]()
    assert result["ok"], result

    extracted = env["tmp"] / "extracted"
    with tarfile.open(env["bundle"] / "in.tgz", "r:gz") as tf:
        for member in tf.getmembers():
            if member.isfile():
                dest = extracted / member.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(tf.extractfile(member).read())

    checked = _assert_every_file_clean(env, extracted / "nightly")
    assert set(checked) == {
        "nightly_train.py",
        "nightly_backend.py",
        "eval_locked_v2m.jsonl",
        "keep_or_revert_v2.json",
        "data/train_sft.jsonl",
        "data/dpo.jsonl",
        "data/counts.json",
        "champion/adapter_sft/adapter_model.safetensors",
        "champion/adapter_sft/adapter_config.json",
    }

    before = json.loads(original)
    exported = (extracted / "nightly" / "keep_or_revert_v2.json").read_bytes()
    after = json.loads(exported)
    assert after["approved_by"] == "<OWNER>, review decision"
    assert {k: v for k, v in before.items() if k != "approved_by"} == {
        k: v for k, v in after.items() if k != "approved_by"
    }
    assert exported == original.replace(SYNTHETIC_NAME.encode(), b"<OWNER>")
    assert env["rule"].read_bytes() == original


@pytest.mark.parametrize(
    "target",
    ["approved_by_unchanged", "rule_decision", "data"],
)
def test_remaining_leaks_in_rules_or_data_still_abort_upload(bundle_env, target):
    env = bundle_env
    rule = json.loads(env["rule"].read_text(encoding="utf-8"))
    if target == "approved_by_unchanged":
        rule["approved_by"] = SYNTHETIC_SECRET
    elif target == "rule_decision":
        rule["thresholds"]["note"] = SYNTHETIC_NAME
    else:
        (env["data"] / "train_sft.jsonl").write_text(
            json.dumps({"id": "t1", "prompt": "before " + SYNTHETIC_NAME + " after"}) + "\n"
            + json.dumps({"id": SYNTHETIC_NAME, "prompt": "unsafe metadata"}) + "\n",
            encoding="utf-8",
        )
    env["rule"].chmod(0o644)
    env["rule"].write_text(json.dumps(rule), encoding="utf-8")

    if target == "data":
        d = env["data"]
        (d / "counts.json").write_text(json.dumps({"train_rows": 2}), encoding="utf-8")
        (d / "SHA256SUMS").write_text(
            "".join(hashlib.sha256((d / f).read_bytes()).hexdigest() + "  " + f + chr(10)
                    for f in ("train_sft.jsonl", "dpo.jsonl", "counts.json")),
            encoding="utf-8",
        )

    result = env["build"]()
    if target == "data":
        staged = env["bundle"] / "nightly" / "data"
        assert NML._verify_sha256sums(staged, staged / "SHA256SUMS")
        assert NML._verify_sha256sums(env["data"], env["data"] / "SHA256SUMS")
        assert json.loads((staged / "counts.json").read_text())["train_rows"] == 1
        assert result["ok"] is True
        data = env["bundle"] / "nightly" / "data" / "train_sft.jsonl"
        rows = [json.loads(line) for line in data.read_text(encoding="utf-8").splitlines()]
        assert rows == [{"id": "t1", "prompt": "before <REDACTED> after"}]
        report_text = (env["bundle"].parent / "upload_leak_report.json").read_text(encoding="utf-8")
        assert SYNTHETIC_NAME not in report_text
        report = json.loads(report_text)
        assert report["redacted"] >= 1 and report["dropped"] >= 1
        assert env["scan"](env["bundle"] / "nightly")["pass"]
        return
    assert result["ok"] is False
    assert result["code"] == "aborted_upload_leak"
    assert not (env["bundle"] / "in.tgz").exists()


def test_unchanged_rules_are_bundled_byte_for_byte(bundle_env):
    env = bundle_env
    env["rule"].chmod(0o644)
    clean = env["rule"].read_bytes().replace(SYNTHETIC_NAME.encode(), b"<OWNER>")
    env["rule"].write_bytes(clean)
    result = env["build"]()
    assert result["ok"], result
    assert (env["bundle"] / "nightly" / "keep_or_revert_v2.json").read_bytes() == clean


@pytest.mark.parametrize(
    "scenario, expected_calls, expected_rc",
    [
        ("leak", [], 1),
        ("budget", ["usage"], 1),
        ("success", ["usage", "new", "stop", "sessions", "usage"], 0),
        ("crash", ["usage", "new", "stop"], 9),
        ("stop_failed", ["usage", "new", "stop", "stop"], 1),
        ("create_failed", ["usage", "new", "sessions", "usage", "sessions"], 1),
        ("create_timeout_opened", ["usage", "new", "sessions", "usage", "sessions", "stop"], 1),
        ("dry_run", [], 0),
    ],
)
def test_nightly_sh_exit_cleanup_stops_only_opened_session(bundle_env, scenario, expected_calls, expected_rc):
    env = bundle_env
    tmp = env["tmp"]
    home = tmp / "home"
    ev = home / "agent-work" / "colab-data" / "eval_v2m" / "final" / "eval_locked_v2m.jsonl"
    ev.parent.mkdir(parents=True)
    shutil.copy2(tmp / "eval_locked_v2m.jsonl", ev)

    inst = tmp / "installed"
    (inst / "src" / "orchestrator").mkdir(parents=True)
    script = (SCRIPTS / "nightly.sh").read_text(encoding="utf-8")
    assert NML.LOCKED_EVAL_V2_SHA256 in script
    (inst / "nightly.sh").write_text(
        script.replace(NML.LOCKED_EVAL_V2_SHA256, hashlib.sha256(ev.read_bytes()).hexdigest()),
        encoding="utf-8",
    )
    for name in ("nightly_ml.py", "mask.py"):
        shutil.copy2(ROOT / "src" / "orchestrator" / name, inst / "src" / "orchestrator" / name)
    (inst / "src" / "orchestrator" / "__init__.py").write_text("", encoding="utf-8")

    if scenario == "leak":
        (env["data"] / "train_sft.jsonl").write_text(
            json.dumps({"prompt": SYNTHETIC_NAME}) + "\n", encoding="utf-8"
        )

    if scenario != "leak":
        env["rule"].chmod(0o644)
        env["rule"].write_bytes(env["rule"].read_bytes().replace(SYNTHETIC_NAME.encode(), b"<OWNER>"))

    run = tmp / "pipeline-run"
    run.mkdir()
    shutil.copytree(env["data"], run / "data")
    spec = {
        "scenario": scenario,
        "run": str(run),
        "scripts": str(SCRIPTS),
        "eval": str(ev),
        "rule": str(env["rule"]),
        "state": str(tmp / "state.json"),
        "name": SYNTHETIC_NAME,
    }
    spec_path = tmp / "scenario.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")

    driver = tmp / "driver.py"
    driver.write_text(
        """import json, os, pathlib, sys
from orchestrator import nightly_ml as NML

s = json.loads(pathlib.Path(sys.argv[1]).read_text())

class Adapter(NML.ColabCliAdapter):
    def upload(self, *a, **kw):
        if s["scenario"] == "crash":
            os._exit(9)
        return ""

    def run_stage(self, *a, **kw):
        return {"output": "EXIT_CODE=0\\nPROC_COUNT=0"}

    def delete_runtime(self, runtime_id):
        if s["scenario"] == "stop_failed":
            super()._run("stop", "--session", runtime_id)
            # Simulate a failed teardown that leaves the remote session active.
            pathlib.Path(os.environ["FAKE_COLAB_DIR"], "active").write_text(runtime_id)
            raise RuntimeError("simulated stop failure")
        return super().delete_runtime(runtime_id)

def entry(**kw):
    return NML.run_interface_nightly(
        prep_runner=lambda: 0,
        run_dir=pathlib.Path(s["run"]),
        scripts_dir=pathlib.Path(s["scripts"]),
        eval_path=pathlib.Path(s["eval"]),
        rule_v2_path=pathlib.Path(s["rule"]),
        state_path=pathlib.Path(s["state"]),
        adapter=Adapter(),
        session_name=kw["session_name"],
        launch_script=pathlib.Path(s["scripts"]) / "launch.py",
        status_script=pathlib.Path(s["scripts"]) / "status.py",
        gitleaks_fn=lambda _d: 0,
        name_rules_patterns=(s["name"],),
        **({"session_state_path": kw["session_state_path"]} if "session_state_path" in kw else {}),
    )

NML.run_nightly_cli_entrypoint = entry
""",
        encoding="utf-8",
    )

    bindir = tmp / "bin"
    bindir.mkdir()
    fake = tmp / "fake-colab"
    fake.mkdir()
    _executable(
        bindir / "colab",
        f"""#!{sys.executable}
import os, pathlib, sys
d = pathlib.Path(os.environ["FAKE_COLAB_DIR"])
args = sys.argv[1:]
sub = args[0]
with (d / "calls").open("a") as f:
    f.write(sub + "\\n")
scenario = os.environ["FAKE_SCENARIO"]
active = d / "active"
if sub == "usage":
    print("5" if scenario == "budget" else "50")
elif sub == "new":
    if scenario == "create_failed":
        sys.exit(1)
    active.write_text(args[args.index("--session") + 1])
    if scenario == "create_timeout_opened":
        sys.exit(1)
elif sub == "download":
    local = pathlib.Path(args[4])
    local.parent.mkdir(parents=True, exist_ok=True)
    if args[3].endswith("results.json"):
        local.write_text('{{"status":"completed"}}')
    elif args[3].endswith("SHA256SUMS"):
        local.write_text("")
    else:
        local.write_text("ok")
elif sub == "sessions":
    if active.exists():
        print("[" + active.read_text() + "] endpoint | Hardware: L4")
    else:
        print("[unrelated-session] endpoint | Hardware: L4" if scenario.startswith("create_") else "[colab] No active sessions found on server.")
elif sub == "stop":
    session = args[args.index("--session") + 1]
    if active.exists() and active.read_text() == session:
        active.unlink()
    else:
        print("[colab] Session not found.", file=sys.stderr)
        sys.exit(1)
""",
    )

    # Run the launcher's Python entry point through the offline driver.
    _executable(
        bindir / "python3",
        f"""#!{sys.executable}
import os, pathlib, runpy, sys
args = sys.argv[1:]
if len(args) >= 2 and args[0] == "-c" and "run_nightly_cli_entrypoint" in args[1]:
    sys.path.insert(0, os.environ["PYTHONPATH"])
    code = args[1]
    sys.argv = [{str(driver)!r}, {str(spec_path)!r}]
    runpy.run_path(sys.argv[0])
    exec(compile(code, "nightly-launcher", "exec"))
else:
    os.execv({sys.executable!r}, [{sys.executable!r}, *args])
""",
    )

    temp = tmp / "shell-tmp"
    temp.mkdir()
    proc_env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/local/bin:/usr/bin:/bin",
        "TMPDIR": str(temp),
        "NIGHTLY_ML_LOCK": str(tmp / "nightly.lock"),
        "NIGHTLY_ML_SESSION_NAME": "nightly-test",
        "NIGHTLY_ML_UNIT_BUDGET": "10",
        "FAKE_COLAB_DIR": str(fake),
        "FAKE_SCENARIO": scenario,
    }
    cmd = ["bash", str(inst / "nightly.sh")]
    if scenario == "dry_run":
        cmd.append("--dry-run")
    proc = subprocess.run(cmd, env=proc_env, capture_output=True, text=True, timeout=30)
    calls = (fake / "calls").read_text().splitlines() if (fake / "calls").exists() else []
    # The pipeline also uses the adapter to upload/execute/download; compare lifecycle calls only.
    lifecycle = [c for c in calls if c in ("usage", "new", "stop", "sessions")]
    assert lifecycle == expected_calls, (proc.returncode, proc.stdout, proc.stderr)
    assert proc.returncode == expected_rc, (proc.stdout, proc.stderr)
    assert "not found" not in (proc.stdout + proc.stderr).lower()
    assert not (fake / "active").exists()
    assert list(temp.iterdir()) == []


def test_nightly_sh_missing_eval_does_not_stop_a_session(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "colab.log"
    _executable(bindir / "colab", f'#!/bin/sh\necho "$@" >> "{log}"\nexit 1\n')
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/local/bin:/usr/bin:/bin",
        "NIGHTLY_ML_LOCK": str(tmp_path / "lock"),
    }
    proc = subprocess.run(
        ["bash", str(SCRIPTS / "nightly.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 2
    assert not log.exists()
