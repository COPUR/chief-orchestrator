"""EL-127: chief agy runs inside the family's named Rex session (the owner, 24 Dec 2026 14:32 TSI).

The wrapper deploy/chiefs/agy-in-rex replaces agy in /opt/agent-host/bin/agy_dispatch.sh. These tests use
fake rex and fake agy binaries, so they run anywhere (no Rex server needed) and never call a model.
"""
from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
WRAPPER = REPO / "deploy" / "chiefs" / "agy-in-rex"
SETUP = REPO / "deploy" / "chiefs" / "setup-agy-in-rex.sh"

FAKE_AGY = r'''#!/usr/bin/env bash
# fake agy: prints its args, selected env and stdin as JSON; exits with rc=<n> if given
python3 -c 'import json, os, sys
args = sys.argv[1:]
print(json.dumps({"args": args, "ssh": os.environ.get("SSH_CONNECTION", ""), "family": os.environ.get("CHIEF_FAMILY", ""), "stdin": sys.stdin.read(), "cwd": os.getcwd(), "secret_leak": os.environ.get("FAKE_API_KEY", "")}))' "$@"
echo "fake-agy stderr" >&2
for a in "$@"; do case "$a" in rc=*) exit "${a#rc=}";; esac; done
exit 0
'''

FAKE_REX = r'''#!/usr/bin/env bash
# fake rex: keeps sessions in $FAKE_REX_STATE; "run" executes the command in the background like a terminal.
S="$FAKE_REX_STATE"; mkdir -p "$S"
echo "$*" >> "$S/calls.log"
[ "${FAKE_REX_DOWN:-0}" = 1 ] && exit 1
args=()
while [ $# -gt 0 ]; do
  case "$1" in --timeout) shift 2;; *) args+=("$1"); shift;; esac
done
set -- "${args[@]}"
case "$1" in
  server) exit 0;;
  ls)
    python3 - "$S" <<'PY'
import json, os, sys
s = sys.argv[1]
out = []
p = os.path.join(s, "sessions")
if os.path.exists(p):
    for line in open(p):
        label, sid = line.rstrip("\n").split("\t")
        out.append({"session_id": sid, "label": label})
print(json.dumps({"sessions": out}))
PY
    ;;
  new)
    n=$(cat "$S/next" 2>/dev/null || echo 1); echo $((n+1)) > "$S/next"
    printf '%s\tsession:fake-%s\n' "$2" "$n" >> "$S/sessions"
    echo "{\"session_id\": \"session:fake-$n\"}"
    ;;
  run)
    shift
    envs=(); label=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -s) shift 2;;
        --keep-open|--focus=false|--json) shift;;
        --label) label="$2"; shift 2;;
        --env) envs+=("$2"); shift 2;;
        --) shift; break;;
        *) shift;;
      esac
    done
    [ "${FAKE_REX_RUN_FAILS:-0}" = 1 ] && { echo "run failed" >&2; exit 2; }
    n=$(cat "$S/nextb" 2>/dev/null || echo 1); echo $((n+1)) > "$S/nextb"
    printf 'block:fake-%s\t%s\n' "$n" "$label" >> "$S/blocks"
    ( for e in "${envs[@]}"; do export "$e"; done; exec "$@" </dev/null >/dev/null 2>&1 ) &
    echo "{\"block_ids\": [\"block:fake-$n\"]}"
    ;;
  block)
    case "$2" in
      inspect) grep -q "$3" "$S/blocks" && ! grep -q "$3" "$S/closed" 2>/dev/null;;
      close) echo "$3" >> "$S/closed";;
    esac
    ;;
esac
'''


def _exe(path: pathlib.Path, text: str) -> pathlib.Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture()
def env(tmp_path: pathlib.Path) -> dict:
    agy = _exe(tmp_path / "fake-agy", FAKE_AGY)
    rex = _exe(tmp_path / "fake-rex", FAKE_REX)
    e = dict(os.environ)
    e.update({
        "AGY_REAL": str(agy),
        "REX_BIN": str(rex),
        "FAKE_REX_STATE": str(tmp_path / "rex-state"),
        "AGY_IN_REX_RUNDIR": str(tmp_path / "runs"),
        "CHIEF_FAMILY": "PLT",
        "SSH_CONNECTION": "127.0.0.1 0 127.0.0.1 0",
        "FAKE_API_KEY": "should-not-be-forwarded",
    })
    e.pop("AGY_IN_REX", None)
    return e


