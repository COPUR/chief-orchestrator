"""Offline tests for L4-only nightly assignment retries and masked failure logs."""
from __future__ import annotations

import json
import os
import logging
import pathlib
import sys
import types
from unittest.mock import MagicMock

import pytest

from orchestrator import nightly_ml as N

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "deploy" / "vm" / "nightly-ml"


@pytest.fixture
def fake_time(monkeypatch):
    state = types.SimpleNamespace(now=0.0, sleeps=[])

    def sleep(seconds):
        assert seconds >= 0
        state.sleeps.append(seconds)
        state.now += seconds

    # Replace only this module's clock, leaving subprocess and pytest clocks untouched.
    monkeypatch.setattr(N, "time", types.SimpleNamespace(monotonic=lambda: state.now, sleep=sleep))
    monkeypatch.setattr(N.random, "uniform", lambda a, b: (a + b) / 2)
    return state


@pytest.fixture
def pipeline(tmp_path, monkeypatch, fake_time):
    run = tmp_path / "run"
    (run / "data").mkdir(parents=True)
    part = run / "part"
    sums = run / "IN.SHA256SUMS"
    part.write_text("data")
    sums.write_text("")
    (run / "data" / "state.next.json").write_text("{}")
    monkeypatch.setattr(
        N, "build_upload_bundle",
        lambda **kw: {"ok": True, "parts": [part], "sha_file": sums},
    )
    monkeypatch.setattr(N, "_verify_sha256sums", lambda *a: True)

    adapter = MagicMock()
    adapter.get_units.return_value = 50.0
    adapter.list_runtimes.return_value = []
    adapter.create_runtime.return_value = "nightly-test"
    adapter.run_stage.side_effect = [
        {"output": "launched"},
        {"output": "EXIT_CODE=0\nPROC_COUNT=0"},
    ]

    def download(_runtime, remote, local, **kw):
        pathlib.Path(local).write_text('{"status":"completed"}' if remote.endswith("results.json") else "")

    adapter.download.side_effect = download
    notifications = []
    marker = tmp_path / "session-state"

    def execute(custom_adapter=None, **kwargs):
        return N.run_interface_nightly(
            prep_runner=lambda: 0,
            run_dir=run,
            scripts_dir=SCRIPTS,
            eval_path=tmp_path / "eval.jsonl",
            rule_v2_path=tmp_path / "rules.json",
            state_path=tmp_path / "state.json",
            adapter=custom_adapter if custom_adapter is not None else adapter,
            session_name="nightly-test",
            launch_script=SCRIPTS / "launch.py",
            status_script=SCRIPTS / "status.py",
            telegram_sender=notifications.append,
            session_state_path=marker,
            **kwargs,
        )

    return types.SimpleNamespace(
        run=execute, adapter=adapter, notifications=notifications,
        marker=marker, tmp=tmp_path,
    )


def test_exception_is_logged_with_type_and_masked_message(pipeline, caplog):
    secret = "ghp_" + "A" * 30
    google = "ya29." + "syntheticcredential"
    email = "person" + "@example.org"
    message = (
        f"HTTP 403 upload failed {secret} {google} {email} "
        '/home/service/private/input.txt /opt/private/config.json ~/private/file '
        'C:\\private\\file https://example.org/resource?key=hiddenvalue '
        '{"token": "jsoncredential"} SyntheticApprover'
    )
    pipeline.adapter.upload.side_effect = RuntimeError(message + " " + "filler " * 100)
    # Keep the sensitive fields first; verify all by using a shorter first message as well.
    with caplog.at_level(logging.WARNING, logger=N.LOGGER.name):
        result = pipeline.run(name_rules_patterns=["SyntheticApprover"])

    assert result["status"] == "failed"
    errors = [r for r in caplog.records if r.name == N.LOGGER.name and r.levelno >= logging.ERROR]
    assert len(errors) == 1
    logged = errors[0].getMessage()
    assert "RuntimeError" in logged
    assert "HTTP 403 upload failed" in logged
    assert errors[0].exc_info is None
    pipeline.adapter.delete_runtime.assert_called_once_with("nightly-test")

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=N.LOGGER.name):
        # Call the logging helper directly to inspect the shorter message.
        N._log_nightly_exception(
            RuntimeError(message), scripts_dir=SCRIPTS, name_rules_patterns=["SyntheticApprover"]
        )
    for sensitive in (
        secret, google, email, "/home/service", "/opt/private", "~/private",
        "C:\private", "hiddenvalue", "jsoncredential", "SyntheticApprover",
    ):
        assert sensitive not in logged
        assert sensitive not in caplog.text
    # The logged short message may be truncated at 300 characters; verify each value
    # independently within a complete key/value expression.
    for item in [
        secret, google, email, "/home/service/private/input.txt",
        "/opt/private/config.json", "~/private/file",
        '{"token": "jsoncredential"}', "SyntheticApprover",
    ]:
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger=N.LOGGER.name):
            N._log_nightly_exception(
                ValueError("failure " + item),
                scripts_dir=SCRIPTS, name_rules_patterns=["SyntheticApprover"],
            )
        assert "ValueError: failure" in caplog.text
        assert item not in caplog.text


