"""EV PnC Tribe daily status standup coordination and 4-line Turkish reply validator (PLT-55 / UC-PLT-50).

Enforces the [STATUS-STANDUP 2026-12-03] ceremony rules across all 8 EV PnC squads:
1. Each squad agent replies using its OWN dedicated Kaneo MCP server (`kaneo-<squad>` on ports 7101..7108).
2. Squads holding an active In Progress WIP card MUST post on their own WIP card; squads with 0 active WIP cards
   (PAY, INV on 2026-12-03) MUST post on the standup card (`PLT-55`).
3. Every reply MUST follow the 4-line Turkish format:
     1. Tuttuğum kart: ...
     2. Son standup'tan beri yaptığım: <GitHub PR URL + 40-char lowercase hex SHA | yok | bulunamadı>
     3. Sıradaki: ...
     4. Engel: ...
4. Unverified work never counts as done; missing SHA requires "bulunamadı"; no moving cards to Done;
   human-decision blockers must link a DEC-<n> card on the DEC board.
5. Standup ledger recording is idempotent per (ceremony_date, squad, target_card_id, normalized_body).

Configuration is injected exclusively from `orchestrator.config.tribe_standup_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import pathlib
import re
from typing import Any, Mapping

_PR_URL_RE = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*")
_HEX40_RE = re.compile(r"\b[0-9a-f]{40}\b")
_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_LINE1_RE = re.compile(r"^1[\.\)]\s*Tuttuğum kart\s*:\s*(.*)$")
_LINE2_RE = re.compile(
    r"^2[\.\)]\s*Son standup'tan beri yaptığım(?:\s*\([^)]*\))?\s*:\s*(.*)$"
)
_LINE3_RE = re.compile(r"^3[\.\)]\s*Sıradaki\s*:\s*(.*)$")
_LINE4_RE = re.compile(r"^4[\.\)]\s*Engel\s*:\s*(.*)$")

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-55 traceability", re.compile(r"\bPLT-55\b")),
    ("UC-PLT-50 traceability", re.compile(r"\bUC-PLT-50\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup"
        ),
    ),
    ("CON squad & port 7102", re.compile(r"kaneo-consent.*7102", re.IGNORECASE)),
    ("NAV squad & port 7101", re.compile(r"kaneo-navigation.*7101", re.IGNORECASE)),
    ("PLT squad & port 7105", re.compile(r"kaneo-platform.*7105", re.IGNORECASE)),
    ("ROA squad & port 7103", re.compile(r"kaneo-roaming.*7103", re.IGNORECASE)),
    ("SEC squad & port 7108", re.compile(r"kaneo-security.*7108", re.IGNORECASE)),
    ("TEL squad & port 7104", re.compile(r"kaneo-telemetry.*7104", re.IGNORECASE)),
    ("PAY squad & port 7107", re.compile(r"kaneo-payments.*7107", re.IGNORECASE)),
    ("INV squad & port 7106", re.compile(r"kaneo-invoicing.*7106", re.IGNORECASE)),
    ("4-line Turkish template", re.compile(r"Tuttuğum kart")),
)


@dataclass(frozen=True)
class SquadRosterEntry:
    squad: str
    agent_role: str
    mcp_server: str
    mcp_port: int
    wip_cards: tuple[str, ...]
    parked_decision_cards: tuple[str, ...] = ()
    preverified_note: str = ""


BASELINE_2026_12_03_ROSTER: dict[str, SquadRosterEntry] = {
    "CON": SquadRosterEntry(
        squad="CON",
        agent_role="consent-agent",
        mcp_server="kaneo-consent",
        mcp_port=7102,
        wip_cards=("CON-3",),
        parked_decision_cards=("CON-2",),
        preverified_note="CON-3 branch feat/con-3-walking-skeleton @66e79f1, no open PR; CON-2 waiting on DEC-29.",
    ),
    "NAV": SquadRosterEntry(
        squad="NAV",
        agent_role="navigation-agent",
        mcp_server="kaneo-navigation",
        mcp_port=7101,
        wip_cards=("NAV-2",),
        preverified_note="NAV-2 In Progress; EV_PNC_mobile repository missing (404), repo creation decision with PO.",
    ),
    "PLT": SquadRosterEntry(
        squad="PLT",
        agent_role="platform-agent",
        mcp_server="kaneo-platform",
        mcp_port=7105,
        wip_cards=("PLT-7",),
        preverified_note="PLT-7 [WS-docs] In Progress, no linked PR yet; EV_PNC_docs main @1529ef3.",
    ),
    "ROA": SquadRosterEntry(
        squad="ROA",
        agent_role="roaming-agent",
        mcp_server="kaneo-roaming",
        mcp_port=7103,
        wip_cards=("ROA-3",),
        preverified_note="ROA-3 [WS-ocpi-model] In Progress, no open PR; ocpi-model main @4877a05.",
    ),
    "SEC": SquadRosterEntry(
        squad="SEC",
        agent_role="security-agent",
        mcp_server="kaneo-security",
        mcp_port=7108,
        wip_cards=("SEC-2",),
        preverified_note="SEC-2 [P0-04] In Progress; no PR or commit found.",
    ),
    "TEL": SquadRosterEntry(
        squad="TEL",
        agent_role="telemetry-agent",
        mcp_server="kaneo-telemetry",
        mcp_port=7104,
        wip_cards=("TEL-1",),
        preverified_note="TEL-1 [WS-telemetry] In Progress, no open PR; telemetry main @98e3770.",
    ),
    "PAY": SquadRosterEntry(
        squad="PAY",
        agent_role="payments-agent",
        mcp_server="kaneo-payments",
        mcp_port=7107,
        wip_cards=(),
        preverified_note="0 In Progress WIP cards (12 Backlog); comments directly on standup card PLT-55.",
    ),
    "INV": SquadRosterEntry(
        squad="INV",
        agent_role="invoicing-agent",
        mcp_server="kaneo-invoicing",
        mcp_port=7106,
        wip_cards=(),
        parked_decision_cards=("INV-1", "INV-2"),
        preverified_note="0 In Progress WIP cards (INV-1, INV-2 parked in Decision Needed on DEC-2); comments on PLT-55.",
    ),
}


@dataclass(frozen=True)
class StandupPolicy:
    enabled: bool
    standup_card_id: str
    ceremony_date: str
    dec_board: str
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "StandupPolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            standup_card_id=str(cfg["standup_card_id"]),
            ceremony_date=str(cfg["ceremony_date"]),
            dec_board=str(cfg["dec_board"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class ParsedStandupReply:
    held_card: str
    since_last: str
    next_step: str
    blocker: str


@dataclass(frozen=True)
class StandupSubmission:
    squad: str
    mcp_server: str
    target_card_id: str
    comment_body: str
    proposed_status: str = ""
    requires_human_decision: bool = False
    dec_card_id: str = ""


@dataclass(frozen=True)
class StandupVerdict:
    allowed: bool
    violations: tuple[str, ...]
    parsed: ParsedStandupReply | None = None


def _normalize_card_ref(raw: str) -> str:
    return raw.strip().upper().replace("#", "-")


def parse_four_line_reply(body: str) -> ParsedStandupReply:
    """Parse a strict 4-line Turkish standup reply; raise ValueError on malformed lines or empty values."""
    lines = [ln.strip() for ln in body.strip().splitlines() if ln.strip()]
    if len(lines) != 4:
        raise ValueError(f"expected exactly 4 non-empty Turkish standup lines, got {len(lines)}")

    m1 = _LINE1_RE.match(lines[0])
    m2 = _LINE2_RE.match(lines[1])
    m3 = _LINE3_RE.match(lines[2])
    m4 = _LINE4_RE.match(lines[3])
    if not (m1 and m2 and m3 and m4):
        raise ValueError("standup reply lines must start with 1..4 Turkish field labels")

    held, since_last, next_step, blocker = (
        m1.group(1).strip(),
        m2.group(1).strip(),
        m3.group(1).strip(),
        m4.group(1).strip(),
    )
    if not (held and since_last and next_step and blocker):
        raise ValueError("all 4 Turkish standup fields must be non-empty")
    return ParsedStandupReply(
        held_card=held,
        since_last=since_last,
        next_step=next_step,
        blocker=blocker,
    )


def evaluate_standup_submission(
    sub: StandupSubmission,
    policy: StandupPolicy,
    *,
    roster: Mapping[str, SquadRosterEntry] = BASELINE_2026_12_03_ROSTER,
) -> StandupVerdict:
    """Validate a squad's standup reply against PLT-55 / [OPS-RULES] ceremony rules."""
    if not policy.enabled:
        return StandupVerdict(allowed=False, violations=("STANDUP_POLICY_DISABLED_FAIL_CLOSED",))

    squad_key = sub.squad.strip().upper()
    entry = roster.get(squad_key)
    if entry is None:
        return StandupVerdict(allowed=False, violations=("STANDUP_UNKNOWN_SQUAD",))

    violations: list[str] = []

    if sub.mcp_server.strip().lower() != entry.mcp_server.lower():
        violations.append("STANDUP_MCP_IDENTITY_MISMATCH")

    target = _normalize_card_ref(sub.target_card_id)
    expected_wips = tuple(_normalize_card_ref(c) for c in entry.wip_cards)
    if expected_wips:
        if target not in expected_wips:
            violations.append("STANDUP_TARGET_MUST_BE_OWN_WIP_CARD")
    else:
        if target != _normalize_card_ref(policy.standup_card_id):
            violations.append("STANDUP_NO_WIP_MUST_COMMENT_ON_STANDUP_CARD")

    if sub.proposed_status.strip().lower() == "done":
        violations.append("STANDUP_FORBIDS_DONE_TRANSITION")

    if sub.requires_human_decision:
        dec_ref = _normalize_card_ref(sub.dec_card_id)
        dec_re = re.compile(rf"^{re.escape(policy.dec_board)}-[1-9][0-9]*$")
        if not dec_re.match(dec_ref):
            violations.append("STANDUP_HUMAN_DECISION_REQUIRES_DEC_CARD")

    parsed: ParsedStandupReply | None = None
    try:
        parsed = parse_four_line_reply(sub.comment_body)
    except ValueError:
        violations.append("STANDUP_FOUR_LINE_TURKISH_FORMAT_REQUIRED")

    if parsed is not None:
        norm_held = _normalize_card_ref(parsed.held_card)
        if expected_wips and not any(w in norm_held for w in expected_wips):
            violations.append("STANDUP_HELD_CARD_MISMATCH")

        ev = parsed.since_last.strip()
        if ev not in ("yok", "bulunamadı"):
            if not (_PR_URL_RE.search(ev) and _HEX40_RE.search(ev)):
                violations.append("STANDUP_EVIDENCE_MUST_BE_PR_AND_40HEX_SHA_OR_YOK_BULUNAMADI")

    return StandupVerdict(
        allowed=len(violations) == 0,
        violations=tuple(violations),
        parsed=parsed if len(violations) == 0 else None,
    )


