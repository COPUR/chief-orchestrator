#!/usr/bin/env python3
"""Reconcile gate debt lifecycle. Dry-run by default; --apply writes resolutions through the debt store."""
from __future__ import annotations

import argparse
import json
import sys

from orchestrator import debt_reconcile as DR


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="apply resolutions (default: dry-run)")
    ap.add_argument("--family", action="append", default=None)
    ap.add_argument("--audit", default=None)
    args = ap.parse_args(argv)
    if args.audit:
        DR.set_debt_reconcile_hooks(audit_path=args.audit)
    res = DR.run_configured_reconcile(apply=bool(args.apply), families=args.family)
    json.dump(res, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
