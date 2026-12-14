#!/usr/bin/env bash
# Shift-left security gate (free tools only): gitleaks over the whole history, osv-scanner over the lockfiles, trivy fs
# for CRITICAL findings. A missing tool is a failure, never a silent skip.
set -euo pipefail
cd "$(dirname "$0")/.."
for t in gitleaks osv-scanner trivy; do
  command -v "$t" >/dev/null || { echo "ci-security: required tool '$t' is not installed on this runner" >&2; exit 127; }
done
# Scan the full reachable history of HEAD (main + PR commits) without scanning unrelated unmerged remote branches.
gitleaks git --log-opts="HEAD" --redact --no-banner .
osv-scanner scan source --recursive --lockfile=tools/mermaid-check/package-lock.json --lockfile=requirements.txt --lockfile=requirements-dev.txt
trivy fs --quiet --scanners vuln,secret,misconfig --severity CRITICAL --exit-code 1 --skip-dirs tools/mermaid-check/node_modules .
