#!/usr/bin/env python3
"""One-time SmartDock cutover seed CLI (dry-run by default; --apply at cutover only)."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

from orchestrator.intake.adapters.github import PgClaimLedger
from orchestrator.intake.github_writeback import GitHubWriteHTTPClient, run_smartdock_cutover_seed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="One-time SmartDock GitHub Issues cutover seed (dry-run default)")
    ap.add_argument("--cards-json", required=True, help="Runtime snapshot JSON of open SMD cards")
    ap.add_argument("--repo", default="COPUR/SmartDock")
    ap.add_argument("--slug", default="smartdock")
    ap.add_argument("--cred-ref", default="github-app-default")
    ap.add_argument("--apply", action="store_true", help="Apply cutover writes (default is dry-run)")
    args = ap.parse_args(argv)

    cards = json.loads(pathlib.Path(args.cards_json).read_text(encoding="utf-8"))
    res = run_smartdock_cutover_seed(
        cards=cards,
        client=GitHubWriteHTTPClient(),
        ledger=PgClaimLedger(),
        repo=args.repo,
        slug=args.slug,
        cred_ref=args.cred_ref,
        apply=bool(args.apply),
    )
    print(json.dumps(res, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
