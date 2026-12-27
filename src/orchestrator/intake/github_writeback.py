"""GitHub write-back sink, zero-Kaneo guard, sync exclusions, and wave-1 claim seeding.

Trace: UC-PLT-135 / PLT-FS-86 / PLT-F185 (PLT-252).
"""

from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence, TypeVar

from orchestrator.mask import mask

T = TypeVar("T")

STATUS_MAP: dict[str, str] = {
    "claimed": "In Progress",
    "in_progress": "In Progress",
    "in_review": "In Review",
    "blocked": "Blocked",
    "done": "Done",
}


class ZeroKaneoGuardError(RuntimeError):
    """Raised when a Kaneo I/O operation is attempted for a GitHub-source repository."""


def guard_zero_kaneo(source: str, op_name: str, fn: Callable[[], T]) -> T:
    """Block any Kaneo read or write when the repository source is github."""
    if str(source).strip().lower() == "github":
        raise ZeroKaneoGuardError(f"Kaneo I/O '{op_name}' is forbidden for github-source repos")
    return fn()


class GitHubSink:
    """Write-back sink for GitHub Projects v2 status/PR fields and issue comments."""

    def __init__(
        self,
        *,
        board_writer: Callable[..., Any],
        issue_writer: Callable[..., Any],
    ) -> None:
        self._board_writer = board_writer
        self._issue_writer = issue_writer

    def emit(
        self,
        cfg: Mapping[str, Any],
        *,
        item_id: str,
        state: str,
        pr_link: str = "",
        merge_sha: str = "",
        note: str = "",
        issue_number: int | None = None,
    ) -> dict[str, Any]:
        norm_state = str(state).strip().lower()
        if norm_state == "done" and not str(merge_sha or "").strip():
            return {"ok": False, "code": "pr_not_merged", "item_id": item_id}

        status = STATUS_MAP.get(norm_state, state)
        safe_pr_link = mask(pr_link) if pr_link else ""
        safe_note = mask(note) if note else ""

        self._board_writer(
            repo=cfg.get("repo", ""),
            board_number=cfg.get("board_number"),
            item_id=item_id,
            status=status,
            pr_link=safe_pr_link,
            cred_ref=cfg.get("project_credential_ref", ""),
        )

        if issue_number is not None:
            comment = safe_note or f"{item_id}: {status}"
            self._issue_writer(
                repo=cfg.get("repo", ""),
                issue_number=issue_number,
                status=status,
                comment=mask(comment),
                cred_ref=cfg.get("app_credential_ref", ""),
            )

        return {"ok": True, "item_id": item_id, "status": status}


def handle_sync_exclusions(store: Any) -> tuple[int, dict[str, Any]]:
    """Return all github-source boards that must be excluded from Kaneo-to-GitHub sync."""
    exclusions: list[dict[str, Any]] = []
    for cfg in store.list_all():
        if str(cfg.get("source") or "").strip().lower() == "github":
            exclusions.append(
                {
                    "slug": cfg.get("slug", ""),
                    "repo": cfg.get("repo", ""),
                    "board_number": cfg.get("board_number"),
                }
            )
    return 200, {"exclusions": exclusions}


def enable_github_repo_with_exclusion_check(
    store: Any,
    *,
    slug: str,
    active_excluded_boards: set[int],
    actor: str,
    reason: str,
    expected_version: int,
) -> tuple[int, dict[str, Any]]:
    """Enable a github-source repo only when its board is actively excluded from Kaneo sync."""
    cfg = store.get(slug)
    board_number = cfg.get("board_number")
    if str(cfg.get("source") or "").strip().lower() == "github" and board_number not in active_excluded_boards:
        return 409, {"code": "sync_exclusion_missing", "board_number": board_number}

    updated = store.set_state(
        slug,
        enabled=True,
        actor=actor,
        reason=reason,
        expected_version=expected_version,
    )
    return 200, updated


def handle_seed_claims(
    store: Any,
    ledger: Any,
    *,
    slug: str,
    items: Sequence[Mapping[str, Any]],
    actor: str,
    role: str,
    csrf_valid: bool,
) -> tuple[int, dict[str, Any]]:
    """Owner-only, CSRF-protected idempotent seeding of wave-1 claims into ClaimLedger."""
    if role != "owner" or not csrf_valid:
        return 403, {"code": "forbidden"}

    store.get(slug)
    seeded = 0
    already_claimed = 0
    for item in items:
        outcome, _rec = ledger.claim(slug, item)
        if outcome == "claimed":
            seeded += 1
        else:
            already_claimed += 1

    return 200, {
        "slug": slug,
        "actor": actor,
        "seeded": seeded,
        "already_claimed": already_claimed,
    }
