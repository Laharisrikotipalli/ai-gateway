#!/usr/bin/env bash
# Usage: wait_healthy.sh [timeout_s] [service...]  — fails if any service is not healthy in time.
set -euo pipefail
TIMEOUT="${1:-300}"; shift || true
SERVICES=("$@")
[ ${#SERVICES[@]} -eq 0 ] && mapfile -t SERVICES < <(docker compose config --services)
deadline=$(( $(date +%s) + TIMEOUT ))
for svc in "${SERVICES[@]}"; do
  while :; do
    cid=$(docker compose ps -q "$svc" 2>/dev/null || true)
    status=$([ -n "$cid" ] && docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid" || echo missing)
    [ "$status" = "healthy" ] && { echo "  ✓ $svc healthy"; break; }
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "  ✗ $svc not healthy after ${TIMEOUT}s (status=$status)" >&2
      docker compose logs --tail 40 "$svc" >&2 || true
      exit 1
    fi
    sleep 3
  done
done
