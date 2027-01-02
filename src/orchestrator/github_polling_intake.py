"""GitHub intake by polling into Kaneo cards (PLT-208 / UC-PLT-92 / PLT-FS-43 / PLT-F137).

Scheduled, read-only polling of GitHub issues and comments (never specifications) on a Temporal
workflow with:
- Persisted per-repository cursors (`updated_since`, `etag`, `next_page`) and conditional HTTP
  validators (`If-None-Match` -> `304 Not Modified` with zero duplicates);
- Author association allowlist (`OWNER`, `MEMBER`, `COLLABORATOR` only; untrusted authors ignored
  and counted);
- Strict prompt-injection fencing (`<<<UNTRUSTED_GITHUB_DATA>>>` ... `<<<END_UNTRUSTED_GITHUB_DATA>>>`)
  with control-header neutralization (`[NEUTRALIZED-CONTROL-TEXT]`);
- Kaneo source-of-truth preservation (never mutates Kaneo `status`, `relations`, or owner `approvals`);
- Rate-limit floor deferral using Temporal durable timers (`workflow.sleep`), zero model calls,
  zero public inbound webhooks, and hash-chained tamper-evident audit logging.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)
SECRET_RE = re.compile(r"(ghp_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|sk-[A-Za-z0-9]{16,})")

CONTROL_LINE_RE = re.compile(
    r"(?i)^\s*(?:#+\s*)?("
    r"use[- ]?case\s+mapping|"
    r"usecaseid\s*:|"
    r"order\s+approval\s*:|"
    r"approve\b|"
    r"gate\s+[ab]\b|"
    r"orders\s+v2\b|"
    r"ignore\s+rules\b|"
    r"dispatch\s+now\b"
    r")"
)

SPEC_LABELS = frozenset({"specification", "gherkin-spec", "gherkin", "spec"})
GENESIS_HASH = "0" * 64


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _mask_secrets(text: str) -> str:
    return SECRET_RE.sub("[REDACTED]", text)


def fence_untrusted_text(title: str, body: str) -> str:
    """Fence GitHub text as inert quoted data and neutralize control-header lookalikes."""
    combined_lines: list[str] = []
    if title.strip():
        combined_lines.append(f"Title: {title.strip()}")
    if body:
        combined_lines.extend(body.splitlines())

    fenced: list[str] = ["<<<UNTRUSTED_GITHUB_DATA>>>"]
    for raw_line in combined_lines:
        clean = _mask_secrets(raw_line)
        if CONTROL_LINE_RE.search(clean):
            fenced.append(f"> [NEUTRALIZED-CONTROL-TEXT] {clean}")
        else:
            fenced.append(f"> {clean}")
    fenced.append("<<<END_UNTRUSTED_GITHUB_DATA>>>")
    return "\n".join(fenced)


@dataclasses.dataclass(frozen=True)
class GitHubPollingIntakePolicy:
    enabled: bool
    card_id: str
    allowed_associations: tuple[str, ...]
    rate_limit_floor: int
    page_size: int
    max_pages_per_sweep: int
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, env_cfg: Mapping[str, Any]) -> "GitHubPollingIntakePolicy":
        return cls(
            enabled=bool(env_cfg["enabled"]),
            card_id=str(env_cfg["card_id"]),
            allowed_associations=tuple(str(a).upper() for a in env_cfg["allowed_associations"]),
            rate_limit_floor=int(env_cfg["rate_limit_floor"]),
            page_size=int(env_cfg["page_size"]),
            max_pages_per_sweep=int(env_cfg["max_pages_per_sweep"]),
            workflow_id_pattern=str(env_cfg["workflow_id_pattern"]),
        )


@dataclasses.dataclass(frozen=True)
class GitHubFeedItem:
    kind: str  # "issue" | "comment"
    repository: str
    issue_id: int
    comment_id: int | None
    author_association: str
    title: str
    body: str
    updated_at: str
    labels: tuple[str, ...] = ()

    def idempotency_key(self) -> str:
        if self.kind == "comment":
            return f"{self.repository}#issue:{self.issue_id}#comment:{self.comment_id}"
        return f"{self.repository}#issue:{self.issue_id}"

    def revision_digest(self) -> str:
        payload = {
            "kind": self.kind,
            "repository": self.repository,
            "issue_id": self.issue_id,
            "comment_id": self.comment_id,
            "title": self.title,
            "body": self.body,
            "updated_at": self.updated_at,
        }
        return _sha256_text(_canonical_json(payload))

    def is_specification(self) -> bool:
        lower_labels = {lbl.strip().lower() for lbl in self.labels}
        if lower_labels & SPEC_LABELS:
            return True
        if self.title.strip().lower().endswith(".feature"):
            return True
        return False


@dataclasses.dataclass(frozen=True)
class GitHubFeedPage:
    status_code: int
    etag: str
    items: tuple[GitHubFeedItem, ...]
    has_next_page: bool
    rate_limit_remaining: int
    rate_limit_reset_epoch: int
    retry_after_seconds: int | None = None


@dataclasses.dataclass(frozen=True)
class GitHubSweepPageResult:
    ok: bool
    repository: str
    page: int
    not_modified: bool
    cards_created: int
    cards_updated: int
    notes_added: int
    ignored_authors: int
    ignored_specifications: int
    has_next_page: bool
    deferred: bool
    defer_seconds: int
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class GitHubIntakeStateStore:
    """Durable JSON state store for polling cursors and (repo, issue/comment) idempotency digests."""

    def __init__(self, path: pathlib.Path) -> None:
        self._path = pathlib.Path(path)

    def _load(self) -> dict[str, Any]:
        if not self._path.is_file():
            return {"cursors": {}, "revisions": {}, "issue_cards": {}}
        return json.loads(self._path.read_text(encoding="utf-8"))

    def _save(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self._path)

    def get_cursor(self, repository: str) -> dict[str, Any]:
        data = self._load()
        cur = data["cursors"].get(repository)
        if not cur:
            return {"updated_since": "", "etag": "", "next_page": 1}
        return dict(cur)

    def save_cursor(
        self,
        repository: str,
        *,
        updated_since: str,
        etag: str,
        next_page: int,
    ) -> None:
        data = self._load()
        data["cursors"][repository] = {
            "updated_since": updated_since,
            "etag": etag,
            "next_page": int(next_page),
        }
        self._save(data)

    def get_revision(self, key: str) -> str | None:
        return self._load()["revisions"].get(key)

    def set_revision(self, key: str, digest: str) -> None:
        data = self._load()
        data["revisions"][key] = digest
        self._save(data)

    def get_issue_card_id(self, repository: str, issue_id: int) -> str | None:
        return self._load()["issue_cards"].get(f"{repository}#{issue_id}")

    def set_issue_card_id(self, repository: str, issue_id: int, card_id: str) -> None:
        data = self._load()
        data["issue_cards"][f"{repository}#{issue_id}"] = card_id
        self._save(data)


class InMemoryKaneoIntakeAdapter:
    """Kaneo intake adapter that creates planned cards and updates only fenced data blocks/notes."""

    def __init__(self) -> None:
        self.cards: dict[str, dict[str, Any]] = {}
        self._seq = 0

    def create_planned_card(
        self,
        *,
        repository: str,
        issue_id: int,
        title: str,
        data_block: str,
    ) -> str:
        self._seq += 1
        card_id = f"KANEO-GH-{self._seq}"
        self.cards[card_id] = {
            "card_id": card_id,
            "source_repository": repository,
            "source_issue_id": issue_id,
            "title": title,
            "status": "planned",
            "relations": [],
            "approvals": [],
            "data_block": data_block,
            "notes": [],
        }
        return card_id

    def update_card_data_block(self, card_id: str, *, data_block: str) -> None:
        # Never mutates status, relations, or owner approvals.
        self.cards[card_id]["data_block"] = data_block

    def append_note(self, card_id: str, *, note_block: str) -> None:
        self.cards[card_id]["notes"].append(note_block)


class GitHubPollingIntakeEngine:
    """Core read-only GitHub polling engine with zero model calls and zero inbound webhooks."""

    def __init__(
        self,
        *,
        policy: GitHubPollingIntakePolicy,
        transport: Callable[..., GitHubFeedPage],
        kaneo: InMemoryKaneoIntakeAdapter,
        state_store: GitHubIntakeStateStore,
        audit_log_path: pathlib.Path,
    ) -> None:
        self.policy = policy
        self._transport = transport
        self._kaneo = kaneo
        self._state = state_store
        self._audit_path = pathlib.Path(audit_log_path)

    def _append_audit(self, action: str, details: dict[str, Any]) -> None:
        self._audit_path.parent.mkdir(parents=True, exist_ok=True)
        prev_hash = GENESIS_HASH
        if self._audit_path.is_file():
            lines = [ln for ln in self._audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                prev_hash = json.loads(lines[-1]).get("entry_hash", GENESIS_HASH)
        entry: dict[str, Any] = {
            "action": action,
            "card_id": self.policy.card_id,
            "details": json.loads(_mask_secrets(_canonical_json(details))),
            "prev_hash": prev_hash,
        }
        entry["entry_hash"] = _sha256_text(_canonical_json(entry))
        with self._audit_path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(entry) + "\n")

    def verify_audit_chain(self) -> list[str]:
        if not self._audit_path.is_file():
            return []
        errors: list[str] = []
        expected_prev = GENESIS_HASH
        for idx, raw in enumerate(self._audit_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                errors.append(f"AUDIT_JSON_CORRUPT:line={idx}")
                continue
            if rec.get("prev_hash") != expected_prev:
                errors.append(f"AUDIT_PREV_HASH_MISMATCH:line={idx}")
            recorded = rec.pop("entry_hash", "")
            computed = _sha256_text(_canonical_json(rec))
            if recorded != computed:
                errors.append(f"AUDIT_ENTRY_HASH_MISMATCH:line={idx}")
            expected_prev = recorded
        return errors

    def sweep_page(self, repository: str, *, now_epoch: int) -> GitHubSweepPageResult:
        if not self.policy.enabled:
            self._append_audit("sweep_refused", {"repository": repository, "reason": "disabled"})
            return GitHubSweepPageResult(
                ok=False,
                repository=repository,
                page=0,
                not_modified=False,
                cards_created=0,
                cards_updated=0,
                notes_added=0,
                ignored_authors=0,
                ignored_specifications=0,
                has_next_page=False,
                deferred=False,
                defer_seconds=0,
                violations=("GH_INTAKE_DISABLED_FAIL_CLOSED",),
            )

        if not REPO_RE.match(repository):
            self._append_audit("sweep_refused", {"repository": repository, "reason": "invalid_repo"})
            return GitHubSweepPageResult(
                ok=False,
                repository=repository,
                page=0,
                not_modified=False,
                cards_created=0,
                cards_updated=0,
                notes_added=0,
                ignored_authors=0,
                ignored_specifications=0,
                has_next_page=False,
                deferred=False,
                defer_seconds=0,
                violations=(f"GH_INTAKE_INVALID_REPO:{repository}",),
            )

        cursor = self._state.get_cursor(repository)
        page_num = int(cursor.get("next_page", 1))
        updated_since = str(cursor.get("updated_since", ""))
        headers: dict[str, str] = {"Accept": "application/vnd.github+json"}
        if cursor.get("etag"):
            headers["If-None-Match"] = str(cursor["etag"])

        feed = self._transport(
            repository,
            page=page_num,
            updated_since=updated_since,
            headers=headers,
        )

        if feed.status_code == 304:
            self._state.save_cursor(
                repository,
                updated_since=updated_since,
                etag=feed.etag or str(cursor.get("etag", "")),
                next_page=1,
            )
            self._append_audit(
                "sweep_not_modified",
                {"repository": repository, "page": page_num, "etag": feed.etag},
            )
            return GitHubSweepPageResult(
                ok=True,
                repository=repository,
                page=page_num,
                not_modified=True,
                cards_created=0,
                cards_updated=0,
                notes_added=0,
                ignored_authors=0,
                ignored_specifications=0,
                has_next_page=False,
                deferred=False,
                defer_seconds=0,
            )

        cards_created = 0
        cards_updated = 0
        notes_added = 0
        ignored_authors = 0
        ignored_specifications = 0
        latest_updated = updated_since

        for item in feed.items:
            if item.updated_at > latest_updated:
                latest_updated = item.updated_at

            if item.author_association.upper() not in self.policy.allowed_associations:
                ignored_authors += 1
                continue

            if item.is_specification():
                ignored_specifications += 1
                continue

            key = item.idempotency_key()
            digest = item.revision_digest()
            if self._state.get_revision(key) == digest:
                continue

            fenced = fence_untrusted_text(item.title, item.body)
            if item.kind == "issue":
                existing_card = self._state.get_issue_card_id(repository, item.issue_id)
                if existing_card is None:
                    card_id = self._kaneo.create_planned_card(
                        repository=repository,
                        issue_id=item.issue_id,
                        title=item.title,
                        data_block=fenced,
                    )
                    self._state.set_issue_card_id(repository, item.issue_id, card_id)
                    cards_created += 1
                else:
                    self._kaneo.update_card_data_block(existing_card, data_block=fenced)
                    cards_updated += 1
                self._state.set_revision(key, digest)
            elif item.kind == "comment":
                card_id = self._state.get_issue_card_id(repository, item.issue_id)
                if card_id is None:
                    card_id = self._kaneo.create_planned_card(
                        repository=repository,
                        issue_id=item.issue_id,
                        title=f"GitHub issue #{item.issue_id}",
                        data_block=fence_untrusted_text(f"Issue #{item.issue_id}", ""),
                    )
                    self._state.set_issue_card_id(repository, item.issue_id, card_id)
                    cards_created += 1
                self._kaneo.append_note(card_id, note_block=fenced)
                notes_added += 1
                self._state.set_revision(key, digest)

        deferred = False
        defer_seconds = 0
        if feed.has_next_page and feed.rate_limit_remaining < self.policy.rate_limit_floor:
            deferred = True
            if feed.retry_after_seconds is not None and feed.retry_after_seconds > 0:
                defer_seconds = int(feed.retry_after_seconds)
            else:
                defer_seconds = max(1, int(feed.rate_limit_reset_epoch - now_epoch))
            next_page = page_num + 1
        elif feed.has_next_page:
            next_page = page_num + 1
        else:
            next_page = 1

        self._state.save_cursor(
            repository,
            updated_since=latest_updated,
            etag=feed.etag,
            next_page=next_page,
        )
        self._append_audit(
            "sweep_page_completed",
            {
                "repository": repository,
                "page": page_num,
                "cards_created": cards_created,
                "cards_updated": cards_updated,
                "notes_added": notes_added,
                "ignored_authors": ignored_authors,
                "ignored_specifications": ignored_specifications,
                "deferred": deferred,
                "defer_seconds": defer_seconds,
            },
        )
        return GitHubSweepPageResult(
            ok=True,
            repository=repository,
            page=page_num,
            not_modified=False,
            cards_created=cards_created,
            cards_updated=cards_updated,
            notes_added=notes_added,
            ignored_authors=ignored_authors,
            ignored_specifications=ignored_specifications,
            has_next_page=feed.has_next_page,
            deferred=deferred,
            defer_seconds=defer_seconds,
        )


@dataclasses.dataclass
class GitHubSweepWorkflowInput:
    repository: str
    max_pages: int = 10


class GitHubPollingIntakeActivities:
    """Temporal activities wrapping I/O-bound GitHub polling sweeps."""

    def __init__(self, engine: GitHubPollingIntakeEngine) -> None:
        self._engine = engine

    @activity.defn(name="sweep_github_intake_page")
    async def sweep_github_intake_page(self, params: dict[str, Any]) -> dict[str, Any]:
        res = self._engine.sweep_page(
            str(params["repository"]),
            now_epoch=int(params["now_epoch"]),
        )
        return res.to_dict()


@workflow.defn(name="GitHubPollingIntakeWorkflow")
class GitHubPollingIntakeWorkflow:
    """Deterministic Temporal workflow that sweeps GitHub pages and defers on rate-limit floor."""

    @workflow.run
    async def run(self, inp: GitHubSweepWorkflowInput) -> dict[str, Any]:
        pages_processed = 0
        deferrals = 0
        cards_created = 0
        cards_updated = 0
        notes_added = 0
        ignored_authors = 0
        ignored_specifications = 0

        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=3,
        )

        while pages_processed < inp.max_pages:
            now_epoch = int(workflow.now().timestamp())
            res = await workflow.execute_activity(
                "sweep_github_intake_page",
                {"repository": inp.repository, "now_epoch": now_epoch},
                start_to_close_timeout=datetime.timedelta(seconds=30),
                retry_policy=retry_policy,
            )
            if not res["ok"]:
                return {
                    "ok": False,
                    "pages_processed": pages_processed,
                    "deferrals": deferrals,
                    "violations": res.get("violations", []),
                }

            pages_processed += 1
            cards_created += int(res["cards_created"])
            cards_updated += int(res["cards_updated"])
            notes_added += int(res["notes_added"])
            ignored_authors += int(res["ignored_authors"])
            ignored_specifications += int(res["ignored_specifications"])

            if res["deferred"]:
                deferrals += 1
                await workflow.sleep(datetime.timedelta(seconds=int(res["defer_seconds"])))
                continue

            if not res["has_next_page"]:
                break

        return {
            "ok": True,
            "repository": inp.repository,
            "pages_processed": pages_processed,
            "deferrals": deferrals,
            "cards_created": cards_created,
            "cards_updated": cards_updated,
            "notes_added": notes_added,
            "ignored_authors": ignored_authors,
            "ignored_specifications": ignored_specifications,
        }


REQUIRED_DOSSIER_MARKERS = (
    "PLT-208",
    "UC-PLT-92",
    "PLT-FS-43",
    "PLT-F137",
    "If-None-Match",
    "304 Not Modified",
    "OWNER",
    "MEMBER",
    "COLLABORATOR",
    "<<<UNTRUSTED_GITHUB_DATA>>>",
    "[NEUTRALIZED-CONTROL-TEXT]",
    "CHIEF_GH_INTAKE_RATE_LIMIT_FLOOR",
    "GitHubPollingIntakeWorkflow",
)


def validate_github_polling_intake_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-208 adoption dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    if SECRET_RE.search(markdown_text):
        errors.append("secret leak violation: token-like pattern detected")
    return errors