class StandupLedger:
    """Idempotent JSON ledger for recording verified squad standup replies and rendering Kai's summary."""

    def __init__(
        self,
        path: pathlib.Path,
        *,
        policy: StandupPolicy,
        roster: Mapping[str, SquadRosterEntry] = BASELINE_2026_12_03_ROSTER,
    ) -> None:
        self._path = pathlib.Path(path)
        self._policy = policy
        self._roster = dict(roster)

    def entries(self) -> list[dict[str, Any]]:
        if not self._path.is_file():
            return []
        data = json.loads(self._path.read_text(encoding="utf-8"))
        return list(data.get("entries") or [])

    def record(self, sub: StandupSubmission) -> dict[str, Any]:
        verdict = evaluate_standup_submission(sub, self._policy, roster=self._roster)
        if not verdict.allowed or verdict.parsed is None:
            return {"recorded": False, "duplicate": False, "violations": list(verdict.violations)}

        squad_key = sub.squad.strip().upper()
        target = _normalize_card_ref(sub.target_card_id)
        digest_key = hashlib.sha256(
            f"{self._policy.ceremony_date}|{squad_key}|{target}|{sub.comment_body.strip()}".encode("utf-8")
        ).hexdigest()

        current = self.entries()
        if any(item.get("idempotency_key") == digest_key for item in current):
            return {"recorded": False, "duplicate": True, "violations": [], "idempotency_key": digest_key}

        current.append(
            {
                "idempotency_key": digest_key,
                "ceremony_date": self._policy.ceremony_date,
                "standup_card_id": self._policy.standup_card_id,
                "squad": squad_key,
                "mcp_server": sub.mcp_server.strip().lower(),
                "target_card_id": target,
                "held_card": verdict.parsed.held_card,
                "since_last": verdict.parsed.since_last,
                "next_step": verdict.parsed.next_step,
                "blocker": verdict.parsed.blocker,
                "dec_card_id": _normalize_card_ref(sub.dec_card_id) if sub.dec_card_id.strip() else "",
            }
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "standup_card_id": self._policy.standup_card_id,
            "ceremony_date": self._policy.ceremony_date,
            "workflow_id_pattern": self._policy.workflow_id_pattern,
            "entries": current,
        }
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"recorded": True, "duplicate": False, "violations": [], "idempotency_key": digest_key}

    def render_kai_digest(self) -> str:
        recorded = self.entries()
        seen_squads = {item["squad"] for item in recorded}
        missing = [sq for sq in sorted(self._roster) if sq not in seen_squads]
        lines = [
            f"# Standup Özeti — {self._policy.standup_card_id} ({self._policy.ceremony_date})",
            f"- Kayıtlı cevap sayısı: {len(recorded)} / {len(self._roster)}",
        ]
        for item in recorded:
            lines.append(
                f"- {item['squad']} ({item['target_card_id']}): kanıt={item['since_last']} | engel={item['blocker']}"
            )
        lines.append(f"- Eksik squadlar: {', '.join(missing) if missing else 'yok'}")
        return "\n".join(lines)


def validate_standup_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/status-standup-2026-12-03.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required standup section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
