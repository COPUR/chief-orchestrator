"""PLT-750 (UC-PLT-750): GitHub Issues SourcePort adapter with public-repo trust policy, claim ledger, and dry-run preview.

Fail-closed trust enforcement: on public repos, only explicitly trusted actors may author or apply
the ready label. Untrusted items are refused and recorded in the refusal ledger without drafting orders.
Dry-run preview evaluates candidates with zero claim ledger or refusal ledger side effects.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping

from ..ports import PollResult, SourcePort, register_source

TEMPORAL_NAMESPACE = "agentops"
_CARD_KEY_RE = re.compile(r"\b([A-Z]{2,8}-\d+)\b")
_BLOCKER_LINE_RE = re.compile(r"(?im)^\s*(?:blocked\s+by|depends\s+on)\s*:?\s*(.+)$")
_ISSUE_NUM_RE = re.compile(r"#(\d+)")


def _now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def derive_card_key(issue: Mapping[str, Any]) -> str:
    """Extract explicit card key from issue title/body, else fallback to GH-<number>."""
    title = str(issue.get("title") or "")
    m = _CARD_KEY_RE.search(title)
    if m:
        return m.group(1)
    num = int(issue.get("number") or 0)
    return f"GH-{num}"


def compute_content_sha256(item: Mapping[str, Any]) -> str:
    core = {
        "number": int(item.get("number") or 0),
        "title": str(item.get("title") or ""),
        "body": str(item.get("body") or ""),
    }
    return hashlib.sha256(json.dumps(core, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def parse_declared_blockers(body: str) -> list[str]:
    """Parse declared blocker issue numbers from 'Blocked by:' / 'Depends on' lines."""
    found: list[str] = []
    for m in _BLOCKER_LINE_RE.finditer(body or ""):
        for num in _ISSUE_NUM_RE.findall(m.group(1)):
            if num not in found:
                found.append(num)
    return found


def evaluate_ready_label_trust(
    issue: Mapping[str, Any],
    events: list[Mapping[str, Any]],
    *,
    ready_label: str,
    public_repo: bool,
    trusted_actors: set[str],
) -> tuple[bool, str, str]:
    """Evaluate fail-closed trust policy for an issue on public or private repos.

    Returns (trusted, actor_login, reason).
    """
    author = str(((issue.get("user") or {}) if isinstance(issue.get("user"), Mapping) else {}).get("login") or "").strip().lower()
    if not public_repo:
        return True, author or "private-member", "private_repo"

    trusted = {a.strip().lower() for a in trusted_actors if a.strip()}
    if not trusted:
        return False, author or "unknown", "public_repo_empty_trusted_actors"

    if author not in trusted:
        return False, author or "unknown", "untrusted_issue_author"

    label_events = [
        ev
        for ev in (events or [])
        if str(ev.get("event") or "").lower() == "labeled"
        and str(((ev.get("label") or {}) if isinstance(ev.get("label"), Mapping) else {}).get("name") or "") == ready_label
    ]
    if label_events:
        latest = label_events[-1]
        labeler = str(((latest.get("actor") or {}) if isinstance(latest.get("actor"), Mapping) else {}).get("login") or "").strip().lower()
        if labeler not in trusted:
            return False, labeler or "unknown", "untrusted_ready_labeler"

    return True, author, "trusted"


class GitHubHTTPClient:
    """Read-only GitHub Issues REST client authenticated via credential ref."""

    def __init__(
        self,
        *,
        base_url: str = "https://api.github.com",
        secret_reader: Callable[[str], str] | None = None,
        timeout_s: int = 15,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._secret_reader = secret_reader or (lambda _ref: "")
        self._timeout_s = timeout_s

    def _get_json(self, path: str, cred_ref: str) -> Any:
        token = self._secret_reader(cred_ref) if cred_ref else ""
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "chief-orchestrator"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(f"{self._base_url}{path}", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def list_open_issues(self, repo: str, ready_label: str, cred_ref: str) -> list[dict[str, Any]]:
        q = urllib.parse.urlencode({"state": "open", "labels": ready_label, "per_page": 100})
        data = self._get_json(f"/repos/{repo}/issues?{q}", cred_ref)
        return [dict(x) for x in (data or []) if isinstance(x, Mapping)]

    def list_issue_events(self, repo: str, issue_number: int, cred_ref: str) -> list[dict[str, Any]]:
        data = self._get_json(f"/repos/{repo}/issues/{int(issue_number)}/events?per_page=100", cred_ref)
        return [dict(x) for x in (data or []) if isinstance(x, Mapping)]


class InMemoryClaimLedger:
    """In-memory idempotent claim ledger + refusal ledger (zero Redis)."""

    def __init__(self) -> None:
        self._claims: dict[tuple[str, str], dict[str, Any]] = {}
        self._refusals: list[dict[str, Any]] = []

    def claim(self, repo_slug: str, issue: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        item_id = f"github:{repo_slug}#{int(issue.get('number') or 0)}"
        key = (repo_slug, item_id)
        if key in self._claims:
            return "already_claimed", dict(self._claims[key])
        card_key = derive_card_key(issue)
        rec = {
            "repo_slug": repo_slug,
            "source_item_id": item_id,
            "issue_number": int(issue.get("number") or 0),
            "card_key": card_key,
            "content_sha256": compute_content_sha256(issue),
            "workflow_id": f"/{repo_slug}/github-intake/{card_key.lower()}/v01",
            "namespace": TEMPORAL_NAMESPACE,
            "claimed_at": _now_utc(),
        }
        self._claims[key] = rec
        return "claimed", dict(rec)

    def record_refusal(self, repo_slug: str, issue_number: int, card_key: str, actor: str, reason: str) -> dict[str, Any]:
        rec = {
            "repo_slug": repo_slug,
            "issue_number": int(issue_number),
            "card_key": card_key,
            "actor": actor,
            "reason": reason,
            "recorded_at": _now_utc(),
        }
        self._refusals.append(rec)
        return dict(rec)

    def list_claims(self, repo_slug: str) -> list[dict[str, Any]]:
        return [dict(v) for (slug, _), v in sorted(self._claims.items()) if slug == repo_slug]

    def list_refusals(self, repo_slug: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._refusals if r["repo_slug"] == repo_slug]


@register_source("github")
class GitHubSource(SourcePort):
    """GitHub Issues intake SourcePort adapter (excludes PRs; fail-closed trust on public repos)."""

    name = "github"
    supports_poll = True
    supports_webhook = False

    def __init__(
        self,
        ctx: Any = None,
        options: dict | None = None,
        instance: str = "",
        *,
        client: GitHubHTTPClient | None = None,
        ledger: Any | None = None,
    ) -> None:
        super().__init__(ctx, options or {}, instance or "github")
        self._client = client or GitHubHTTPClient()
        self._ledger = ledger if ledger is not None else InMemoryClaimLedger()

    def poll(self, cursor: Any) -> PollResult:
        return PollResult(items=[], next_cursor=cursor)

    def _evaluate_repo(self, cfg: Mapping[str, Any], *, persist: bool) -> dict[str, Any]:
        slug = str(cfg.get("slug") or "").strip().lower()
        repo = str(cfg.get("repo") or "").strip()
        ready_label = str(cfg.get("ready_label") or "ready-for-agent").strip()
        cred_ref = str(cfg.get("app_credential_ref") or "").strip()
        public_repo = bool(cfg.get("public_repo", False))
        trusted = {str(a).strip().lower() for a in (cfg.get("trusted_actors") or []) if str(a).strip()}

        raw_issues = self._client.list_open_issues(repo, ready_label, cred_ref)
        claimed: list[dict[str, Any]] = []
        already_claimed: list[dict[str, Any]] = []
        refused: list[dict[str, Any]] = []

        for issue in raw_issues:
            # GitHub's /issues endpoint includes pull requests; exclude them.
            if "pull_request" in issue:
                continue
            num = int(issue.get("number") or 0)
            card_key = derive_card_key(issue)
            events = self._client.list_issue_events(repo, num, cred_ref) if public_repo else []
            ok, actor, reason = evaluate_ready_label_trust(
                issue,
                events,
                ready_label=ready_label,
                public_repo=public_repo,
                trusted_actors=trusted,
            )
            if not ok:
                if persist:
                    rec = self._ledger.record_refusal(slug, num, card_key, actor, reason)
                else:
                    rec = {"repo_slug": slug, "issue_number": num, "card_key": card_key, "actor": actor, "reason": reason}
                refused.append(rec)
                continue

            if persist:
                status, rec = self._ledger.claim(slug, issue)
                if status == "claimed":
                    claimed.append({**rec, "title": issue.get("title", ""), "body": issue.get("body", ""), "blockers": parse_declared_blockers(str(issue.get("body") or ""))})
                else:
                    already_claimed.append(rec)
            else:
                claimed.append(
                    {
                        "repo_slug": slug,
                        "issue_number": num,
                        "card_key": card_key,
                        "content_sha256": compute_content_sha256(issue),
                        "blockers": parse_declared_blockers(str(issue.get("body") or "")),
                    }
                )

        if not persist:
            return {
                "dry_run": True,
                "repo_slug": slug,
                "repo": repo,
                "would_claim": claimed,
                "would_refuse": refused,
            }
        return {
            "dry_run": False,
            "repo_slug": slug,
            "repo": repo,
            "claimed": claimed,
            "already_claimed": already_claimed,
            "refused": refused,
        }

    def poll_repo(self, cfg: Mapping[str, Any]) -> dict[str, Any]:
        return self._evaluate_repo(cfg, persist=True)

    def dry_run_repo(self, cfg: Mapping[str, Any]) -> dict[str, Any]:
        return self._evaluate_repo(cfg, persist=False)
