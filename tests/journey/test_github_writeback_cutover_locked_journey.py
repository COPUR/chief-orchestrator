"""Locked journey tests for PLT-252 (UC-PLT-135 / PLT-FS-86 / PLT-F185).

Committed first (RED on PLT-251 base 79cd100), chmod 444, never edited, skipped, or weakened.
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest

from orchestrator.intake import config_store as cs
from orchestrator.intake.adapters import github as gh


def _load_wb() -> Any:
    try:
        return importlib.import_module("orchestrator.intake.github_writeback")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.intake.github_writeback module: {exc}")


def test_github_sink_writes_status_pr_and_enforces_post_merge_done() -> None:
    wb = _load_wb()
    board_writes: list[dict[str, Any]] = []
    sink = wb.GitHubSink(
        board_writer=lambda **kw: board_writes.append(kw),
        issue_writer=lambda **_kw: None,
    )
    cfg = {
        "repo": "COPUR/SmartDock",
        "board_number": 38,
        "project_credential_ref": "cred-project-38",
        "app_credential_ref": "cred-app-pilot",
    }

    r1 = sink.emit(cfg, item_id="SMD-24", state="in_review", pr_link="COPUR/SmartDock#88")
    assert r1["ok"] is True
    assert board_writes[-1]["status"] == "In Review"
    assert board_writes[-1]["pr_link"] == "COPUR/SmartDock#88"
    assert board_writes[-1]["cred_ref"] == "cred-project-38"

    r_unmerged = sink.emit(cfg, item_id="SMD-24", state="done", pr_link="COPUR/SmartDock#88", merge_sha="")
    assert r_unmerged["ok"] is False
    assert r_unmerged["code"] == "pr_not_merged"

    r_done = sink.emit(cfg, item_id="SMD-24", state="done", pr_link="COPUR/SmartDock#88", merge_sha="9f8e7d6")
    assert r_done["ok"] is True
    assert board_writes[-1]["status"] == "Done"


def test_zero_kaneo_guard_blocks_kaneo_io_for_github_repos() -> None:
    wb = _load_wb()
    kaneo_io_called = False

    def _kaneo_op() -> str:
        nonlocal kaneo_io_called
        kaneo_io_called = True
        return "kaneo-ok"

    with pytest.raises(wb.ZeroKaneoGuardError):
        wb.guard_zero_kaneo("github", "kaneo_comment", _kaneo_op)
    assert kaneo_io_called is False

    # Kaneo-source repos remain allowed
    assert wb.guard_zero_kaneo("kaneo", "kaneo_comment", _kaneo_op) == "kaneo-ok"
    assert kaneo_io_called is True


def test_sync_exclusions_and_fail_closed_enable_without_exclusion() -> None:
    wb = _load_wb()
    store = cs.InMemoryIntakeConfigStore()
    store.upsert("smartdock", {"repo": "COPUR/SmartDock", "source": "github", "board_number": 38, "chief": "PLT"}, actor="owner")
    store.upsert("chief-orch", {"repo": "COPUR/chief-orchestrator", "source": "kaneo", "board_number": 12, "chief": "PLT"}, actor="owner")

    st, body = wb.handle_sync_exclusions(store)
    assert st == 200
    excluded_boards = {e["board_number"] for e in body["exclusions"]}
    assert 38 in excluded_boards
    assert 12 not in excluded_boards

    # Enabling fails closed (409) if board 38 is not in active exclusion set
    st_err, err_body = wb.enable_github_repo_with_exclusion_check(
        store,
        slug="smartdock",
        active_excluded_boards=set(),
        actor="owner",
        reason="cutover",
        expected_version=1,
    )
    assert st_err == 409
    assert err_body["code"] == "sync_exclusion_missing"

    st_ok, ok_body = wb.enable_github_repo_with_exclusion_check(
        store,
        slug="smartdock",
        active_excluded_boards={38},
        actor="owner",
        reason="cutover",
        expected_version=1,
    )
    assert st_ok == 200 and ok_body["enabled"] is True


def test_seed_claims_wave1_smartdock_prevents_duplicate_claim() -> None:
    wb = _load_wb()
    store = cs.InMemoryIntakeConfigStore()
    store.upsert("smartdock", {"repo": "COPUR/SmartDock", "source": "github", "board_number": 38, "chief": "PLT"}, actor="owner")
    ledger = gh.ClaimLedger()
    wave1 = [
        {"id": f"SMD-{n}", "title": f"SMD-{n}", "body": "Blocked by: none", "author": "owner"}
        for n in range(10, 17)
    ]

    # Viewer denied (403)
    assert wb.handle_seed_claims(store, ledger, slug="smartdock", items=wave1, actor="viewer", role="viewer", csrf_valid=True)[0] == 403
    # Owner + CSRF seeds all 7
    st1, b1 = wb.handle_seed_claims(store, ledger, slug="smartdock", items=wave1, actor="owner", role="owner", csrf_valid=True)
    assert st1 == 200 and b1["seeded"] == 7

    # Repeat seed is idempotent
    st2, b2 = wb.handle_seed_claims(store, ledger, slug="smartdock", items=wave1, actor="owner", role="owner", csrf_valid=True)
    assert st2 == 200 and b2["seeded"] == 0 and b2["already_claimed"] == 7

    # Polling board 38 returns already_claimed for all 7
    src = gh.GitHubSource(
        board_fetcher=lambda _b, _c: {"redacted": False, "status_options": ["Ready"], "items": [{**it, "status": "Ready"} for it in wave1]},
        ledger=ledger,
    )
    res = src.poll_repo({"slug": "smartdock", "repo": "COPUR/SmartDock", "enabled": True, "board_number": 38, "ready_status": "Ready"})
    assert res["claimed"] == []
    assert len(res["already_claimed"]) == 7


def test_github_sink_masks_credentials_in_outbound_payload() -> None:
    wb = _load_wb()
    issue_writes: list[dict[str, Any]] = []
    sink = wb.GitHubSink(
        board_writer=lambda **_kw: None,
        issue_writer=lambda **kw: issue_writes.append(kw),
    )
    fake_tok = "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8"
    sink.emit(
        {"repo": "COPUR/SmartDock", "board_number": 38, "app_credential_ref": "cred-app"},
        item_id="SMD-24",
        state="blocked",
        note=f"Gate blocked with leaked {fake_tok}",
        issue_number=24,
    )
    assert len(issue_writes) == 1
    assert fake_tok not in issue_writes[0]["comment"]
