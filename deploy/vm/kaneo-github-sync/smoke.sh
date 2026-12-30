#!/usr/bin/env bash
# Smoke test: unit tests + dry-run (no writes). Output is anonymized by the sync logger.
set -euo pipefail
cd "$(dirname "$0")"
.venv/bin/pytest -q -p no:cacheprovider >/tmp/kgs-smoke-tests.log 2>&1 || { echo "smoke: unit tests FAILED"; exit 1; }
python3 sync.py --report reports/smoke-latest.json >/tmp/kgs-smoke-sync.log 2>&1 || { echo "smoke: dry-run FAILED"; sed 's#/[^ ]*#[path]#g' /tmp/kgs-smoke-sync.log | tail -3; exit 1; }
python3 - <<'PY'
import json
r = json.load(open("reports/smoke-latest.json"))
print("smoke: OK", "; ".join("%s pending add=%d update=%d archive=%d" % (b["board"], b["planned"]["add"], b["planned"]["update"], b["planned"]["archive"]) for b in r["boards"]))
PY
