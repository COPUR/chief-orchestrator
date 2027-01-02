"""Weekday daily standup rule and reusable card template generator (PLT-56 / UC-PLT-50 / PLT-F88).

Codifies the [STANDUP-TEMPLATE] weekday standup contract:
- Every business day (Mon–Fri) at 09:00 UTC+3, Kai (`kai` / `po-assistant`) or `product-owner`
  opens `[STATUS-STANDUP YYYY-MM-DD]` on the `PLT` board with `priority="no-priority"`.
- Copies the standardized Turkish 4-line reply contract, per-squad MCP rule (`kaneo-<squad>`),
  human-decision escalation rule (`Decision Needed` + `DEC-<n>`), and Kai's read-only collector
  (`kaneo-read.sh replies <timestamp>`).
- Never closes the previous day's standup card (`Done` is restricted to `cicd-agent` / `product-owner`).
- Provides an idempotent `StandupCardRegistry` so re-running creation for the same weekday never
  creates a duplicate card.

Configuration is injected exclusively from `orchestrator.config.standup_template_env` (single-loader rule).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
import pathlib
import re
from typing import Any, Mapping

_PII_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud)\.com|/Users/[A-Za-z0-9._-]+)"
)

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PLT-56 traceability", re.compile(r"\bPLT-56\b")),
    ("UC-PLT-50 traceability", re.compile(r"\bUC-PLT-50\b")),
    ("PLT-F88 traceability", re.compile(r"\bPLT-F88\b")),
    (
        "workflow ID pattern",
        re.compile(
            r"/plt/daily-tribe-standup/program-docs-governance/mvp-1/standup-rule-template/v01/create-standup-from-template"
        ),
    ),
    ("weekday 09:00 UTC+3 schedule", re.compile(r"09:00.*UTC\+3")),
    ("no-priority rule", re.compile(r"no-priority")),
    ("4-line Turkish reply format", re.compile(r"Tuttuğum kart")),
    ("kaneo-read.sh replies collector", re.compile(r"kaneo-read\.sh replies")),
    ("previous card not closed rule", re.compile(r"Done")),
)


@dataclass(frozen=True)
class StandupTemplatePolicy:
    enabled: bool
    board: str
    schedule_time_utc3: str
    priority: str
    allowed_creators: tuple[str, ...]
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> "StandupTemplatePolicy":
        return cls(
            enabled=bool(cfg["enabled"]),
            board=str(cfg["board"]),
            schedule_time_utc3=str(cfg["schedule_time_utc3"]),
            priority=str(cfg["priority"]),
            allowed_creators=tuple(str(r).lower() for r in cfg["allowed_creators"]),
            workflow_id_pattern=str(cfg["workflow_id_pattern"]),
        )


@dataclass(frozen=True)
class CreateStandupCardRequest:
    actor_role: str
    ceremony_date: str
    board: str = "PLT"
    priority: str = "no-priority"
    previous_card_id: str = ""
    close_previous_card: bool = False


@dataclass(frozen=True)
class StandupCardSpec:
    title: str
    board: str
    priority: str
    ceremony_date: str
    schedule_time_utc3: str
    previous_card_id: str
    body: str


@dataclass(frozen=True)
class CreateStandupCardVerdict:
    allowed: bool
    violations: tuple[str, ...]
    card_spec: StandupCardSpec | None = None


def render_standup_card_body(ceremony_date: str, *, schedule_time_utc3: str = "09:00") -> str:
    """Render the standardized Turkish standup card body copied from [STANDUP-TEMPLATE] (PLT-56)."""
    return (
        f"**Repository:** all\n\n"
        f"# Statü toplantısı (standup) — {ceremony_date} ({schedule_time_utc3} UTC+3)\n\n"
        f"Yöneten: Kai (`po-assistant`), `product-owner` adına. Toplantı Kaneo üzerinden yapılır.\n"
        f"Her squad ajanı **kendi MCP sunucusuyla** (`kaneo-<squad>`) kendi WIP kartına 4 satırlık yorum yazar; "
        f"WIP kartı olmayan squad bu standup kartına yorum yazar.\n\n"
        f"**Cevap formatı (4 satır, Türkçe):**\n"
        f"1. Tuttuğum kart:\n"
        f"2. Son standup'tan beri yaptığım (PR linki + 40 haneli SHA ya da \"yok\" / \"bulunamadı\"):\n"
        f"3. Sıradaki:\n"
        f"4. Engel:\n\n"
        f"**Kurallar (`[OPS-RULES]` / `PLT-56`):**\n"
        f"- Engel insan kararı gerektiriyorsa: kart `Decision Needed` + `DEC-<n>` kartı; karar yalnız `product-owner`'dadır.\n"
        f"- Kai cevapları `~/kaneo-pm-work/kaneo-read.sh replies <zaman>` ile toplar ve özetini bu standup kartına yorum olarak yazar.\n"
        f"- Önceki günün standup kartı kapatılmaz (`Done` yalnız `cicd-agent` / `product-owner`); okunduktan sonra olduğu yerde kalır.\n"
        f"- Kaneo'da otomatik tekrarlayan kart özelliği yoktur; her iş günü {schedule_time_utc3} (UTC+3) bu sözleşme ile tekil kart açılır.\n"
    )


def evaluate_create_request(
    req: CreateStandupCardRequest,
    policy: StandupTemplatePolicy,
) -> CreateStandupCardVerdict:
    """Validate a weekday standup card creation request and produce the canonical card spec."""
    if not policy.enabled:
        return CreateStandupCardVerdict(
            allowed=False,
            violations=("STANDUP_TEMPLATE_DISABLED_FAIL_CLOSED",),
        )

    violations: list[str] = []

    if req.actor_role.strip().lower() not in policy.allowed_creators:
        violations.append("STANDUP_TEMPLATE_CREATOR_NOT_AUTHORIZED")

    parsed_date: date | None = None
    try:
        parsed_date = date.fromisoformat(req.ceremony_date.strip())
    except ValueError:
        violations.append("STANDUP_TEMPLATE_INVALID_DATE")

    if parsed_date is not None and parsed_date.weekday() >= 5:
        violations.append("STANDUP_TEMPLATE_WEEKDAY_ONLY")

    if req.board.strip().upper() != policy.board.upper():
        violations.append("STANDUP_TEMPLATE_BOARD_MISMATCH")

    if req.priority.strip().lower() != policy.priority.lower():
        violations.append("STANDUP_TEMPLATE_PRIORITY_MUST_BE_NO_PRIORITY")

    if req.close_previous_card:
        violations.append("STANDUP_TEMPLATE_FORBIDS_CLOSING_PREVIOUS_CARD")

    if violations:
        return CreateStandupCardVerdict(allowed=False, violations=tuple(violations))

    iso_date = parsed_date.isoformat()  # type: ignore[union-attr]
    spec = StandupCardSpec(
        title=f"[STATUS-STANDUP {iso_date}] Squad statü toplantısı — cevaplar WIP kartlarına yorum olarak",
        board=policy.board,
        priority=policy.priority,
        ceremony_date=iso_date,
        schedule_time_utc3=policy.schedule_time_utc3,
        previous_card_id=req.previous_card_id.strip().upper(),
        body=render_standup_card_body(iso_date, schedule_time_utc3=policy.schedule_time_utc3),
    )
    return CreateStandupCardVerdict(allowed=True, violations=(), card_spec=spec)


class StandupCardRegistry:
    """Idempotent JSON registry ensuring at most one [STATUS-STANDUP YYYY-MM-DD] card per business day."""

    def __init__(self, path: pathlib.Path, *, policy: StandupTemplatePolicy) -> None:
        self._path = pathlib.Path(path)
        self._policy = policy

    def list_cards(self) -> list[dict[str, Any]]:
        if not self._path.is_file():
            return []
        data = json.loads(self._path.read_text(encoding="utf-8"))
        return list(data.get("cards") or [])

    def create_card(self, req: CreateStandupCardRequest) -> dict[str, Any]:
        verdict = evaluate_create_request(req, self._policy)
        if not verdict.allowed or verdict.card_spec is None:
            return {"created": False, "duplicate": False, "violations": list(verdict.violations)}

        spec = verdict.card_spec
        cards = self.list_cards()
        for existing in cards:
            if existing.get("ceremony_date") == spec.ceremony_date and existing.get("board") == spec.board:
                return {
                    "created": False,
                    "duplicate": True,
                    "violations": [],
                    "title": existing["title"],
                    "ceremony_date": spec.ceremony_date,
                }

        cards.append(
            {
                "ceremony_date": spec.ceremony_date,
                "board": spec.board,
                "priority": spec.priority,
                "schedule_time_utc3": spec.schedule_time_utc3,
                "title": spec.title,
                "previous_card_id": spec.previous_card_id,
                "body": spec.body,
            }
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "workflow_id_pattern": self._policy.workflow_id_pattern,
            "cards": cards,
        }
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {
            "created": True,
            "duplicate": False,
            "violations": [],
            "title": spec.title,
            "ceremony_date": spec.ceremony_date,
        }


def validate_standup_template_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/daily-standup-template.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required standup template section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
