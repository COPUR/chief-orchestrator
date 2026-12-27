"""Autonomous Gate B evaluation, squash-merge, idempotent decision store, and report-only notifications.

Trace: UC-PLT-59 / PLT-FS-11 / PLT-F92 (PLT-162).
Schedule: gate-b-automerge-sweep (namespace agentops, queue chief-plt, every 5 min, overlap SKIP).
WorkflowIdPattern: /plt/gate-b-automerge/orchestrator-gate-b-reporting/mvp-1/auto-gate-merge-and-report/v01/<activity>
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
from typing import Any, Callable

from . import mergegates as MG
from .mask import mask

SCHEDULE_ID = "gate-b-automerge-sweep"
WORKFLOW_ID_PATTERN = "/plt/gate-b-automerge/orchestrator-gate-b-reporting/mvp-1/auto-gate-merge-and-report/v01/{activity}"
TSI_TZ = dt.timezone(dt.timedelta(hours=3), name="TSİ")


def _now_tsi() -> str:
    return dt.datetime.now(TSI_TZ).isoformat(timespec="seconds")


class GateBDecisionStore:
    """Idempotent decision store keyed by (repo, pr_number, head_sha)."""

    def __init__(self, path: str | pathlib.Path):
        self.path = pathlib.Path(os.path.expanduser(str(path)))

    @staticmethod
    def key(repo: str, pr_number: int, head_sha: str) -> str:
        return f"{repo}#{int(pr_number)}@{head_sha}"

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def get(self, repo: str, pr_number: int, head_sha: str) -> dict[str, Any] | None:
        return self._load().get(self.key(repo, pr_number, head_sha))

    def put(self, repo: str, pr_number: int, head_sha: str, record: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = self._load()
        data[self.key(repo, pr_number, head_sha)] = record
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)


def _format_report(action: str, repo: str, pr_number: int, card_key: str, head_sha: str, blocking: list[str], extra: str = "") -> str:
    body = (
        f"[GATE-B {action.upper()}] repo={repo} pr=#{pr_number} card={card_key} "
        f"sha={head_sha} blocking={blocking} {extra} at={_now_tsi()}"
    ).strip()
    return mask(body)


def evaluate_and_execute_gate_b(
    *,
    repo: str,
    pr_number: int,
    head_sha: str,
    card_key: str,
    owning_chief: str,
    ci: dict[str, Any],
    tdd: dict[str, Any],
    sec: dict[str, Any],
    pol: dict[str, Any],
    mergeable: bool,
    store: GateBDecisionStore,
    head_sha_fetcher: Callable[[str, int], str],
    squash_merger: Callable[[str, int, str], dict[str, Any]],
    telegram_sender: Callable[[str], Any] | None = None,
    kaneo_commenter: Callable[[str, str], Any] | None = None,
    pr_commenter: Callable[[str, int, str], Any] | None = None,
    fix_router: Callable[[str, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Evaluate Gate B autonomously, squash-merge iff all gates green on exact head SHA, and send report-only notifications."""
    existing = store.get(repo, pr_number, head_sha)
    if existing is not None:
        return {**existing, "action": "idempotent_replay"}

    gates = MG.gate_b_automerge_gates(ci, tdd, sec, pol, mergeable=mergeable)
    blockers = MG.blocking(gates)

    if blockers:
        detail = mask(str(ci.get("detail") or ""))
        report = _format_report("blocked", repo, pr_number, card_key, head_sha, blockers, extra=detail)
        record = {
            "action": "blocked",
            "repo": repo,
            "pr_number": pr_number,
            "card_key": card_key,
            "head_sha": head_sha,
            "gates": gates,
            "blocking": blockers,
            "timestamp_tsi": _now_tsi(),
        }
        store.put(repo, pr_number, head_sha, record)
        if telegram_sender is not None:
            telegram_sender(report)
        if kaneo_commenter is not None:
            kaneo_commenter(card_key, report)
        if pr_commenter is not None:
            pr_commenter(repo, pr_number, report)
        if fix_router is not None:
            fix_router(owning_chief, {"card_key": card_key, "repo": repo, "pr_number": pr_number, "head_sha": head_sha, "blocking": blockers})
        return record

    # Re-check head SHA immediately before merging; any new commit aborts merge
    live_sha = head_sha_fetcher(repo, pr_number)
    if live_sha != head_sha:
        return {
            "action": "head_sha_drifted",
            "repo": repo,
            "pr_number": pr_number,
            "expected_sha": head_sha,
            "live_sha": live_sha,
        }

    merge_res = squash_merger(repo, pr_number, head_sha)
    merge_sha = str((merge_res or {}).get("merge_sha") or head_sha)
    report = _format_report("merged", repo, pr_number, card_key, head_sha, [], extra=f"merge_sha={merge_sha}")
    record = {
        "action": "merged",
        "repo": repo,
        "pr_number": pr_number,
        "card_key": card_key,
        "head_sha": head_sha,
        "merge_sha": merge_sha,
        "gates": gates,
        "blocking": [],
        "timestamp_tsi": _now_tsi(),
    }
    store.put(repo, pr_number, head_sha, record)
    if telegram_sender is not None:
        telegram_sender(report)
    if kaneo_commenter is not None:
        kaneo_commenter(card_key, report)
    if pr_commenter is not None:
        pr_commenter(repo, pr_number, report)
    return record


def evaluate_repo_ratchet_gate(
    *,
    store,
    slug: str,
    card_key: str,
    bundle_pct: float,
    module_pcts: dict[str, float],
    added_exclusions: int = 0,
    ratchet: dict | None = None,
    merged: bool = False,
) -> dict:
    """Evaluate per-repo coverage gate and auto-disable terminal ratchet in config_store on merge (PLT-251)."""
    from orchestrator.intake.github_handoff import evaluate_coverage_with_ratchet, retire_ratchet_on_terminal_merge

    verdict = evaluate_coverage_with_ratchet(
        card_key=card_key,
        bundle_pct=bundle_pct,
        module_pcts=module_pcts,
        added_exclusions=added_exclusions,
        ratchet=ratchet,
    )
    ratchet_disabled = False
    if verdict["ok"] and merged and ratchet and ratchet.get("active") and card_key == ratchet.get("terminal_card"):
        retire_ratchet_on_terminal_merge(store, slug=slug, card_key=card_key, ratchet=ratchet, actor="gate-b")
        ratchet_disabled = True
    return {**verdict, "ratchet_disabled": ratchet_disabled}


def guard_kaneo_io(source: str, op_name: str, fn):
    """Block any Kaneo I/O when repository source is github (PLT-252)."""
    from orchestrator.intake.github_writeback import guard_zero_kaneo

    return guard_zero_kaneo(source, op_name, fn)
