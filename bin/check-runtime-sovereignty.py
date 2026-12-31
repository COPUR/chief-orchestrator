#!/usr/bin/env python3
"""CLI check script for ORCH-38 ([DM-SOV 4/14]): Isolated rented runtime, approved region, owner-only access.

Loads access policy exclusively through `orchestrator.config.load()`, verifies region,
dedicated project isolation, sharing == owner_only, and strong MFA, and exits non-zero
to block the run fail-closed on any violation.
"""

from __future__ import annotations

import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from orchestrator.decision_llm.runtime_sovereignty import run_cli  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    code, payload = run_cli(argv)
    print(json.dumps(payload, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
