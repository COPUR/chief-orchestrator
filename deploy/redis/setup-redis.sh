#!/usr/bin/env bash
# Idempotent setup for pinned, loopback-only, AOF-persisted, auth-protected VM Redis service.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
export REDIS_PROJECT="${REDIS_PROJECT:-orch-redis}"
export REDIS_PORT="${REDIS_PORT:-6379}"
export REDIS_SECRET_DIR="${REDIS_SECRET_DIR:-/etc/agent-host-redis}"

PW_FILE="${REDIS_SECRET_DIR}/redis-password"

mkdir -p "${REDIS_SECRET_DIR}"
if [ ! -f "${PW_FILE}" ]; then
  umask 077
  openssl rand -hex 24 > "${PW_FILE}"
  chmod 0640 "${PW_FILE}"
fi

docker compose -p "${REDIS_PROJECT}" -f "${SCRIPT_DIR}/compose.redis.yml" up -d

for _ in $(seq 1 120); do
  status="$(docker inspect -f '{{.State.Health.Status}}' "${REDIS_PROJECT}" 2>/dev/null || echo starting)"
  if [ "${status}" = "healthy" ]; then
    exit 0
  fi
  sleep 0.5
done

echo "Redis container ${REDIS_PROJECT} did not become healthy in time" >&2
exit 1
