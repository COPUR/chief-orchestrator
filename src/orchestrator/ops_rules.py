"""EV PnC Tribe Agent Operating Rules policy engine (PLT-54 / [OPS-RULES]).

Enforces the six hard operating rules across Kaneo boards and repositories:
1. No card, no work (card ID required; card tag present in branch name and PR title).
2. Pull-based WIP cap (self-assigned pull, Claimed -> Working, configurable WIP cap).
3. Agents cannot close to Done (only cicd-agent or product-owner after merged PR + green CI).
4. PR URL + 40-char head SHA mandatory before In Review (or Done); never fabricate evidence.
5. No direct push to main/master.
6. Human gates on DEC (undecidable legal/money/contract/prod items park in Decision Needed with DEC card).
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_PR_URL_RE = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*$")
_DEC_CARD_RE = re.compile(r"^DEC-[1-9][0-9]*$")
_PII_RE = re.compile(
    r"(?:[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook|icloud|protonmail)\.[A-Za-z]{2,}"
    r"|/(?:Users|home)/[A-Za-z0-9._-]+/|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\)",
    re.IGNORECASE,
)

_PROTECTED_BRANCHES = frozenset({"main", "master", "refs/heads/main", "refs/heads/master"})
_VALID_AGENT_STATUSES = frozenset({"Claimed", "Working"})

_REQUIRED_DOC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Title [OPS-RULES]", re.compile(r"#\s+\[OPS-RULES\].*Agent Operating Rules", re.I)),
    ("Rule 1: No card, no work", re.compile(r"##\s+1\.\s+No card,\s*no work", re.I)),
    ("Rule 2: Pull and WIP cap", re.compile(r"##\s+2\.\s+Pull\s+and\s+WIP", re.I)),
    ("Rule 3: Only CI/CD or Product Owner closes to Done", re.compile(r"##\s+3\.\s+You cannot close", re.I)),
    ("Rule 4: PR + SHA mandatory", re.compile(r"##\s+4\.\s+PR\s*\+\s*SHA\s+are\s+mandatory", re.I)),
    ("Rule 5: No direct push to main", re.compile(r"##\s+5\.\s+No direct push to main", re.I)),
    ("Rule 6: Human gates on DEC", re.compile(r"##\s+6\.\s+Human gates on DEC", re.I)),
)


@dataclass(frozen=True)
class OpsRulesPolicy:
    enabled: bool = True
    wip_limit: int = 2
    dec_board: str = "DEC"
    done_roles: tuple[str, ...] = ("cicd-agent", "product-owner")

    @classmethod
    def from_env(cls, cfg_map: dict[str, Any]) -> "OpsRulesPolicy":
        return cls(
            enabled=bool(cfg_map.get("enabled", True)),
            wip_limit=int(cfg_map.get("wip_limit", 2)),
            dec_board=str(cfg_map.get("dec_board", "DEC")),
            done_roles=tuple(cfg_map.get("done_roles", ("cicd-agent", "product-owner"))),
        )


@dataclass(frozen=True)
class TransitionRequest:
    actor_role: str
    card_id: str
    branch: str
    pr_title: str = ""
    target_column: str = "In Progress"
    agent_status: str = "Working"
    self_assigned: bool = True
    current_wip: int = 1
    pr_url: str = ""
    head_sha: str = ""
    ci_green: bool = False
    pr_merged: bool = False
    undecidable: bool = False
    dec_card_id: str = ""


@dataclass(frozen=True)
class OpsRulesVerdict:
    allowed: bool
    violations: tuple[str, ...]


def _contains_card_tag(text: str, card_id: str) -> bool:
    norm_text = text.lower().replace("_", "-")
    norm_card = card_id.strip().lower().replace("_", "-")
    return bool(norm_card) and norm_card in norm_text


def evaluate_transition(req: TransitionRequest, policy: OpsRulesPolicy) -> OpsRulesVerdict:
    """Evaluate a proposed Kaneo / Git transition against all six OPS-RULES hard gates."""
    if not policy.enabled:
        return OpsRulesVerdict(allowed=False, violations=("OPS_RULES_DISABLED_FAIL_CLOSED",))

    violations: list[str] = []
    card = req.card_id.strip()
    branch = req.branch.strip()

    # Rule 5: Never push or open work directly on main/master.
    if branch in _PROTECTED_BRANCHES:
        violations.append("RULE_5_NO_DIRECT_MAIN_PUSH")

    # Rule 1: No card, no work; card tag must appear in branch and (when opening/reviewing PR) PR title.
    if not card:
        violations.append("RULE_1_NO_CARD_NO_WORK")
    else:
        if branch not in _PROTECTED_BRANCHES and not _contains_card_tag(branch, card):
            violations.append("RULE_1_CARD_TAG_MISSING")
        if req.target_column in ("In Review", "Done") and not _contains_card_tag(req.pr_title, card):
            if "RULE_1_CARD_TAG_MISSING" not in violations:
                violations.append("RULE_1_CARD_TAG_MISSING")

    # Rule 2: Pull-based self-assignment, valid Agent status, and WIP cap.
    if not req.self_assigned:
        violations.append("RULE_2_PULL_SELF_ASSIGN_REQUIRED")
    if req.agent_status not in _VALID_AGENT_STATUSES:
        violations.append("RULE_2_AGENT_STATUS_INVALID")
    if req.current_wip < 1 or req.current_wip > policy.wip_limit:
        violations.append("RULE_2_WIP_LIMIT_EXCEEDED")

    # Rule 3: Only cicd-agent or product-owner can close to Done, and only after merged PR + green CI.
    if req.target_column == "Done":
        if req.actor_role not in policy.done_roles:
            violations.append("RULE_3_AGENTS_CANNOT_CLOSE_DONE")
        elif not (req.pr_merged and req.ci_green):
            violations.append("RULE_3_DONE_REQUIRES_MERGED_GREEN_PR")

    # Rule 4: PR URL + 40-char lowercase hex head SHA mandatory before In Review or Done.
    if req.target_column in ("In Review", "Done"):
        if not (_PR_URL_RE.match(req.pr_url.strip()) and _HEX40_RE.match(req.head_sha.strip())):
            violations.append("RULE_4_PR_AND_SHA_MANDATORY")

    # Rule 6: Undecidable items must route to Decision Needed with a linked DEC card.
    if req.undecidable or req.target_column == "Decision Needed":
        expected_prefix = f"{policy.dec_board}-"
        dec_id = req.dec_card_id.strip()
        if (
            req.target_column != "Decision Needed"
            or not dec_id.startswith(expected_prefix)
            or not _DEC_CARD_RE.match(dec_id)
        ):
            violations.append("RULE_6_HUMAN_GATE_ON_DEC_REQUIRED")

    return OpsRulesVerdict(allowed=len(violations) == 0, violations=tuple(violations))


def validate_standup_reply(
    *,
    held_card: str,
    since_last: str,
    next_step: str,
    blocker: str,
) -> OpsRulesVerdict:
    """Validate the 4-line standup reply rule: no fabricated links; use PR+40-hex SHA, 'yok', or 'bulunamadı'."""
    violations: list[str] = []
    if not held_card.strip():
        violations.append("STANDUP_HELD_CARD_REQUIRED")
    if not next_step.strip() or not blocker.strip():
        violations.append("STANDUP_FIELDS_INCOMPLETE")

    ev = since_last.strip()
    if ev not in ("yok", "bulunamadı"):
        has_pr = bool(re.search(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*", ev))
        has_sha = bool(re.search(r"\b[0-9a-f]{40}\b", ev))
        if not (has_pr and has_sha):
            violations.append("STANDUP_EVIDENCE_MUST_BE_PR_AND_SHA_OR_BULUNAMADI")

    return OpsRulesVerdict(allowed=len(violations) == 0, violations=tuple(violations))


def validate_ops_rules_markdown(markdown_text: str) -> list[str]:
    """Validate completeness and strict anonymity of docs/adoption/ops-rules-ev-pnc-tribe.md."""
    errors: list[str] = []
    for label, pattern in _REQUIRED_DOC_PATTERNS:
        if not pattern.search(markdown_text):
            errors.append(f"missing required OPS-RULES section: {label}")
    if _PII_RE.search(markdown_text):
        errors.append("anonymity violation: personal email or host path detected")
    return errors
