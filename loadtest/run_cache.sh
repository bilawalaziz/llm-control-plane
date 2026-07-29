#!/usr/bin/env bash
# Cache campaign: hit rate as a function of how often the workload repeats.
#
#   ./loadtest/run_cache.sh
#
# A single cache hit-rate number is not a property of the cache. It is a
# property of the traffic: feed a cache eight distinct prompts and a few hundred
# requests and it will report ~95%, which says nothing except that the corpus
# was small. So this sweeps the number of distinct prompts and reports the hit
# rate against it, alongside the two figures that *are* cache properties --
# what a hit costs in latency versus a miss, and the modelled spend avoided.
#
# Output: loadtest/results/cache/
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCUST="${REPO_ROOT}/.venv/bin/locust"
PY="${REPO_ROOT}/.venv/bin/python"
OUT="${REPO_ROOT}/loadtest/results/cache"
PORT="${LCP_PORT:-8080}"
USERS="${CACHE_USERS:-4}"
RUNTIME="${CACHE_RUNTIME:-90s}"

mkdir -p "$OUT"
export LOADTEST_GATEWAY_BASE="http://127.0.0.1:${PORT}"
export LCP_CACHE_ENABLED=true

LOADTEST_TOKEN="$("$PY" "${REPO_ROOT}/scripts/mint_token.py" "${LOADTEST_SUBJECT:-acme-prod}")" || {
  echo "could not mint a token" >&2; exit 1; }
export LOADTEST_TOKEN

# Each pool size gets a fresh gateway *and* a flushed cache. Carrying entries
# between arms would credit the next arm with the previous one's warm keys, and
# the whole point is that each arm's hit rate follows from its own repeat rate.
for UNIQUE in 8 64 512; do
  echo "=== ${UNIQUE} distinct prompts ==="
  docker exec lcp-redis sh -c "redis-cli --scan --pattern 'lcp:cache:*' | xargs -r redis-cli del" >/dev/null 2>&1 || true

  "$PY" -m uvicorn llm_control_plane.main:app \
    --host 127.0.0.1 --port "$PORT" --log-level warning \
    > "${OUT}/gateway-u${UNIQUE}.log" 2>&1 &
  GW=$!
  for _ in $(seq 1 100); do
    curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null && break
    sleep 0.5
  done

  LOADTEST_UNIQUE_PROMPTS="$UNIQUE" "$LOCUST" \
    -f "${REPO_ROOT}/loadtest/locustfile_gateway.py" \
    --headless -u "$USERS" -r "$USERS" -t "$RUNTIME" \
    --csv "${OUT}/u${UNIQUE}" --only-summary \
    > "${OUT}/u${UNIQUE}.stdout.txt" 2>&1 || true

  # Scrape the gateway's own counters before it goes away. locust cannot see
  # these -- a cache hit and a miss are both HTTP 200 from its side.
  curl -s "http://127.0.0.1:${PORT}/metrics" > "${OUT}/u${UNIQUE}.metrics.txt"

  kill "$GW" 2>/dev/null || true
  wait "$GW" 2>/dev/null || true
done

echo
"$PY" "${REPO_ROOT}/loadtest/summarize_cache.py" "$OUT"
