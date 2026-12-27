"""GitHub Issues intake SourcePort adapter, single ready-label trust policy, PostgreSQL claim ledger, and dry-run preview.

Trace: UC-PLT-133 / PLT-FS-84 / PLT-F183 (PLT-250, Issues-only v2).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
import subprocess
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import urllib.request

from orchestrator.intake.ports import PollResult, SourcePort, register_source
from orchestrator.mask import mask

TEMPORAL_NAMESPACE = "agentops"
_BLOCKER_LINE_RE = re.compile(r"(?im)^\s*(?:-\s*)?Blocked\s+by\s*:\s*(.+)$")
_BLOCKER_REF_RE = re.compile(r"(?:#\d+|\b[A-Z]{2,8}-\d+\b)")
_CARD_PREFIX_RE = re.compile(r"^\s*([A-Z]{2,8}-\d+)\s*:")
_SAFE_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{1,62}$")
_TEST_SCHEMA_RE = re.compile(r"^chief_intake_cfg_t[a-z0-9]+$")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not str(ts).strip():
        return None
    return datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))


def derive_card_key(issue: Mapping[str, Any]) -> str:
    """Derive card key from title prefix (e.g. SMD-24:) or fallback to GH-<number>."""
    title = str(issue.get("title") or "")
    m = _CARD_PREFIX_RE.match(title)
    if m:
        return m.group(1)
    return f"GH-{int(issue['number'])}"


def compute_content_sha256(item: Mapping[str, Any]) -> str:
    """Hash inert structured issue fields (never comments) for idempotent claim & drift detection."""
    payload = {
        "number": int(item.get("number") or 0),
        "title": str(item.get("title") or ""),
        "body": str(item.get("body") or ""),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def parse_declared_blockers(body: str) -> list[str]:
    """Parse declared 'Blocked by:' references (#n or CARD-n) from issue body."""
    refs: list[str] = []
    for m in _BLOCKER_LINE_RE.finditer(body or ""):
        val = m.group(1).strip()
        if val.lower() in ("none", "n/a", "-", ""):
            continue
        for ref in _BLOCKER_REF_RE.findall(val):
            if ref not in refs:
                refs.append(ref)
    return refs


def evaluate_ready_label_trust(
    issue: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    cfg: Mapping[str, Any],
) -> tuple[str | None, str]:
    """Return (None, actor) if trusted, else (reason_code, actor). Never reads comments."""
    ready_label = str(cfg.get("ready_label") or "").strip()
    allowlist = {str(a).strip().lower() for a in (cfg.get("allowlist") or ("owner",))}
    allowlist.add("owner")

    matching = [
        ev for ev in events
        if str(ev.get("event") or "").lower() == "labeled"
        and str((ev.get("label") or {}).get("name") or "") == ready_label
    ]
    if not matching:
        return "refused_untrusted_label_actor", ""

    latest = matching[-1]
    actor_obj = latest.get("actor") or {}
    actor_login = str(actor_obj.get("login") or "").strip()
    actor_type = str(actor_obj.get("type") or "").strip()
    if actor_type.lower() == "bot" or actor_login.lower().endswith("[bot]") or actor_login.lower() not in allowlist:
        return "refused_untrusted_label_actor", actor_login

    author_login = str((issue.get("user") or {}).get("login") or "").strip().lower()
    if author_login not in allowlist:
        edited_at = _parse_iso(issue.get("updated_at"))
        labeled_at = _parse_iso(latest.get("created_at"))
        if edited_at is not None and labeled_at is not None and edited_at > labeled_at:
            return "refused_edited_after_ready_label", actor_login

    return None, actor_login


class GitHubHTTPClient:
    """Real GitHub Issues + label events HTTP client authenticated via app_credential_ref only."""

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
        q = urllib.parse.urlencode({"state": "open", "labels": ready_label, "per_page": "100"})
        raw = self._get_json(f"/repos/{repo}/issues?{q}", cred_ref)
        return [it for it in (raw or []) if isinstance(it, dict) and "pull_request" not in it]

    def list_issue_events(self, repo: str, issue_number: int, cred_ref: str) -> list[dict[str, Any]]:
        raw = self._get_json(f"/repos/{repo}/issues/{int(issue_number)}/events?per_page=100", cred_ref)
        return [ev for ev in (raw or []) if isinstance(ev, dict)]


class PgClaimLedger:
    """PostgreSQL-backed idempotent claim ledger and refusal ledger in schema chief_intake_cfg."""

    def __init__(
        self,
        *,
        container: str = "ah-acc-db",
        db: str = "temporal",
        user: str = "temporal",
        schema: str = "chief_intake_cfg",
    ) -> None:
        if not _SAFE_SCHEMA_RE.match(schema):
            raise ValueError(f"unsafe schema name: {schema}")
        self.container = container
        self.db = db
        self.user = user
        self.schema = schema

    def _psql(self, args: Sequence[str], sql: str, timeout: int = 60) -> str:
        cmd = [
            "docker", "exec", "-i", self.container, "psql",
            "-X", "-q", "-v", "ON_ERROR_STOP=1",
            "-U", self.user, "-d", self.db, "-At", "-F", "\x1f",
            *args,
        ]
        p = subprocess.run(cmd, input=sql, text=True, capture_output=True, timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError(mask(p.stderr.strip()[-300:]))
        return p.stdout

    def ensure_schema(self) -> None:
        s = self.schema
        self._psql([], f"""
CREATE SCHEMA IF NOT EXISTS {s};
CREATE TABLE IF NOT EXISTS {s}.claim_ledger (
    repo_slug TEXT NOT NULL,
    source_item_id TEXT NOT NULL,
    card_key TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    namespace TEXT NOT NULL DEFAULT 'agentops',
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (repo_slug, source_item_id)
);
CREATE TABLE IF NOT EXISTS {s}.claim_refusals (
    seq BIGSERIAL PRIMARY KEY,
    repo_slug TEXT NOT NULL,
    issue_number INTEGER NOT NULL,
    card_key TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
""")

    def drop_test_schema(self) -> None:
        if not _TEST_SCHEMA_RE.match(self.schema):
            raise RuntimeError(f"refuse to drop non-test schema {self.schema}")
        self._psql([], f"DROP SCHEMA IF EXISTS {self.schema} CASCADE;")

    def claim(self, repo_slug: str, issue: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        item_id = str(issue["number"])
        card_key = derive_card_key(issue)
        sha = compute_content_sha256(issue)
        wf_id = f"gh-intake-{repo_slug}-{item_id}-{sha[:12]}"
        sql = (
            f"INSERT INTO {self.schema}.claim_ledger"
            "(repo_slug, source_item_id, card_key, content_sha256, workflow_id, namespace) "
            "VALUES (:'slug', :'item_id', :'card_key', :'sha', :'wf_id', :'ns') "
            "ON CONFLICT (repo_slug, source_item_id) DO NOTHING RETURNING workflow_id;"
        )
        out = self._psql(
            [
                "-v", f"slug={repo_slug}",
                "-v", f"item_id={item_id}",
                "-v", f"card_key={card_key}",
                "-v", f"sha={sha}",
                "-v", f"wf_id={wf_id}",
                "-v", f"ns={TEMPORAL_NAMESPACE}",
            ],
            sql,
        )
        inserted = bool([l for l in out.splitlines() if l.strip()])
        rec = {
            "repo_slug": repo_slug,
            "source_item_id": item_id,
            "card_key": card_key,
            "content_sha256": sha,
            "workflow_id": wf_id,
            "namespace": TEMPORAL_NAMESPACE,
        }
        return ("claimed" if inserted else "already_claimed"), rec

    def record_refusal(self, repo_slug: str, issue_number: int, card_key: str, actor: str, reason: str) -> dict[str, Any]:
        sql = (
            f"INSERT INTO {self.schema}.claim_refusals(repo_slug, issue_number, card_key, actor, reason) "
            "VALUES (:'slug', (:'num')::integer, :'card_key', :'actor', :'reason');"
        )
        self._psql(
            [
                "-v", f"slug={repo_slug}",
                "-v", f"num={int(issue_number)}",
                "-v", f"card_key={card_key}",
                "-v", f"actor={actor}",
                "-v", f"reason={reason}",
            ],
            sql,
        )
        return {
            "repo_slug": repo_slug,
            "issue_number": int(issue_number),
            "card_key": card_key,
            "actor": actor,
            "reason": reason,
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    def list_claims(self, repo_slug: str) -> list[dict[str, Any]]:
        out = self._psql(
            ["-v", f"slug={repo_slug}"],
            f"SELECT source_item_id, card_key, content_sha256, workflow_id, namespace "
            f"FROM {self.schema}.claim_ledger WHERE repo_slug = :'slug' ORDER BY source_item_id;",
        )
        rows = []
        for line in out.splitlines():
            if not line.strip():
                continue
            item_id, card_key, sha, wf_id, ns = line.split("\x1f", 4)
            rows.append({
                "repo_slug": repo_slug,
                "source_item_id": item_id,
                "card_key": card_key,
                "content_sha256": sha,
                "workflow_id": wf_id,
                "namespace": ns,
            })
        return rows

    def list_refusals(self, repo_slug: str) -> list[dict[str, Any]]:
        out = self._psql(
            ["-v", f"slug={repo_slug}"],
            f"SELECT issue_number, card_key, actor, reason "
            f"FROM {self.schema}.claim_refusals WHERE repo_slug = :'slug' ORDER BY seq;",
        )
        rows = []
        for line in out.splitlines():
            if not line.strip():
                continue
            num_s, card_key, actor, reason = line.split("\x1f", 3)
            rows.append({
                "repo_slug": repo_slug,
                "issue_number": int(num_s),
                "card_key": card_key,
                "actor": actor,
                "reason": reason,
            })
        return rows


@register_source("github")
class GitHubSource(SourcePort):
    """GitHub Issues intake SourcePort adapter (no Projects board, no PRs, no comments)."""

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
        ledger: PgClaimLedger | None = None,
        blocker_merged_checker: Callable[[str], bool] | None = None,
    ) -> None:
        if ctx is not None:
            super().__init__(ctx, options or {}, instance=instance)
        else:
            self.ctx, self.instance, self.options = None, instance or self.name, dict(options or {})
        self._client = client or GitHubHTTPClient()
        self._ledger = ledger
        self._blocker_merged_checker = blocker_merged_checker or (lambda _ref: True)

    def poll(self, cursor: Any) -> PollResult:
        res = self.poll_repo(self.options)
        return PollResult(items=res["claimed"], next_cursor=cursor)

    def _evaluate_repo(self, cfg: Mapping[str, Any], *, persist: bool) -> dict[str, Any]:
        slug = str(cfg.get("slug") or cfg.get("repo") or "unknown")
        repo = str(cfg.get("repo") or "")
        ready_label = str(cfg.get("ready_label") or "").strip()
        status_labels = cfg.get("status_labels") if isinstance(cfg.get("status_labels"), Mapping) else {}
        cred_ref = str(cfg.get("app_credential_ref") or "").strip()

        if not ready_label or not status_labels or not repo:
            return {"claimed": [], "already_claimed": [], "refused": [], "would_claim": []}

        issues = self._client.list_open_issues(repo, ready_label, cred_ref)
        claimed: list[dict[str, Any]] = []
        already_claimed: list[dict[str, Any]] = []
        refused: list[dict[str, Any]] = []

        for issue in issues:
            num = int(issue["number"])
            card_key = derive_card_key(issue)
            events = self._client.list_issue_events(repo, num, cred_ref)

            trust_err, actor = evaluate_ready_label_trust(issue, events, cfg)
            if trust_err is not None:
                rec = (
                    self._ledger.record_refusal(slug, num, card_key, actor, trust_err)
                    if persist and self._ledger is not None
                    else {"issue_number": num, "card_key": card_key, "actor": actor, "reason": trust_err}
                )
                refused.append(rec)
                continue

            blockers = parse_declared_blockers(str(issue.get("body") or ""))
            unmerged = [b for b in blockers if not self._blocker_merged_checker(b)]
            if unmerged:
                rec = (
                    self._ledger.record_refusal(slug, num, card_key, actor, "refused_unmerged_blocker")
                    if persist and self._ledger is not None
                    else {"issue_number": num, "card_key": card_key, "actor": actor, "reason": "refused_unmerged_blocker"}
                )
                refused.append(rec)
                continue

            if persist and self._ledger is not None:
                outcome, rec = self._ledger.claim(slug, issue)
                if outcome == "claimed":
                    claimed.append(rec)
                else:
                    already_claimed.append(rec)
            else:
                sha = compute_content_sha256(issue)
                claimed.append({
                    "repo_slug": slug,
                    "source_item_id": str(num),
                    "card_key": card_key,
                    "content_sha256": sha,
                    "workflow_id": f"gh-intake-{slug}-{num}-{sha[:12]}",
                    "namespace": TEMPORAL_NAMESPACE,
                })

        return {
            "claimed": claimed if persist else [],
            "already_claimed": already_claimed,
            "refused": refused,
            "would_claim": claimed if not persist else [],
        }

    def poll_repo(self, cfg: Mapping[str, Any]) -> dict[str, Any]:
        if not cfg.get("enabled", False):
            return {"claimed": [], "already_claimed": [], "refused": [], "would_claim": []}
        return self._evaluate_repo(cfg, persist=True)

    def dry_run_repo(self, cfg: Mapping[str, Any]) -> dict[str, Any]:
        """Side-effect-free preview (works even when repo intake is disabled)."""
        return self._evaluate_repo(cfg, persist=False)
