"""GitHub Projects v2 and Issues intake source adapter, public-repo trust policy, claim ledger, and dry-run preview.

Trace: UC-PLT-133 / PLT-FS-84 / PLT-F183 (PLT-250).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any, Callable, Mapping

TEMPORAL_NAMESPACE = "agentops"
_BLOCKER_LINE_RE = re.compile(r"(?im)^\s*(?:-\s*)?Blocked\s+by\s*:\s*(.+)$")
_CARD_REF_RE = re.compile(r"\b[A-Z]{2,8}-\d+\b")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not str(ts).strip():
        return None
    return datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))


def compute_content_sha256(item: Mapping[str, Any]) -> str:
    """Hash inert structured item fields (never comments) for idempotent claim & drift detection."""
    payload = {
        "id": str(item.get("id") or ""),
        "title": str(item.get("title") or ""),
        "body": str(item.get("body") or ""),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def parse_declared_blockers(body: str) -> list[str]:
    """Parse declared 'Blocked by:' card references from item body."""
    refs: list[str] = []
    for m in _BLOCKER_LINE_RE.finditer(body or ""):
        val = m.group(1).strip()
        if val.lower() in ("none", "n/a", "-", ""):
            continue
        for ref in _CARD_REF_RE.findall(val):
            if ref not in refs:
                refs.append(ref)
    return refs


def evaluate_trust_policy(item: Mapping[str, Any], cfg: Mapping[str, Any]) -> str | None:
    """Return None if trusted, else a refusal reason code. Comments are never read."""
    allowlist = {str(a).strip().lower() for a in (cfg.get("allowlist") or ("owner",))}
    allowlist.add("owner")
    author = str(item.get("author") or "").strip().lower()
    if author in allowlist:
        return None

    trust_label = str(cfg.get("trust_label") or "").strip()
    labels = {str(l).strip() for l in (item.get("labels") or ())}
    if not trust_label or trust_label not in labels:
        return "refused_untrusted_author"

    applied_by = str(item.get("trust_label_applied_by") or "").strip().lower()
    if applied_by not in allowlist:
        return "refused_untrusted_author"

    edited_at = _parse_iso(item.get("edited_at"))
    applied_at = _parse_iso(item.get("trust_label_applied_at"))
    if edited_at is not None and applied_at is not None and edited_at > applied_at:
        return "refused_edited_after_trust_label"
    return None


class ClaimLedger:
    """Idempotent claim and refusal ledger keyed by (repo_slug, source_item_id)."""

    def __init__(self) -> None:
        self.claims: dict[tuple[str, str], dict[str, Any]] = {}
        self.refusals: list[dict[str, Any]] = []

    def claim(self, repo_slug: str, item: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        item_id = str(item["id"])
        key = (repo_slug, item_id)
        sha = compute_content_sha256(item)
        if key in self.claims:
            return "already_claimed", dict(self.claims[key])
        wf_id = f"gh-intake-{repo_slug}-{item_id}-{sha[:12]}"
        rec = {
            "repo_slug": repo_slug,
            "source_item_id": item_id,
            "content_sha256": sha,
            "workflow_id": wf_id,
            "namespace": TEMPORAL_NAMESPACE,
            "claimed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self.claims[key] = rec
        return "claimed", dict(rec)

    def record_refusal(self, repo_slug: str, item: Mapping[str, Any], reason: str) -> dict[str, Any]:
        rec = {
            "repo_slug": repo_slug,
            "source_item_id": str(item.get("id") or ""),
            "author": str(item.get("author") or ""),
            "reason": reason,
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self.refusals.append(rec)
        return dict(rec)


class GitHubSource:
    """GitHub Projects v2 and optional Issues intake adapter."""

    def __init__(
        self,
        *,
        board_fetcher: Callable[[int, str], dict[str, Any]] | None = None,
        issue_fetcher: Callable[[str, str, str], list[dict[str, Any]]] | None = None,
        blocker_checker: Callable[[str, str, str], bool] | None = None,
        ledger: ClaimLedger | None = None,
    ) -> None:
        self._board_fetcher = board_fetcher
        self._issue_fetcher = issue_fetcher
        self._blocker_checker = blocker_checker or (lambda _r, _ref, _c: True)
        self.ledger = ledger or ClaimLedger()

    def poll_repo(self, cfg: Mapping[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
        slug = str(cfg.get("slug") or "")
        repo = str(cfg.get("repo") or "")
        if not dry_run and not bool(cfg.get("enabled", False)):
            return {"claimed": [], "already_claimed": [], "refused": [], "error": "repo_disabled"}

        candidates: list[dict[str, Any]] = []
        board_num = cfg.get("board_number")
        ready_status = str(cfg.get("ready_status") or "").strip()
        proj_cred = str(cfg.get("project_credential_ref") or "").strip()
        app_cred = str(cfg.get("app_credential_ref") or "").strip()

        if board_num is not None and self._board_fetcher is not None:
            board = self._board_fetcher(int(board_num), proj_cred)
            if board.get("redacted"):
                return {"claimed": [], "already_claimed": [], "refused": [], "error": "board_redacted_fail_closed"}
            options = set(board.get("status_options") or ())
            if ready_status and ready_status in options:
                for it in board.get("items") or ():
                    if str(it.get("status") or "") == ready_status:
                        candidates.append(dict(it))

        if bool(cfg.get("issues_enabled", False)) and self._issue_fetcher is not None:
            ready_label = str(cfg.get("ready_label") or "").strip()
            if ready_label:
                for it in self._issue_fetcher(repo, ready_label, app_cred) or ():
                    if ready_label in (it.get("labels") or ()):
                        candidates.append(dict(it))

        claimed: list[dict[str, Any]] = []
        already_claimed: list[str] = []
        refused: list[dict[str, Any]] = []

        for item in candidates:
            trust_err = evaluate_trust_policy(item, cfg)
            if trust_err is not None:
                ref = (
                    {"repo_slug": slug, "source_item_id": str(item.get("id") or ""), "reason": trust_err}
                    if dry_run
                    else self.ledger.record_refusal(slug, item, trust_err)
                )
                refused.append(ref)
                continue

            blockers = parse_declared_blockers(str(item.get("body") or ""))
            if any(not self._blocker_checker(repo, b, app_cred) for b in blockers):
                ref = (
                    {"repo_slug": slug, "source_item_id": str(item.get("id") or ""), "reason": "refused_unmerged_blocker"}
                    if dry_run
                    else self.ledger.record_refusal(slug, item, "refused_unmerged_blocker")
                )
                refused.append(ref)
                continue

            if dry_run:
                sha = compute_content_sha256(item)
                claimed.append(
                    {
                        "repo_slug": slug,
                        "source_item_id": str(item["id"]),
                        "content_sha256": sha,
                        "workflow_id": f"gh-intake-{slug}-{item['id']}-{sha[:12]}",
                        "namespace": TEMPORAL_NAMESPACE,
                    }
                )
            else:
                outcome, rec = self.ledger.claim(slug, item)
                if outcome == "already_claimed":
                    already_claimed.append(rec["source_item_id"])
                else:
                    claimed.append(rec)

        return {"claimed": claimed, "already_claimed": already_claimed, "refused": refused, "error": None}


def handle_dry_run_endpoint(
    store: Any,
    source: GitHubSource,
    *,
    slug: str,
    role: str,
) -> tuple[int, dict[str, Any]]:
    """Side-effect-free POST /api/intake/config/repos/{slug}/dry-run preview (viewer+ allowed, works while disabled)."""
    if role.strip().lower() not in ("owner", "viewer"):
        return 403, {"code": "forbidden"}
    cfg = store.get(slug)
    if cfg is None:
        return 404, {"code": "not_found"}
    preview_cfg = {**cfg, "ready_status": cfg.get("ready_status") or "Ready"}
    res = source.poll_repo(preview_cfg, dry_run=True)
    return 200, {"would_claim": res["claimed"], "refused": res["refused"], "error": res["error"]}