def run(env: dict, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run([str(WRAPPER), *args], input=stdin, text=True, capture_output=True, env=env, timeout=60)


def sessions(env: dict) -> list[str]:
    p = pathlib.Path(env["FAKE_REX_STATE"]) / "sessions"
    return [l.split("\t")[0] for l in p.read_text().splitlines()] if p.exists() else []


def test_wrapper_and_setup_are_executable_and_parse():
    assert WRAPPER.exists() and os.access(WRAPPER, os.X_OK)
    assert SETUP.exists() and os.access(SETUP, os.X_OK)
    for f in (WRAPPER, SETUP):
        subprocess.run(["bash", "-n", str(f)], check=True)


def test_runs_in_family_session_and_preserves_json_stderr_and_exit_code(env):
    p = run(env, "-p", "hello world", "--output-format", "json", "rc=5", stdin="piped prompt\n")
    assert p.returncode == 5
    data = json.loads(p.stdout)
    assert data["args"] == ["-p", "hello world", "--output-format", "json", "rc=5"]
    assert data["stdin"] == "piped prompt\n"
    assert data["ssh"] == "127.0.0.1 0 127.0.0.1 0"
    assert data["family"] == "PLT"
    calls = (pathlib.Path(env["FAKE_REX_STATE"]) / "calls.log").read_text()
    assert "FAKE_API_KEY" not in calls and "should-not-be-forwarded" not in calls
    assert "--env SSH_CONNECTION=127.0.0.1" in calls
    assert "fake-agy stderr" in p.stderr
    assert "[agy-in-rex]" not in p.stdout
    assert sessions(env) == ["chief-plt"]


def test_success_exit_code_zero(env):
    p = run(env, "-p", "ok")
    assert p.returncode == 0
    assert json.loads(p.stdout)["args"] == ["-p", "ok"]


def test_session_is_reused_not_duplicated(env):
    run(env, "rc=0")
    run(env, "rc=0")
    assert sessions(env) == ["chief-plt"]


def test_family_from_chief_queue_when_family_missing(env):
    env.pop("CHIEF_FAMILY")
    env["CHIEF_QUEUE"] = "chief-cbdc"
    run(env, "x")
    assert sessions(env) == ["chief-cbdc"]


def test_falls_back_to_direct_agy_when_rex_is_down(env):
    env["FAKE_REX_DOWN"] = "1"
    p = run(env, "rc=4", stdin="s")
    assert p.returncode == 4
    assert json.loads(p.stdout)["stdin"] == "s"
    assert sessions(env) == []


def test_falls_back_when_rex_binary_missing(env):
    env["REX_BIN"] = "/nonexistent/rex"
    p = run(env, "rc=3")
    assert p.returncode == 3
    assert json.loads(p.stdout)["args"] == ["rc=3"]


def test_falls_back_when_rex_cannot_start_the_run(env):
    env["FAKE_REX_RUN_FAILS"] = "1"
    p = run(env, "rc=6")
    assert p.returncode == 6
    assert json.loads(p.stdout)["args"] == ["rc=6"]


def test_disabled_by_env_runs_direct(env):
    env["AGY_IN_REX"] = "0"
    p = run(env, "rc=2")
    assert p.returncode == 2
    assert sessions(env) == []


def test_old_finished_tabs_are_pruned_but_recent_kept(env):
    env["AGY_IN_REX_KEEP"] = "2"
    for _ in range(4):
        run(env, "x")
    closed = pathlib.Path(env["FAKE_REX_STATE"]) / "closed"
    n_closed = len(closed.read_text().splitlines()) if closed.exists() else 0
    assert n_closed == 2


def test_setup_script_installs_wrapper_and_routes_dispatch_through_it(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    dispatch = bindir / "agy_dispatch.sh"
    dispatch.write_text(
        "#!/usr/bin/env bash\n"
        "( cd /tmp; CHIEF_FAMILY=\"$FAM\" agy \"${ARGS[@]}\" ) > raw 2> err\n",
        encoding="utf-8",
    )
    e = dict(os.environ, AGY_BIN_DIR=str(bindir), AGY_IN_REX_SRC=str(WRAPPER))
    subprocess.run(["bash", str(SETUP)], check=True, env=e, capture_output=True, text=True)
    subprocess.run(["bash", str(SETUP)], check=True, env=e, capture_output=True, text=True)  # idempotent
    text = dispatch.read_text()
    assert text.count("agy-in-rex \"${ARGS[@]}\"") == 1
    assert ' CHIEF_FAMILY="$FAM" agy ' not in text
    assert os.access(bindir / "agy-in-rex", os.X_OK)
    assert (bindir / "agy_dispatch.sh.bak-before-agy-in-rex").exists()
