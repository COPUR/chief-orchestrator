"""Unit tests for the DEN sweep (list open PRs, gate each, record a dry-run merge verdict). Written BEFORE the code."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from temporalio.testing import ActivityEnvironment
from orchestrator import activities as A
from orchestrator import sweep


def test_card_key_prefers_title_tag_then_body():
    assert sweep.card_key("[DEN-95] feat: x", "DEN-12") == "DEN-95"
    assert sweep.card_key("feat(den-95): x", "Closes DEN-94 and DEN-95") == "DEN-95"
    assert sweep.card_key("plain", "see DEN-94") == "DEN-94"
    assert sweep.card_key("plain", "nothing") is None


def test_select_prs_respects_only_and_cap():
    prs = [{"number": n} for n in (8, 30, 31, 32, 40)]
    assert [p["number"] for p in sweep.select_prs(prs, only=[30, 32], cap=10)] == [30, 32]
    assert [p["number"] for p in sweep.select_prs(prs, only=None, cap=2)] == [8, 30]


def test_list_open_prs_activity_uses_chief_identity(monkeypatch):
    monkeypatch.setattr(A, "_gh", lambda chief, args: ('[{"number":30,"title":"[DEN-94] a","body":"","isDraft":false,"headRefOid":"h","updatedAt":"t"}]', "keychain:chief.den.github-pat"))
    r = ActivityEnvironment().run(A.list_open_prs, "DEN", "COPUR/daily-ev-news-agent")
    assert r["gh_identity"] == "keychain:chief.den.github-pat" and r["prs"][0]["number"] == 30 and r["prs"][0]["card"] == "DEN-94"


def test_record_sweep_appends_masked(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "VAR", tmp_path)
    r = ActivityEnvironment().run(A.record_sweep, {"chief": "DEN", "note": "tok github_pat_" + "z" * 40, "prs": []})
    txt = (tmp_path / "sweep.dryrun.jsonl").read_text()
    assert r["recorded"] is True and "zzzz" not in txt and "MASKED" in txt


def test_policy_lists_report_only_prs_and_activity_returns_them(monkeypatch):
    assert A.load_policy("DEN")["sweep"]["report_only_prs"] == [30, 31, 32, 33]
    monkeypatch.setattr(A, "_gh", lambda chief, args: ("[]", "keychain:chief.den.github-pat"))
    r = ActivityEnvironment().run(A.list_open_prs, "DEN", "COPUR/daily-ev-news-agent")
    assert r["report_only"] == [30, 31, 32, 33]


def test_split_modes():
    assert sweep.is_report_only(31, [30, 31]) and not sweep.is_report_only(18, [30, 31])
    assert sweep.merge_report_only([30], [31, 30]) == [30, 31]
