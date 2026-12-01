#!/usr/bin/env bash
# Wait for the live-test services and create the Langfuse storage bucket.
set -euo pipefail

wait_for() {
  local name=$1 cmd=$2
  for _ in $(seq 1 120); do
    if eval "$cmd" >/dev/null 2>&1; then echo "ready: $name"; return 0; fi
    sleep 2
  done
  echo "timed out waiting for $name" >&2
  return 1
}

wait_for qdrant "curl -sf localhost:6333/healthz"
wait_for postgres "docker compose -f $(dirname "$0")/docker-compose.yml exec -T pgvector pg_isready -U postgres"
wait_for s3 "curl -s -o /dev/null localhost:8333"
curl -s -X PUT localhost:8333/langfuse >/dev/null || true
wait_for langfuse "curl -sf localhost:3000/api/public/health"
echo "all live-test services are up; now: source $(dirname "$0")/env.sh"