def test_exception_logging_uses_private_nightly_masker(pipeline, caplog, monkeypatch):
    masker = pipeline.tmp / "private-masker"
    masker.mkdir()
    (masker / "mask.py").write_text(
        "def mask_text(s):\n    return s.replace('private-custom-value', '<PRIVATE>')\n"
    )
    rules = pipeline.tmp / "names.json"
    rules.write_text(json.dumps([["OWNER", "SyntheticOwner", "<OWNER>"]]))
    monkeypatch.delitem(sys.modules, "mask", raising=False)
    pipeline.adapter.create_runtime.side_effect = ValueError(
        "cannot allocate: private-custom-value SyntheticOwner"
    )
    with caplog.at_level(logging.ERROR, logger=N.LOGGER.name):
        result = pipeline.run(masker_dir=masker, name_rules_path=rules)
    assert result["status"] == "failed"
    assert "ValueError: cannot allocate: <PRIVATE> <OWNER>" in caplog.text
    assert "private-custom-value" not in caplog.text
    assert "SyntheticOwner" not in caplog.text


def test_log_withholds_message_when_masking_fails(pipeline, caplog):
    with caplog.at_level(logging.ERROR, logger=N.LOGGER.name):
        N._log_nightly_exception(
            RuntimeError("sensitive original message"),
            scripts_dir=SCRIPTS,
            name_rules_patterns=["("],
        )
    assert "RuntimeError" in caplog.text
    assert "sensitive original message" not in caplog.text


def fake_generic_cli(tmp_path, scenario):
    cli = tmp_path / "fake-colab"
    calls = tmp_path / "calls.jsonl"
    cli.write_text(
        f"""#!{sys.executable}
import json, os, pathlib, sys
calls = pathlib.Path({str(calls)!r})
args = sys.argv[1:]
with calls.open("a") as f:
    f.write(json.dumps({{"args": args, "internal_retries": os.environ.get("COLAB_CLI_ASSIGN_RETRIES")}}) + "\\n")
sub = args[0]
if sub == "usage":
    print("50")
elif sub == "sessions":
    print("[unrelated] endpoint | Hardware: T4")
elif sub == "new":
    count = sum(1 for line in calls.read_text().splitlines() if json.loads(line)["args"][0] == "new")
    scenario = {scenario!r}
    if scenario == "always503" or (scenario == "later" and count < 3):
        print("[colab] Backend returned HTTP 503 while allocating L4.", file=sys.stderr)
        sys.exit(1)
    if scenario == "403":
        print("HTTP 403 forbidden", file=sys.stderr)
        sys.exit(1)
elif sub == "download":
    p = pathlib.Path(args[4])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{{"status":"completed"}}' if args[3].endswith("results.json") else "")
"""
    )
    cli.chmod(0o755)

    class Adapter(N.ColabCliAdapter):
        def run_stage(self, runtime_id, script_path, **kw):
            return {"output": "EXIT_CODE=0\nPROC_COUNT=0"}

    def read_calls():
        return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    return Adapter(str(cli)), read_calls


