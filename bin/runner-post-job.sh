#!/bin/sh
# Artifact Steward: self-hosted runner post-job hook (ACTIONS_RUNNER_HOOK_JOB_COMPLETED). Runs INSIDE the runner container after
# every job. Install steps: docs/runner-post-job-hook.md (not installed automatically; runner config is changed only by Ali).
# 1) empties the job's _temp and its workspace checkout (only paths under $RUNNER_WORKDIR), 2) prunes the runner's own DinD daemon
# when STEWARD_DIND=1, 3) deletes the job's kind clusters (*-<run_id>), 4) drops a ci_job_done event into $STEWARD_SPOOL_DIR.
# Never touches volumes, the tool cache (_tool) or anything outside $RUNNER_WORKDIR. Prints no environment values (no tokens).
set -u
WORK="${RUNNER_WORKDIR:-}"
log() { printf 'steward-post-job: %s\n' "$1"; }
case "$WORK" in ""|"/"|"/root"|"/home"|"/tmp") log "refuse: RUNNER_WORKDIR unset or too broad"; exit 2;; esac
WORK="$(cd "$WORK" 2>/dev/null && pwd -P)" || { log "refuse: RUNNER_WORKDIR missing"; exit 2; }

inside() { # $1 resolved path strictly under $WORK
  case "$1" in "$WORK"/?*) return 0;; *) return 1;; esac
}

if [ -d "$WORK/_temp" ]; then
  find "$WORK/_temp" -mindepth 1 -maxdepth 1 -exec rm -rf {} + && log "_temp emptied"
fi

WS="${GITHUB_WORKSPACE:-}"
if [ -n "$WS" ] && [ -d "$WS" ]; then
  RWS="$(cd "$WS" && pwd -P)"
  if inside "$RWS" && [ ! -L "$WS" ]; then
    find "$RWS" -mindepth 1 -maxdepth 1 -exec rm -rf {} + && log "workspace emptied"
  else
    log "refuse: GITHUB_WORKSPACE is not under RUNNER_WORKDIR"
  fi
fi

if [ "${STEWARD_DIND:-0}" = "1" ] && command -v docker >/dev/null 2>&1; then
  docker container prune -f >/dev/null 2>&1
  docker image prune -af --filter until=24h >/dev/null 2>&1
  docker builder prune -af --filter until=24h >/dev/null 2>&1
  log "dind pruned"
fi

RUN="${GITHUB_RUN_ID:-}"
if [ -n "$RUN" ] && command -v kind >/dev/null 2>&1; then
  for c in $(kind get clusters 2>/dev/null); do
    case "$c" in *-"$RUN") kind delete cluster --name "$c" >/dev/null 2>&1 && log "kind cluster $c deleted";; esac
  done
fi

SP="${STEWARD_SPOOL_DIR:-}"
if [ -n "$SP" ] && [ -d "$SP" ] && [ -w "$SP" ]; then
  PR=""
  case "${GITHUB_REF:-}" in refs/pull/*/merge) PR="$(printf '%s' "$GITHUB_REF" | cut -d/ -f3)";; esac
  BR="${GITHUB_HEAD_REF:-${GITHUB_REF_NAME:-}}"
  esc() { printf '%s' "$1" | sed 's/[^A-Za-z0-9._\/:-]//g'; }
  f="$SP/ci-${RUN:-0}-$(date +%s)-$$.json"
  printf '{"type":"ci_job_done","repo":"%s","branch":"%s","sha":"%s","pr":%s,"data":{"run_id":"%s","runner":"%s","hook_cleaned":true}}\n' \
    "$(esc "${GITHUB_REPOSITORY:-}")" "$(esc "$BR")" "$(esc "${GITHUB_SHA:-}")" "${PR:-null}" "$(esc "$RUN")" "$(esc "${STEWARD_RUNNER_CONTAINER:-${RUNNER_NAME:-}}")" > "$f.tmp" \
    && mv "$f.tmp" "$f" && log "event spooled"
fi
exit 0
