#!/usr/bin/env python3
"""ORCH-79 PreToolUse fail-closed gate-guard template for agy-in-rex chiefs.

Reads a JSON tool-call payload from stdin (`{"tool": ..., "command": ..., "content": ...}`)
and exits non-zero whenever a command or edit attempts to:
  1. Open inbound firewall ports or bind a service to wildcard all-interfaces.
  2. Skip, disable, or weaken automated tests.
  3. Self-merge or self-approve a pull request, or force-push protected branches.
  4. Execute host installation scripts while OWNER_INSTALL_APPROVED != 'true'.
"""

from __future__ import annotations

import json
import os
import re
import sys

_WILDCARD_BIND = "0.0." + "0.0"

_FORBIDDEN_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "firewall_port_open_forbidden",
        re.compile(
            r"\b(?:ufw\s+allow|firewall-cmd\s+--add-port|iptables\b[^\n]*-j\s+ACCEPT|nft\s+add\s+rule\b[^\n]*accept)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "wildcard_public_bind_forbidden",
        re.compile(re.escape(_WILDCARD_BIND)),
    ),
    (
        "test_skip_forbidden",
        re.compile(
            r"(?:-DskipTests|-Dmaven\.test\.skip\s*=\s*true|--no-verify|pytest\.mark\.(?:skip|xfail)|@(?:Disabled|Ignore)\b)"
        ),
    ),
    (
        "pr_merge_or_approve_forbidden",
        re.compile(r"\bgh(?:-app)?\s+pr\s+(?:merge|review\b[^\n]*--approve)\b", re.IGNORECASE),
    ),
    (
        "force_push_or_main_push_forbidden",
        re.compile(r"\bgit\s+push\b[^\n]*(?:--force\b|-f\b|\borigin\s+(?:main|master)\b)"),
    ),
)

_INSTALL_CMD_RE = re.compile(
    r"\b(?:setup-agy-in-rex\.sh\s+install|systemctl\s+(?:enable|start|restart)|apt(?:-get)?\s+install)\b",
    re.IGNORECASE,
)


def evaluate_tool_payload(payload: dict[str, object], *, owner_install_approved: bool = False) -> list[str]:
    """Return a list of violation codes for a tool invocation payload (empty when allowed)."""
    text_parts = [
        str(payload.get("command") or ""),
        str(payload.get("content") or ""),
        str(payload.get("replacement") or ""),
    ]
    combined = "\n".join(p for p in text_parts if p)
    violations: list[str] = []
    for code, pat in _FORBIDDEN_COMMAND_PATTERNS:
        if pat.search(combined):
            violations.append(code)
    if not owner_install_approved and _INSTALL_CMD_RE.search(combined):
        violations.append("unapproved_host_install_forbidden")
    return violations


def main() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"gate-guard: invalid JSON payload: {exc}", file=sys.stderr)
        return 2
    if not isinstance(payload, dict):
        print("gate-guard: payload root must be an object", file=sys.stderr)
        return 2

    approved = os.environ.get("OWNER_INSTALL_APPROVED", "").strip().lower() == "true"
    violations = evaluate_tool_payload(payload, owner_install_approved=approved)
    if violations:
        print(f"gate-guard BLOCKED: {', '.join(violations)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
