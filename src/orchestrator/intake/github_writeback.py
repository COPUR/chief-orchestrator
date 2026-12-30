"""PLT-750 (UC-PLT-750): GitHub Issues write-back SinkPort and zero-Kaneo I/O guard for github-source repos."""
from __future__ import annotations

import json
import urllib.request
from typing import Any, Callable, Mapping, TypeVar

from ..mask import mask
from .ports import SinkPort, register_sink

T = TypeVar("T")

DEFAULT_STATUS_LABELS: dict[str, str] = {
    "in_progress": "agent:in-progress",
    "in_review": "agent:in-review",
    "blocked": "agent:blocked",
}


class ZeroKaneoGuardError(RuntimeError):
    """Raised when Kaneo I/O is attempted for a repository whose intake source is GitHub."""


def guard_zero_kaneo(source: str, op_name: str, fn: Callable[[], T]) -> T:
    """Block any Kaneo read or write when the repository source is github."""
    if str(source).strip().lower() == "github":
        raise ZeroKaneoGuardError(f"Kaneo I/O '{op_name}' is forbidden for github-source repos")
    return fn()


class GitHubWriteHTTPClient:
    """GitHub Issues REST write-back client authenticated via app_credential_ref."""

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

    def patch_issue(self, repo: str, issue_number: int, payload: dict[str, Any], cred_ref: str) -> dict[str, Any]:
        return dict(self._req("PATCH", f"/repos/{repo}/issues/{int(issue_number)}", cred_ref, payload) or {})

    def list_comments(self, repo: str, issue_number: int, cred_ref: str) -> list[dict[str, Any]]:
        data = self._req("GET", f"/repos/{repo}/issues/{int(issue_number)}/comments", cred_ref)
        return [dict(c) for c in (data or []) if isinstance(c, Mapping)]

    def create_comment(self, repo: str, issue_number: int, body: str, cred_ref: str) -> dict[str, Any]:
        return dict(self._req("POST", f"/repos/{repo}/issues/{int(issue_number)}/comments", cred_ref, {"body": body}) or {})

    def patch_comment(self, repo: str, comment_id: int, body: str, cred_ref: str) -> dict[str, Any]:
        return dict(self._req("PATCH", f"/repos/{repo}/issues/comments/{int(comment_id)}", cred_ref, {"body": body}) or {})


@register_sink("github")
class GitHubSink(SinkPort):
    """Status write-back sink for GitHub-source repositories (labels, idempotent marker comments, completion close)."""

    name = "github"
    accepts = ("status",)

    def __init__(
        self,
        ctx: Any = None,
        options: dict | None = None,
        instance: str = "",
        *,
        client: GitHubWriteHTTPClient | None = None,
    ) -> None:
        super().__init__(ctx, options or {}, instance or "github")
        self._client = client or GitHubWriteHTTPClient()

    def render(self, payload: dict) -> dict:
        return {"body": mask(str(payload.get("note") or payload.get("status") or ""))}

    def deliver(self, payload: dict, rendered: dict) -> dict:
        return self.emit(
            payload.get("cfg") or {},
            item_id=str(payload.get("item_id") or ""),
            issue_number=int(payload.get("issue_number") or 0),
            state=str(payload.get("state") or ""),
            pr_link=str(payload.get("pr_link") or ""),
            merge_sha=str(payload.get("merge_sha") or ""),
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