def test_503_retries_until_budget_exhausted_and_notifies(pipeline, fake_time):
    adapter, calls = fake_generic_cli(pipeline.tmp, "always503")
    result = pipeline.run(adapter)

    assert result["status"] == "failed"
    assert result["failure_code"] == "l4_assignment_exhausted"
    assert result["units_spent"] == 0
    assert result["units_before"] == result["units_after"]
    assert 600 <= fake_time.now <= 900
    assert fake_time.now == pytest.approx(N.ASSIGN_BUDGET_S)
    assert len(fake_time.sleeps) > 4
    assert all(0 < delay <= N.ASSIGN_MAX_BACKOFF_S for delay in fake_time.sleeps)
    assert fake_time.sleeps[0] < fake_time.sleeps[1] < fake_time.sleeps[2]

    recorded = calls()
    creates = [c for c in recorded if c["args"][0] == "new"]
    assert len(creates) > 4
    assert all(c["args"] == ["new", "--session", "nightly-test", "--gpu", "L4"] for c in creates)
    assert all(c["internal_retries"] == "0" for c in creates)
    assert not [c for c in recorded if c["args"][0] in ("stop", "upload", "exec")]
    assert not pipeline.marker.exists()
    assert not (pipeline.tmp / "state.json").exists()
    assert len(pipeline.notifications) == 1
    notification = pipeline.notifications[0]
    assert "L4" in notification
    assert "12" in notification
    assert "Baska GPU denenmedi" in notification
    assert "harcanan birim=0" in notification


def test_backoff_uses_jitter_and_is_capped(monkeypatch):
    values = []

    def uniform(a, b):
        values.append((a, b))
        return a

    monkeypatch.setattr(N.random, "uniform", uniform)
    low = [N._assign_backoff(i) for i in range(1, 20)]
    monkeypatch.setattr(N.random, "uniform", lambda a, b: b)
    high = [N._assign_backoff(i) for i in range(1, 20)]
    assert values and all(a < b for a, b in values)
    assert all(lo < hi <= 120 for lo, hi in zip(low, high))
    assert high[-1] == 120


def test_no_fallback_gpu(pipeline, fake_time):
    pipeline.adapter.create_runtime.side_effect = RuntimeError("HTTP 503 Service Unavailable")
    result = pipeline.run(pipeline.adapter)
    assert result["status"] == "failed"
    assert pipeline.adapter.create_runtime.call_count > 1
    for call in pipeline.adapter.create_runtime.call_args_list:
        assert call.args == ()
        assert call.kwargs == {"preferred_gpu": "L4", "session_name": "nightly-test"}
    pipeline.adapter.upload.assert_not_called()
    pipeline.adapter.delete_runtime.assert_not_called()

    adapter, calls = fake_generic_cli(pipeline.tmp, "always503")
    for gpu in ("T4", "A100", "H100", "NONE", ""):
        with pytest.raises(ValueError, match="L4 only"):
            adapter.create_runtime(preferred_gpu=gpu, session_name="nightly-test")
    assert calls() == []


def test_success_on_later_attempt_continues_training(pipeline, fake_time):
    pipeline.adapter.create_runtime.side_effect = [
        RuntimeError("HTTP 503 Service Unavailable"),
        RuntimeError("HTTP 503 Service Unavailable"),
        "nightly-test",
    ]
    result = pipeline.run(pipeline.adapter)
    assert result["status"] == "completed"
    assert pipeline.adapter.create_runtime.call_count == 3
    assert len(fake_time.sleeps) == 2
    pipeline.adapter.delete_runtime.assert_called_once_with("nightly-test")
    assert not pipeline.marker.exists()


def test_nonretryable_error_stops_immediately(pipeline, fake_time, caplog):
    adapter, calls = fake_generic_cli(pipeline.tmp, "403")
    with caplog.at_level(logging.ERROR, logger=N.LOGGER.name):
        result = pipeline.run(adapter)
    assert result["status"] == "failed"
    assert len([c for c in calls() if c["args"][0] == "new"]) == 1
    assert fake_time.sleeps == []
    assert "HTTP 403 forbidden" in caplog.text


