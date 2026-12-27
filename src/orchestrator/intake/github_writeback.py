"""GitHub Issues write-back SinkPort, zero-Kaneo guard, and idempotent SmartDock cutover seeding.

Trace: UC-PLT-135 / PLT-FS-86 / PLT-F185 (PLT-252, Issues-only v2).
"""

from __future__ import annotations

import json
from typing import Any, Callable, Mapping, Sequence, TypeVar
import urllib.request

from orchestrator.intake.ports import SinkPort, register_sink
from orchestrator.mask import mask

T = TypeVar("T")

SMARTDOCK_PROJECT_URL = "https://github.com/users/COPUR/projects/38"
DEFAULT_STATUS_LABELS: dict[str, str] = {
    "claimed": "agent-claimed",
    "in_progress": "agent-in-progress",
    "blocked": "agent-blocked",
}


class ZeroKaneoGuardError(RuntimeError):
    """Raised when a Kaneo I/O operation is attempted for a GitHub-source repository."""


def guard_zero_kaneo(source: str, op_name: str, fn: Callable[[], T]) -> T:
    """Block any Kaneo read or write when the repository source is github."""
    if str(source).strip().lower() == "github":
        raise ZeroKaneoGuardError(f"Kaneo I/O '{op_name}' is forbidden for github-source repos")
    return fn()


class GitHubWriteHTTPClient:
    """Real GitHub Issues REST write-back client authenticated solely via app_credential_ref."""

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

    def _req(self, method: str, path: str, cred_ref: str, body: dict[str, Any] | None = None) -> Any:
        token = self._secret_reader(cred_ref) if cred_ref else ""
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "chief-orchestrator"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{self._base_url}{path}", data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def get_issue(self, repo: str, issue_number: int, cred_ref: str) -> dict[str, Any]:
        return dict(self._req("GET", f"/repos/{repo}/issues/{int(issue_number)}", cred_ref) or {})

    def list_issues(self, repo: str, cred_ref: str) -> list[dict[str, Any]]:
        raw = self._req("GET", f"/repos/{repo}/issues?state=all&per_page=100", cred_ref)
        return [it for it in (raw or []) if isinstance(it, dict)]

    def create_issue(self, repo: str, *, title: str, body: str, labels: list[str], cred_ref: str) -> dict[str, Any]:
        return dict(
            self._req(
                "POST",
                f"/repos/{repo}/issues",
                cred_ref,
                {"title": mask(title), "body": mask(body), "labels": list(labels)},
            )
            or {}
        )

    def patch_issue(self, repo: str, issue_number: int, payload: dict[str, Any], cred_ref: str) -> dict[str, Any]:
        return dict(self._req("PATCH", f"/repos/{repo}/issues/{int(issue_number)}", cred_ref, payload) or {})

    def list_comments(self, repo: str, issue_number: int, cred_ref: str) -> list[dict[str, Any]]:
        raw = self._req("GET", f"/repos/{repo}/issues/{int(issue_number)}/comments", cred_ref)
        return [c for c in (raw or []) if isinstance(c, dict)]

    def create_comment(self, repo: str, issue_number: int, body: str, cred_ref: str) -> dict[str, Any]:
        return dict(
            self._req("POST", f"/repos/{repo}/issues/{int(issue_number)}/comments", cred_ref, {"body": mask(body)})
            or {}
        )

    def patch_comment(self, repo: str, comment_id: int, body: str, cred_ref: str) -> dict[str, Any]:
        return dict(
            self._req("PATCH", f"/repos/{repo}/issues/comments/{int(comment_id)}", cred_ref, {"body": mask(body)})
            or {}
        )


