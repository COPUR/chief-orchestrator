"""Unit tests for orchestrator.schedule_ctl (PAT state from the keychain, unpause entry point). Written BEFORE the code."""
import asyncio
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import schedule_ctl as sc

TOKEN = "github_pat_" + "Q" * 40


class FakeSchedule:
    def __init__(self, paused):
        self.paused, self.calls = paused, []

    async def describe(self):
        paused = self.paused

        class D:
            class schedule:
                class state:
                    pass
            schedule.state.paused = paused
        return D()

    async def unpause(self, note=None):
        self.calls.append(("unpause", note)); self.paused = False

    async def pause(self, note=None):
        self.calls.append(("pause", note)); self.paused = True


class FakeClient:
    def __init__(self, paused):
        self.h = FakeSchedule(paused)

    def get_schedule_handle(self, _id):
        return self.h


def test_pat_present_uses_existence_check_without_reading_secret(monkeypatch):
    seen = []
    monkeypatch.setattr(sc, "_run", lambda cmd, **k: (seen.append(cmd) or (0, "", "")))
    assert sc.pat_present() is True
    assert "-w" not in seen[0] and seen[0][:2] == ["security", "find-generic-password"]
    monkeypatch.setattr(sc, "_run", lambda cmd, **k: (44, "", ""))
    assert sc.pat_present() is False


def test_probe_ok_passes_token_via_stdin_only(monkeypatch):
    seen = {}

    def fake(cmd, input=None, **k):
        seen["cmd"], seen["input"] = cmd, input
        return 0, "200", ""
    monkeypatch.setattr(sc, "_keychain_token", lambda: TOKEN)
    monkeypatch.setattr(sc, "_run_in", fake)
    assert sc.probe()["status"] == "ok"
    assert TOKEN not in " ".join(seen["cmd"]) and TOKEN in seen["input"] and "-K" in seen["cmd"]
    assert "https://api.github.com/repos/COPUR/daily-ev-news-agent" in " ".join(seen["cmd"])


@pytest.mark.parametrize("code,want", [("401", "invalid"), ("403", "invalid"), ("404", "invalid"), ("000", "unreachable"), ("500", "unreachable")])
def test_probe_bad_codes(monkeypatch, code, want):
    monkeypatch.setattr(sc, "_keychain_token", lambda: TOKEN)
    monkeypatch.setattr(sc, "_run_in", lambda cmd, input=None, **k: (0, code, ""))
    assert sc.probe()["status"] == want


def test_probe_missing_keychain(monkeypatch):
    monkeypatch.setattr(sc, "_keychain_token", lambda: None)
    assert sc.probe() == {"status": "missing", "http": None}


@pytest.mark.parametrize("present,paused,ok", [(True, True, False), (True, False, True), (False, True, True), (False, False, False)])
def test_rule_paused_iff_keychain_entry_missing(present, paused, ok):
    assert sc.rule_holds(present, paused) is ok


def test_reconcile_refuses_to_unpause_when_missing_or_invalid(monkeypatch):
    for st in ("missing", "invalid", "unreachable"):
        monkeypatch.setattr(sc, "probe", lambda st=st: {"status": st, "http": None})
        c = FakeClient(paused=True)
        r = sc.reconcile_sync(c)
        assert r["action"] == "refused" and c.h.calls == [] and r["paused"] is True


def test_reconcile_unpauses_only_when_ok(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda: {"status": "ok", "http": 200})
    c = FakeClient(paused=True)
    r = sc.reconcile_sync(c)
    assert r["action"] == "unpaused" and c.h.calls[0][0] == "unpause" and r["paused"] is False
    c2 = FakeClient(paused=False)
    assert sc.reconcile_sync(c2)["action"] == "already_unpaused" and c2.h.calls == []


def test_reconcile_pauses_when_pat_gone(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda: {"status": "missing", "http": None})
    c = FakeClient(paused=False)
    r = sc.reconcile_sync(c)
    assert r["action"] == "paused_pat_missing" and c.h.paused is True


def test_results_never_contain_the_token(monkeypatch):
    monkeypatch.setattr(sc, "_keychain_token", lambda: TOKEN)
    monkeypatch.setattr(sc, "_run_in", lambda cmd, input=None, **k: (0, "401", ""))
    r = sc.reconcile_sync(FakeClient(paused=True))
    import json
    assert TOKEN not in json.dumps(r)


def test_low_level_runners_and_keychain_token(monkeypatch):
    assert sc._run(["true"])[0] == 0 and sc._run_in(["cat"], input="x")[1] == "x"
    monkeypatch.setattr(sc, "_run", lambda cmd, **k: (0, TOKEN + "\n", ""))
    assert sc._keychain_token() == TOKEN
    monkeypatch.setattr(sc, "_run", lambda cmd, **k: (0, "not-a-pat", ""))
    assert sc._keychain_token() is None


def test_main_status_and_reconcile_exit_codes(monkeypatch, capsys):
    import orchestrator.client as C
    monkeypatch.setattr(C, "connect", lambda: _async(FakeClient(paused=False)))
    monkeypatch.setattr(sc, "pat_present", lambda: True)
    monkeypatch.setattr(sc, "probe", lambda: {"status": "ok", "http": 200})
    assert asyncio.run(sc._main(["status"])) == 0
    assert '"rule_holds": true' in capsys.readouterr().out
    monkeypatch.setattr(sc, "probe", lambda: {"status": "invalid", "http": 401})
    monkeypatch.setattr(C, "connect", lambda: _async(FakeClient(paused=True)))
    assert asyncio.run(sc._main(["reconcile"])) == 2


async def _async(v):
    return v