class FakeRequestError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


@pytest.fixture
def hooked_client(tmp_path, monkeypatch, fake_time):
    class Assignment:
        def __init__(self):
            self.endpoint = "own-endpoint"

    class TooMany(FakeRequestError):
        pass

    module = types.SimpleNamespace(
        Accelerator=types.SimpleNamespace(L4="L4", T4="T4"),
        Variant=types.SimpleNamespace(GPU="GPU"),
        Assignment=Assignment,
        TooManyAssignmentsError=TooMany,
    )

    class Client:
        def __init__(self):
            self.requests = []
            self.post_results = [503]
            self.assigned = False
            self.released = []

        def _issue_request(self, endpoint, method="GET", **kwargs):
            self.requests.append((endpoint, method, kwargs.get("timeout")))
            if method == "GET":
                return Assignment() if self.assigned else types.SimpleNamespace(token='synthetic')
            value = self.post_results.pop(0) if len(self.post_results) > 1 else self.post_results[0]
            if isinstance(value, int):
                raise FakeRequestError(value)
            self.assigned = True
            return types.SimpleNamespace(endpoint="own-endpoint", accelerator=value)

        def _get_assignment(self, notebook_hash, variant, accelerator, shape):
            return self._issue_request((notebook_hash, accelerator), method="GET")

        def _post_assignment(self, notebook_hash, token, variant, accelerator, shape):
            return self._issue_request((notebook_hash, accelerator), method="POST")

        def assign(self, notebook_hash, variant=None, accelerator=None, shape=None):
            # Mirrors Colab CLI: check the same notebook before posting an assignment.
            import os
            assert os.environ["COLAB_CLI_ASSIGN_RETRIES"] == "0"
            current = self._get_assignment(notebook_hash, variant, accelerator, shape)
            if isinstance(current, Assignment):
                return current
            status = None
            try:
                return self._issue_request((notebook_hash, accelerator), method="POST")
            except FakeRequestError as exc:
                status = exc.status
                if status == 412:
                    raise TooMany(412) from None
                raise

        def unassign(self, endpoint):
            self.released.append(endpoint)
            self.assigned = False

    client = Client()
    result_path = tmp_path / "child-result.json"
    original = client.assign
    hook = N._assign_l4_with_client(
        client, module, lambda e: getattr(e, "status", None),
        (TimeoutError,), result_path,
    )

    def call(gpu="L4"):
        return hook("same-notebook", variant="GPU", accelerator=gpu)

    return types.SimpleNamespace(client=client, call=call, result_path=result_path)


def test_reconciled_cli_assignment_succeeds_on_later_attempt(hooked_client, fake_time):
    h = hooked_client
    h.client.post_results = [503, 503, "L4"]
    result = h.call()
    assert result.accelerator == "L4"
    assert len(fake_time.sleeps) == 2
    assert {r[0] for r in h.client.requests} == {("same-notebook", "L4")}
    assert all(0 < r[2] <= N.ASSIGN_REQUEST_TIMEOUT_S for r in h.client.requests)
    assert json.loads(h.result_path.read_text())["kind"] == "assigned"


def test_reconciled_cli_assignment_exhaustion_releases_own_runtime(hooked_client, fake_time):
    h = hooked_client
    original = h.client._issue_request
    # The fixture captured the bound original when creating the hook; simulate a
    # runtime that appeared even though every POST reported 503 by changing GET behavior.
    get = h.client._get_assignment

    def final_get(*args):
        if fake_time.now >= N.ASSIGN_BUDGET_S:
            h.client.assigned = True
        return get(*args)

    h.client._get_assignment = final_get
    with pytest.raises(SystemExit) as exc:
        h.call()
    assert exc.value.code == 75
    assert h.client.released == ["own-endpoint"]
    assert json.loads(h.result_path.read_text())["cleanup_ok"] is True
    assert all(r[0][1] == "L4" for r in h.client.requests if isinstance(r[0], tuple))


