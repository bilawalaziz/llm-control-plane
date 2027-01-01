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
source "${REPO_ROOT}/loadtest/redact.sh"
LOCUST="${REPO_ROOT}/.venv/bin/locust"
PY="${REPO_ROOT}/.venv/bin/python"
OUT="${REPO_ROOT}/loadtest/results/cache"
PORT="${LCP_PORT:-8080}"
# A local campaign on loopback, signed with the published development secret.
export LCP_ALLOW_DEV_JWT_SECRET="${LCP_ALLOW_DEV_JWT_SECRET:-true}"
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
for SF in false true; do
for UNIQUE in 8 64 512; do
  echo "=== ${UNIQUE} distinct prompts, single_flight=${SF} ==="
  export LCP_CACHE_SINGLE_FLIGHT="$SF"
  docker exec lcp-redis sh -c "redis-cli --scan --pattern 'lcp:cache:*' | xargs -r redis-cli del" >/dev/null 2>&1 || true

  "$PY" -m uvicorn llm_control_plane.main:app \
    --host 127.0.0.1 --port "$PORT" --log-level warning \
    > "${OUT}/gateway-u${UNIQUE}-sf${SF}.log" 2>&1 &
  GW=$!
  for _ in $(seq 1 100); do
    curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null && break
    sleep 0.5
  done

  # One real request before committing to the arm. run_ab.sh has carried this
  # since a campaign silently measured 50,524 auth failures and wrote plausible
  # CSVs full of percentiles for the error path; the same applies here.
  PROBE="$(curl -s -o /dev/null -w '%{http_code}' -X POST \
    "http://127.0.0.1:${PORT}/v1/chat/completions" \
    -H "Authorization: Bearer ${LOADTEST_TOKEN}" -H 'content-type: application/json' \
    -d "{\"model\":\"${LOADTEST_MODEL:-llama3.2:1b}\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"probe\"}]}")"
  if [ "$PROBE" != "200" ]; then
    echo "preflight returned HTTP ${PROBE}; refusing to measure the error path" >&2
    kill "$GW" 2>/dev/null || true
    exit 1
  fi
  # The probe just populated a cache entry. Flush again so the arm starts cold.
  docker exec lcp-redis sh -c "redis-cli --scan --pattern 'lcp:cache:*' | xargs -r redis-cli del" >/dev/null 2>&1 || true

  LOADTEST_UNIQUE_PROMPTS="$UNIQUE" "$LOCUST" \
    -f "${REPO_ROOT}/loadtest/locustfile_gateway.py" \
    --headless -u "$USERS" -r "$USERS" -t "$RUNTIME" \
    --csv "${OUT}/u${UNIQUE}-sf${SF}" --only-summary \
    2>&1 | redact > "${OUT}/u${UNIQUE}-sf${SF}.stdout.txt" || true

  # Scrape the gateway's own counters before it goes away. locust cannot see
  # these -- a cache hit and a miss are both HTTP 200 from its side.
  curl -s "http://127.0.0.1:${PORT}/metrics" > "${OUT}/u${UNIQUE}-sf${SF}.metrics.txt"

  kill "$GW" 2>/dev/null || true
  wait "$GW" 2>/dev/null || true
done
done

echo
"$PY" "${REPO_ROOT}/loadtest/summarize_cache.py" "$OUT"
