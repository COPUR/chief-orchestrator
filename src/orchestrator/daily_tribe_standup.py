"""Daily tribe status standup coordination, 4-line WIP routing, and operational digest (PLT-128 / UC-PLT-50 / PLT-F63).

Extends the PLT-56 weekday standup template contract to coordinate and record live tribe
standup ceremonies (starting with the `2026-12-09` EV PnC Tribe standup):

1. **4-Line Squad Reply Validation & WIP Card Routing**:
   - Validates all 4 required lines (Card held / Done since last standup / Next / Blocker).
   - Enforces per-squad MCP identity (`kaneo-<squad>`), preventing cross-squad spoofing.
   - Routes active squads holding a WIP card to `wip_card:<wip_card_id>`, and idle squads
     with no WIP card to `standup_card:<standup_card_id>`.
   - Forbids squad agents from self-moving cards to `Done` (`STANDUP_SELF_DONE_FORBIDDEN`).
2. **Operational Ceremony Snapshot (`2026-12-09` Baseline)**:
   - Verifies weekday ceremony date, `24/24` healthy `agent-squads-mcp-*` containers across
     ports `7100..7124`, least-privilege `orchestrator-assign` role (`task:read` + `task:assign`
     only — zero delete/admin permissions), runner ownership check parity, and open PR blockers
     (identifying draft/do-not-merge PRs so they remain held).
3. **Idempotent Standup Session Store (`TribeStandupSessionStore`)**:
   - Persists ceremony snapshots and routed squad replies atomically; re-recording the exact
     same ceremony date and reply set returns `duplicate=True` without writing duplicates.

Configuration is injected exclusively via `orchestrator.config.daily_tribe_standup_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
import pathlib
import re
from typing import Any, Mapping, Sequence

_ALLOWED_ASSIGN_PERMS = frozenset({"task:read", "task:assign"})
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-128 traceability", re.compile(r"\bPLT-128\b")),
    ("UC-PLT-50 traceability", re.compile(r"\bUC-PLT-50\b")),
    ("PLT-F63 traceability", re.compile(r"\bPLT-F63\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup"
        ),
    ),
    ("2026-12-09 ceremony date", re.compile(r"2026-12-09")),
    ("4-line standup format", re.compile(r"Card held.*Done.*Next.*Blocker", re.IGNORECASE | re.DOTALL)),
    ("24 MCP containers ports 7100-7124", re.compile(r"24.*7100.*7124", re.DOTALL)),
    ("orchestrator-assign least privilege", re.compile(r"orchestrator-assign")),
    ("PR blocker table & draft hold", re.compile(r"do-not-merge|PR blocker", re.IGNORECASE)),
)


@dataclass(frozen=True)
class DailyTribeStandupPolicy:
    enabled: bool
    card_id: str
    board: str
    expected_mcp_containers: int
    mcp_port_range: tuple[int, int]
    assign_role_name: str
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "DailyTribeStandupPolicy":
        p_range = tuple(cfg["mcp_port_range"])
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            board=str(cfg["board"]),
            expected_mcp_containers=int(cfg["expected_mcp_containers"]),
            mcp_port_range=(int(p_range[0]), int(p_range[1])),
            assign_role_name=str(cfg["assign_role_name"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class SquadStandupReply:
    squad_id: str
    mcp_identity: str
    standup_card_id: str
    wip_card_id: str
    line1_card_held: str
    line2_done_since_last: str
    line3_next: str
    line4_blocker: str
    requests_done_transition: bool = False


@dataclass(frozen=True)
class SquadReplyRouteVerdict:
    allowed: bool
    target: str
    violations: tuple[str, ...]


@dataclass(frozen=True)
class PRBlockerRecord:
    pr_ref: str
    head_sha: str
    has_conflict: bool
    review_state: str
    failing_checks: tuple[str, ...]
    is_draft_do_not_merge: bool


@dataclass(frozen=True)
class TribeStandupSnapshot:
    ceremony_date: str
    standup_card_id: str
    healthy_mcp_containers: int
    assign_role_name: str
    assign_role_permissions: tuple[str, ...]
    assigned_ownership_checks: tuple[tuple[str, str, bool], ...]
    pr_blockers: tuple[PRBlockerRecord, ...]


@dataclass(frozen=True)
class SnapshotEvaluation:
    ok: bool
    violations: tuple[str, ...]
    draft_hold_prs: tuple[str, ...]
    markdown_digest: str


def validate_and_route_squad_reply(
    reply: SquadStandupReply,
    policy: DailyTribeStandupPolicy,
) -> SquadReplyRouteVerdict:
    """Validate 4-line squad standup reply, MCP identity, and WIP vs standup card routing."""
    if not policy.enabled:
        return SquadReplyRouteVerdict(
            allowed=False,
            target="",
            violations=("TRIBE_STANDUP_DISABLED_FAIL_CLOSED",),
        )

    violations: list[str] = []
    squad = reply.squad_id.strip().lower()
    expected_mcp = f"kaneo-{squad}"
    if not squad or reply.mcp_identity.strip().lower() != expected_mcp:
        violations.append(f"STANDUP_MCP_IDENTITY_MISMATCH:expected={expected_mcp}:got={reply.mcp_identity}")

    lines = (
        reply.line1_card_held.strip(),
        reply.line2_done_since_last.strip(),
        reply.line3_next.strip(),
        reply.line4_blocker.strip(),
    )
    if any(not ln for ln in lines):
        violations.append("STANDUP_INCOMPLETE_4_LINE_REPLY")

    if reply.requests_done_transition:
        violations.append("STANDUP_SELF_DONE_FORBIDDEN")

    if violations:
        return SquadReplyRouteVerdict(allowed=False, target="", violations=tuple(violations))

    wip = reply.wip_card_id.strip().upper()
    target = f"wip_card:{wip}" if wip else f"standup_card:{reply.standup_card_id.strip().upper()}"
    return SquadReplyRouteVerdict(allowed=True, target=target, violations=())


def evaluate_tribe_standup_snapshot(
    snapshot: TribeStandupSnapshot,
    policy: DailyTribeStandupPolicy,
) -> SnapshotEvaluation:
    """Validate weekday standup operational snapshot (MCP health, assign-only role, ownership, PR blockers)."""
    if not policy.enabled:
        return SnapshotEvaluation(
            ok=False,
            violations=("TRIBE_STANDUP_DISABLED_FAIL_CLOSED",),
            draft_hold_prs=(),
            markdown_digest="",
        )

    violations: list[str] = []
    try:
        parsed = date.fromisoformat(snapshot.ceremony_date.strip())
        if parsed.weekday() >= 5:
            violations.append(f"STANDUP_WEEKDAY_ONLY:{snapshot.ceremony_date}")
    except ValueError:
        violations.append(f"STANDUP_INVALID_DATE:{snapshot.ceremony_date}")

    if snapshot.healthy_mcp_containers < policy.expected_mcp_containers:
        violations.append(
            f"STANDUP_MCP_CONTAINERS_DEGRADED:{snapshot.healthy_mcp_containers}/{policy.expected_mcp_containers}"
        )

    perms = {p.strip().lower() for p in snapshot.assign_role_permissions}
    if snapshot.assign_role_name.strip() != policy.assign_role_name or not perms <= _ALLOWED_ASSIGN_PERMS or not perms:
        violations.append(
            f"STANDUP_ASSIGN_ROLE_OVERPRIVILEGED:{snapshot.assign_role_name}:{sorted(perms)}"
        )

    for card_id, assignee, accepted in snapshot.assigned_ownership_checks:
        if not accepted:
            violations.append(f"STANDUP_OWNERSHIP_CHECK_FAILED:{card_id}:{assignee}")

    draft_holds = tuple(sorted(pr.pr_ref for pr in snapshot.pr_blockers if pr.is_draft_do_not_merge))
    pr_rows = [
        f"| `{pr.pr_ref}` | `{pr.head_sha[:8]}` | `{'yes' if pr.has_conflict else 'no'}` "
        f"| `{', '.join(pr.failing_checks)}` | `{pr.review_state}` |"
        for pr in sorted(snapshot.pr_blockers, key=lambda p: p.pr_ref)
    ]

    digest = "\n".join(
        [
            f"## Daily Tribe Standup Digest — {snapshot.ceremony_date} (`{snapshot.standup_card_id}`)",
            f"- Agent MCP Containers: `{snapshot.healthy_mcp_containers}/{policy.expected_mcp_containers}` healthy "
            f"(ports `{policy.mcp_port_range[0]}..{policy.mcp_port_range[1]}`)",
            f"- Orchestrator Assign Role: `{snapshot.assign_role_name}` (`{', '.join(sorted(perms))}`)",
            f"- Ownership Checks Passed: `{sum(1 for _, _, ok in snapshot.assigned_ownership_checks if ok)}/{len(snapshot.assigned_ownership_checks)}`",
            f"- Draft / Do-Not-Merge Held PRs: `{list(draft_holds)}`",
            "",
            "| PR | Head | Conflict | Failing / Pending Checks | Review |",
            "| --- | --- | --- | --- | --- |",
            *pr_rows,
            "",
        ]
    )

    return SnapshotEvaluation(
        ok=len(violations) == 0,
        violations=tuple(sorted(set(violations))),
        draft_hold_prs=draft_holds,
        markdown_digest=digest,
    )


class TribeStandupSessionStore:
    """Idempotent JSON store for daily tribe standup ceremonies and routed 4-line squad replies."""

    def __init__(self, path: pathlib.Path, *, policy: DailyTribeStandupPolicy) -> None:
        self._path = pathlib.Path(path)
        self._policy = policy

    def list_sessions(self) -> list[dict[str, Any]]:
        if not self._path.is_file():
            return []
        data = json.loads(self._path.read_text(encoding="utf-8"))
        return list(data.get("sessions") or [])

    def record_session(
        self,
        snapshot: TribeStandupSnapshot,
        replies: Sequence[SquadStandupReply],
    ) -> dict[str, Any]:
        snap_eval = evaluate_tribe_standup_snapshot(snapshot, self._policy)
        all_violations = list(snap_eval.violations)

        routed_replies: list[dict[str, Any]] = []
        for rep in replies:
            rv = validate_and_route_squad_reply(rep, self._policy)
            if not rv.allowed:
                all_violations.extend(rv.violations)
            else:
                routed_replies.append(
                    {
                        "squad_id": rep.squad_id,
                        "target": rv.target,
                        "line1_card_held": rep.line1_card_held,
                        "line2_done_since_last": rep.line2_done_since_last,
                        "line3_next": rep.line3_next,
                        "line4_blocker": rep.line4_blocker,
                    }
                )

        if all_violations:
            return {"recorded": False, "duplicate": False, "violations": sorted(set(all_violations))}

        routed_replies.sort(key=lambda r: str(r["squad_id"]))
        entry = {
            "ceremony_date": snapshot.ceremony_date,
            "standup_card_id": snapshot.standup_card_id,
            "digest": snap_eval.markdown_digest,
            "replies": routed_replies,
        }

        sessions = self.list_sessions()
        for existing in sessions:
            if (
                existing.get("ceremony_date") == entry["ceremony_date"]
                and existing.get("standup_card_id") == entry["standup_card_id"]
                and existing.get("replies") == entry["replies"]
            ):
                return {"recorded": False, "duplicate": True, "violations": []}

        sessions.append(entry)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"workflow_id_pattern": self._policy.workflow_id_pattern, "sessions": sessions}
        tmp = self._path.parent / f".{self._path.name}.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self._path)
        return {"recorded": True, "duplicate": False, "violations": []}


def validate_daily_tribe_standup_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/plt-128-daily-tribe-standup-2026-12-09.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required PLT-128 section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors


def validate_tribe_standup_ceremony_markdown(
    markdown_text: str,
    *,
    card_id: str,
    ceremony_date: str,
) -> list[str]:
    """Validate completeness and strict anonymity of a dated EV PnC Tribe standup ceremony dossier."""
    errors: list[str] = []
    required_patterns: tuple[tuple[str, re.Pattern[str]], ...] = (
        (f"{card_id} traceability", re.compile(rf"\b{re.escape(card_id)}\b")),
        (f"{ceremony_date} ceremony date", re.compile(re.escape(ceremony_date))),
        (
            "workflow ID pattern",
            re.compile(
                r"/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup"
            ),
        ),
        (
            "4-line standup format",
            re.compile(r"Tuttuğum kart.*Son standup.*Sıradaki.*Engel", re.IGNORECASE | re.DOTALL),
        ),
        ("WIP card routing contract", re.compile(rf"wip_card:.*standup_card:{re.escape(card_id)}", re.DOTALL)),
        ("evidence-only and no self-Done rule", re.compile(r"bulunamadı.*STANDUP_SELF_DONE_FORBIDDEN|OPS-RULES", re.DOTALL)),
    )
    for label, pattern in required_patterns:
        if not pattern.search(markdown_text):
            errors.append(f"missing required {card_id} section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
