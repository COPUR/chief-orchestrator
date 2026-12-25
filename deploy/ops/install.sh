#!/usr/bin/env bash
# Reproducible idempotent installer for ops_platform systemd service and timer units.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHONPATH="${REPO_ROOT}/src" python3 -c "
from orchestrator import config as C
from orchestrator.ops_platform import install_ops_units
res = install_ops_units(C.load())
if not res['ok']:
    raise SystemExit(res['reason'])
"