def test_reconciled_cli_rejects_non_l4(hooked_client):
    h = hooked_client
    with pytest.raises(ValueError, match="L4 only"):
        h.call("T4")
    assert h.client.requests == []

    h.client.post_results = ["T4"]
    with pytest.raises(SystemExit) as exc:
        h.call()
    assert exc.value.code == 76
    assert h.client.released == ["own-endpoint"]
    assert json.loads(h.result_path.read_text())["kind"] == "wrong_gpu"


@pytest.mark.parametrize("scenario", ["success", "exhausted"])
def test_installed_cli_entrypoint_runs_through_assignment_hook(tmp_path, monkeypatch, scenario):
    """Exercise the real subprocess bootstrap against a fake installed Colab CLI."""
    package = tmp_path / "packages" / "colab_cli"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package.parent / "requests.py").write_text(
        "class RequestException(Exception): pass\n"
        "class Timeout(RequestException): pass\n"
        "import types\nexceptions = types.SimpleNamespace(Timeout=Timeout)\n"
    )
    (package / "client.py").write_text(
        """import os, types

Accelerator = types.SimpleNamespace(L4="L4")
Variant = types.SimpleNamespace(GPU="GPU")

class Assignment: pass
class ColabRequestError(Exception): pass
class TooManyAssignmentsError(Exception): pass

class Client:
    def __init__(self):
        self.posts = 0
        self.cleanups = 0

    def _issue_request(self, endpoint, method="GET", **kwargs):
        if method == "GET":
            return types.SimpleNamespace(token="synthetic")
        self.posts += 1
        if os.environ["FAKE_ASSIGN_SCENARIO"] == "exhausted" or self.posts == 1:
            e = ColabRequestError("HTTP 503")
            e.status = 503
            raise e
        return types.SimpleNamespace(endpoint="own", accelerator="L4")

    def _get_assignment(self, *args):
        return self._issue_request("assign", method="GET")

    def assign(self, notebook_hash, variant=None, accelerator=None, shape=None):
        os.environ["COLAB_CLI_ASSIGN_RETRIES"] == "0" or self.fail()
        current = self._get_assignment(notebook_hash, variant, accelerator, shape)
        if current is not None:
            return current
        return self._issue_request("assign-" + accelerator, method="POST")

    def _post_assignment(self, notebook_hash, token, variant, accelerator, shape):
        return self._issue_request("assign-" + accelerator, method="POST")

    def fail(self):
        raise RuntimeError("internal retries enabled")

    def unassign(self, endpoint):
        self.cleanups += 1
"""
    )
    (package / "utils.py").write_text("def get_status_code(e):\n    return getattr(e, 'status', None)\n")
    (package / "cli.py").write_text(
        """import sys, time, types
from colab_cli.client import Client, ColabRequestError

def main():
    args = sys.argv[1:]
    assert args[0] == "new" and args[args.index("--gpu") + 1] == "L4"
    clock = [0.0]
    import orchestrator.nightly_ml as n
    def sleep(s):
        clock[0] += s
    n.time = types.SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
    c = Client()
    try:
        c.assign("notebook", variant="GPU", accelerator="L4")
    except ColabRequestError:
        sys.exit(1)
    print("ready", c.posts)
"""
    )
    launcher = tmp_path / "colab"
    launcher.write_text(
        f"#!{sys.executable}\n"
        "from colab_cli.cli import main\n"
        "if __name__ == '__main__':\n"
        "    main()\n"
    )
    launcher.chmod(0o755)
    monkeypatch.setenv("PYTHONPATH", str(package.parent) + os.pathsep + str(ROOT / "src"))
    monkeypatch.setenv("FAKE_ASSIGN_SCENARIO", scenario)
    adapter = N.ColabCliAdapter(str(launcher))
    if scenario == "success":
        assert adapter.create_runtime(preferred_gpu="L4", session_name="nightly-test") == "nightly-test"
    else:
        with pytest.raises(N.L4AssignmentExhausted) as exc:
            adapter.create_runtime(preferred_gpu="L4", session_name="nightly-test")
        assert exc.value.cleanup_ok is True
        assert exc.value.attempts > 4

