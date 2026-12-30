
# BEGIN vm-health-monitor DEN cache limit
# Runs after each DEN job, before the runner can accept the next job.
# GitHub passes RUNNER_NAME to jobs, but not container settings such as START_DOCKER_SERVICE.
if [ "${RUNNER_NAME:-}" = "copur-free-den" ]; then
  den_cache_over_limit=$(docker system df --format '{{.Type}}|{{.Size}}' 2>/dev/null | awk -F '|' '
    $1 == "Images" || $1 == "Build Cache" || $1 == "Containers" {
      n = $2 + 0
      u = $2
      sub(/^[0-9.]+/, "", u)
      u = tolower(u)
      if (u == "kb") n *= 1000
      else if (u == "mb") n *= 1000000
      else if (u == "gb") n *= 1000000000
      else if (u == "tb") n *= 1000000000000
      else if (u == "kib") n *= 1024
      else if (u == "mib") n *= 1048576
      else if (u == "gib") n *= 1073741824
      total += n
    }
    END { if (total > 3221225472) print "yes"; else print "no" }
  ')
  if [ "$den_cache_over_limit" = "yes" ] && [ -z "$(docker ps -q 2>/dev/null)" ]; then
    echo "DEN CI Docker cache exceeds 3 GiB; pruning unused images and build cache."
    docker builder prune --all --force >/dev/null 2>&1 || true
    docker image prune --all --force >/dev/null 2>&1 || true
  fi
fi
# END vm-health-monitor DEN cache limit