@register_sink("github")
class GitHubSink(SinkPort):
    """GitHub Issues SinkPort: single active agent label, 1 edited marker comment, post-merge completed close."""

    name = "github"
    accepts = ("status", "report")
    local_only = False

    def __init__(
        self,
        ctx: Any = None,
        options: dict | None = None,
        instance: str = "",
        *,
        http_client: GitHubWriteHTTPClient | None = None,
    ) -> None:
        if ctx is not None:
            super().__init__(ctx, options or {}, instance=instance)
        else:
            self.ctx, self.instance, self.options = None, instance or self.name, dict(options or {})
        self._client = http_client or GitHubWriteHTTPClient()

    def render(self, payload: dict) -> dict:
        return {"target": payload.get("repo", ""), "body": mask(str(payload.get("note") or ""))}

    def deliver(self, payload: dict, rendered: dict) -> dict:
        return self.emit(
            payload.get("cfg", {}),
            item_id=str(payload.get("item_id", "")),
            issue_number=int(payload.get("issue_number", 0)),
            state=str(payload.get("state", "")),
            pr_link=str(payload.get("pr_link", "")),
            merge_sha=str(payload.get("merge_sha", "")),
            note=rendered.get("body", ""),
        )

    def emit(
        self,
        cfg: Mapping[str, Any],
        *,
        item_id: str,
        issue_number: int,
        state: str,
        pr_link: str = "",
        merge_sha: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        norm_state = str(state).strip().lower()
        if norm_state == "done" and not str(merge_sha or "").strip():
            return {"ok": False, "code": "pr_not_merged", "item_id": item_id}

        repo = str(cfg.get("repo") or "")
        cred_ref = str(cfg.get("app_credential_ref") or "")
        ready_label = str(cfg.get("ready_label") or "ready-for-agent")
        status_labels = dict(DEFAULT_STATUS_LABELS)
        if isinstance(cfg.get("status_labels"), Mapping):
            status_labels.update({str(k): str(v) for k, v in cfg["status_labels"].items()})

        managed_labels = {ready_label, *status_labels.values()}
        current = self._client.get_issue(repo, issue_number, cred_ref)
        raw_labels = current.get("labels") or []
        preserved = [
            (l["name"] if isinstance(l, Mapping) else str(l))
            for l in raw_labels
            if (l["name"] if isinstance(l, Mapping) else str(l)) not in managed_labels
        ]

        if norm_state == "done":
            self._client.patch_issue(
                repo,
                issue_number,
                {"state": "closed", "state_reason": "completed", "labels": preserved},
                cred_ref,
            )
            return {"ok": True, "item_id": item_id, "state": "closed", "state_reason": "completed"}

        target_label = status_labels.get(norm_state)
        new_labels = [*preserved, target_label] if target_label else preserved
        self._client.patch_issue(repo, issue_number, {"labels": new_labels}, cred_ref)

        if pr_link or note:
            marker = f"<!-- chief-pr-status:{item_id} -->"
            parts = [marker]
            if pr_link:
                parts.append(f"PR: {mask(pr_link)}")
            if note:
                parts.append(mask(note))
            comment_body = "\n".join(parts)

            existing_comments = self._client.list_comments(repo, issue_number, cred_ref)
            found = next((c for c in existing_comments if marker in str(c.get("body") or "")), None)
            if found is not None:
                self._client.patch_comment(repo, int(found["id"]), comment_body, cred_ref)
            else:
                self._client.create_comment(repo, issue_number, comment_body, cred_ref)

        return {"ok": True, "item_id": item_id, "label": target_label}


def run_smartdock_cutover_seed(
    *,
    cards: Sequence[Mapping[str, Any]],
    client: GitHubWriteHTTPClient,
    ledger: Any,
    repo: str,
    slug: str,
    cred_ref: str,
    apply: bool = False,
) -> dict[str, Any]:
    """One-time SmartDock cutover seed: dry-run by default; --apply creates 1 issue/open card, 0 dupes."""
    open_cards = [c for c in cards if not c.get("done")]
    if not apply:
        return {
            "dry_run": True,
            "planned_issues": [str(c["card_key"]) for c in open_cards],
            "created_issues": 0,
            "seeded_claims": 0,
        }

    existing_issues = client.list_issues(repo, cred_ref)
    created_issues = 0
    seeded_claims = 0

    for card in open_cards:
        key = str(card["card_key"])
        marker = f"<!-- chief-cutover-seed:{key} -->"
        match = next((iss for iss in existing_issues if marker in str(iss.get("body") or "")), None)
        if match is None:
            labels: list[str] = []
            if card.get("pr_url"):
                labels = ["agent-in-progress"]
            elif card.get("held"):
                labels = ["agent-blocked"]
            body = f"{card.get('body', '')}\n\nBoard: {SMARTDOCK_PROJECT_URL}\n{marker}"
            iss = client.create_issue(
                repo,
                title=str(card.get("title") or key),
                body=body,
                labels=labels,
                cred_ref=cred_ref,
            )
            existing_issues.append(iss)
            created_issues += 1
            issue_num = int(iss["number"])
        else:
            issue_num = int(match["number"])

        if card.get("pr_url") or card.get("held"):
            outcome, _rec = ledger.claim(
                slug,
                {"number": issue_num, "title": str(card.get("title") or key), "body": str(card.get("body") or "")},
            )
            if outcome == "claimed":
                seeded_claims += 1

    return {
        "dry_run": False,
        "planned_issues": [str(c["card_key"]) for c in open_cards],
        "created_issues": created_issues,
        "seeded_claims": seeded_claims,
    }
