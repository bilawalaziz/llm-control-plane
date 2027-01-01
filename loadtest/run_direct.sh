#!/usr/bin/env bash
# STEP 1 baseline: load test the model backend directly, no gateway in the path.
#
#   ./loadtest/run_direct.sh
#
# Writes locust CSVs and the raw stdout of each run to
# loadtest/results/direct/. Both are committed to the repo so the README
# numbers can be reproduced rather than taken on trust.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "${REPO_ROOT}/loadtest/redact.sh"
LOCUST="${REPO_ROOT}/.venv/bin/locust"
OUT="${REPO_ROOT}/loadtest/results/direct"
mkdir -p "$OUT"

# Run times are chosen for sample count, not symmetry. A warm serial request
# takes ~1.8 s, and the backend serves one at a time, so higher concurrency
# needs a longer window to complete enough requests for a p99 to mean anything.
# Even so the p99 at 50 users rests on a handful of samples -- the README says
# so rather than presenting it as a precise figure.
declare -A RUNTIME=( [1]=180s [10]=180s [50]=300s )

{
  echo "host: loadtest-host"
  echo "date: $(date -Is)"
  echo "gpu: $(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null || echo unknown)"
  echo "ollama version: $(curl -s http://localhost:11434/api/version || echo unknown)"
  echo "ollama llama-server args: $(pgrep -a llama-server | head -1 || echo none)"
  echo "model: ${LOADTEST_MODEL:-llama3.2:1b}"
  echo "max_tokens: ${LOADTEST_MAX_TOKENS:-64}"
} | redact > "${OUT}/environment.txt"

for USERS in 1 10 50; do
  echo "=== direct baseline: ${USERS} concurrent users, ${RUNTIME[$USERS]} ==="
  "$LOCUST" \
    -f "${REPO_ROOT}/loadtest/locustfile_direct.py" \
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

echo "done. raw output in ${OUT}"
