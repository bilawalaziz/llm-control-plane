#!/usr/bin/env bash
# STEP 2 measurement: the same load test, through the gateway.
#
#   ./loadtest/run_gateway.sh [output-subdir]
#
# Starts a single-worker gateway, waits for it to be healthy, runs the same
# three concurrency levels as the direct baseline, and shuts it down. Output
# goes to loadtest/results/<subdir> (default: gateway).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "${REPO_ROOT}/loadtest/redact.sh"
LOCUST="${REPO_ROOT}/.venv/bin/locust"
PY="${REPO_ROOT}/.venv/bin/python"
SUBDIR="${1:-gateway}"
OUT="${REPO_ROOT}/loadtest/results/${SUBDIR}"
PORT="${LCP_PORT:-8080}"
# A local campaign on loopback, signed with the published development secret.
export LCP_ALLOW_DEV_JWT_SECRET="${LCP_ALLOW_DEV_JWT_SECRET:-true}"
mkdir -p "$OUT"

export LOADTEST_GATEWAY_BASE="http://127.0.0.1:${PORT}"

"$PY" -m uvicorn llm_control_plane.main:app \
  --host 127.0.0.1 --port "$PORT" --log-level warning \
  > "${OUT}/gateway.log" 2>&1 &
GATEWAY_PID=$!
trap 'kill "$GATEWAY_PID" 2>/dev/null || true; wait "$GATEWAY_PID" 2>/dev/null || true' EXIT

echo "waiting for gateway on ${PORT} (pid ${GATEWAY_PID})"
for _ in $(seq 1 100); do
  if curl -sf "http://127.0.0.1:${PORT}/healthz" > /dev/null; then break; fi
  sleep 0.5
done
curl -sf "http://127.0.0.1:${PORT}/healthz" > /dev/null || {
  echo "gateway failed to start; see ${OUT}/gateway.log" >&2
  tail -40 "${OUT}/gateway.log" >&2
  exit 1
}

{
  echo "host: loadtest-host"
  echo "date: $(date -Is)"
  echo "gpu: $(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null || echo unknown)"
  echo "ollama version: $(curl -s http://localhost:11434/api/version || echo unknown)"
  echo "ollama llama-server args: $(pgrep -a llama-server | head -1 || echo none)"
  echo "gateway workers: 1 (single uvicorn process, no reverse proxy)"
  echo "enabled backends: ${LCP_ENABLED_BACKENDS:-cheap}"
  echo "auth required: ${LCP_AUTH_REQUIRED:-unset}"
  echo "cache enabled: ${LCP_CACHE_ENABLED:-unset}"
  echo "model: ${LOADTEST_MODEL:-llama3.2:1b}"
  echo "max_tokens: ${LOADTEST_MAX_TOKENS:-64}"
} | redact > "${OUT}/environment.txt"

declare -A RUNTIME=( [1]=180s [10]=180s [50]=300s )

for USERS in 1 10 50; do
  echo "=== through gateway: ${USERS} concurrent users, ${RUNTIME[$USERS]} ==="
  "$LOCUST" \
    -f "${REPO_ROOT}/loadtest/locustfile_gateway.py" \
    --headless \
    --users "$USERS" \
    --spawn-rate "$USERS" \
    --run-time "${RUNTIME[$USERS]}" \
    --stop-timeout 300 \
    --csv "${OUT}/c${USERS}" \
    --csv-full-history \
    --only-summary \
    2>&1 | redact | tee "${OUT}/c${USERS}.stdout.txt"
done

curl -s "http://127.0.0.1:${PORT}/metrics" > "${OUT}/metrics.prom" || true
echo "done. raw output in ${OUT}"
