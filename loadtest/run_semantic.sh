#!/usr/bin/env bash
# Semantic-cache campaign: what a measured threshold is worth on real traffic.
#
#   ./loadtest/run_semantic.sh
#
# The offline sweep in evals/ says 0.95 serves 37.5% of paraphrases for a 5%
# false-hit rate on an adversarial set. This asks the online question that does
# not follow from it: on a workload of eight questions asked five ways each, how
# many requests actually stop reaching a backend, and what does the extra
# embedding round trip cost every request that still does?
#
# Arms: semantic off, then on at three thresholds. Same workload, same seed
# corpus, fresh gateway and flushed state per arm.
#
# Output: loadtest/results/semantic/
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "${REPO_ROOT}/loadtest/redact.sh"
LOCUST="${REPO_ROOT}/.venv/bin/locust"
PY="${REPO_ROOT}/.venv/bin/python"
OUT="${REPO_ROOT}/loadtest/results/semantic"
PORT="${LCP_PORT:-8080}"
# A local campaign on loopback, signed with the published development secret.
export LCP_ALLOW_DEV_JWT_SECRET="${LCP_ALLOW_DEV_JWT_SECRET:-true}"
USERS="${SEMANTIC_USERS:-4}"
RUNTIME="${SEMANTIC_RUNTIME:-90s}"
MODEL="${LOADTEST_MODEL:-llama3.2:1b}"

mkdir -p "$OUT"
export LOADTEST_GATEWAY_BASE="http://127.0.0.1:${PORT}"
export LCP_CACHE_ENABLED=true

LOADTEST_TOKEN="$("$PY" "${REPO_ROOT}/scripts/mint_token.py" "${LOADTEST_SUBJECT:-acme-prod}")" || {
  echo "could not mint a token" >&2; exit 1; }
export LOADTEST_TOKEN

flush_state() {
  # Both keyspaces, every arm. Carrying either between arms would credit an arm
  # with the previous one's warm entries, and each arm's whole claim is what its
  # own threshold did to its own traffic.
  docker exec lcp-redis sh -c \
    "redis-cli --scan --pattern 'lcp:cache:*' | xargs -r redis-cli del" >/dev/null 2>&1 || true
  docker exec lcp-redis sh -c \
    "redis-cli --scan --pattern 'lcp:semantic:*' | xargs -r redis-cli del" >/dev/null 2>&1 || true
}

# off = the control. Without it the semantic arms have nothing to be compared
# against and "upstream calls fell" is unfalsifiable.
for ARM in off 0.90 0.93 0.95; do
  echo "=== semantic threshold: ${ARM} ==="
  if [ "$ARM" = "off" ]; then
    export LCP_SEMANTIC_CACHE_ENABLED=false
    unset LCP_SEMANTIC_THRESHOLD || true
  else
    export LCP_SEMANTIC_CACHE_ENABLED=true
    export LCP_SEMANTIC_THRESHOLD="$ARM"
  fi
  flush_state

  "$PY" -m uvicorn llm_control_plane.main:app \
    --host 127.0.0.1 --port "$PORT" --log-level warning \
    > "${OUT}/gateway-${ARM}.log" 2>&1 &
  GW=$!
  for _ in $(seq 1 100); do
    curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null && break
    sleep 0.5
  done

  # An arm that exists to observe a behaviour must assert the behaviour is
  # possible. Two checks, because there are two ways this arm can run clean and
  # measure nothing: a gateway answering the error path, and a semantic layer
  # that refused to arm itself and quietly became the control.
  PROBE="$(curl -s -o /dev/null -w '%{http_code}' -X POST \
    "http://127.0.0.1:${PORT}/v1/chat/completions" \
    -H "Authorization: Bearer ${LOADTEST_TOKEN}" -H 'content-type: application/json' \
    -d "{\"model\":\"${MODEL}\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"probe\"}]}")"
  if [ "$PROBE" != "200" ]; then
    echo "preflight returned HTTP ${PROBE}; refusing to measure the error path" >&2
    kill "$GW" 2>/dev/null || true
    exit 1
  fi
  if [ "$ARM" != "off" ] && grep -qi "semantic layer stays off\|CANARY FAILED" "${OUT}/gateway-${ARM}.log"; then
    echo "the semantic layer refused to arm; this arm would silently be a second control" >&2
    grep -i "semantic\|canary" "${OUT}/gateway-${ARM}.log" | tail -5 >&2
    kill "$GW" 2>/dev/null || true
    exit 1
  fi
  flush_state   # the probe populated an entry; start the arm cold

  "$LOCUST" -f "${REPO_ROOT}/loadtest/locustfile_semantic.py" \
    --headless -u "$USERS" -r "$USERS" -t "$RUNTIME" \
    --csv "${OUT}/${ARM}" --only-summary \
    2>&1 | redact > "${OUT}/${ARM}.stdout.txt" || true

  # locust cannot see any of this: an exact hit, a semantic hit and a miss are
  # all HTTP 200 with a well-formed body from its side.
  curl -s "http://127.0.0.1:${PORT}/metrics" > "${OUT}/${ARM}.metrics.txt"

  # Count what is actually in Redis, from outside the process. The store
  # counters are incremented *after* the write awaits, and a streaming response
  # is finalised during teardown where an await can be cancelled -- so they
  # undercount, badly. Keys are ground truth; the counters are a report.
  {
    echo "cache_keys=$(docker exec lcp-redis sh -c "redis-cli --scan --pattern 'lcp:cache:*' | wc -l" 2>/dev/null | tr -d '\r')"
    echo "semantic_partitions=$(docker exec lcp-redis sh -c "redis-cli --scan --pattern 'lcp:semantic:*:vec' | wc -l" 2>/dev/null | tr -d '\r')"
    echo "semantic_vectors=$(docker exec lcp-redis sh -c "redis-cli --scan --pattern 'lcp:semantic:*:vec' | while read k; do redis-cli hlen \$k; done | paste -sd+ | bc" 2>/dev/null | tr -d '\r')"
  } > "${OUT}/${ARM}.keys.txt"

  kill "$GW" 2>/dev/null || true
  wait "$GW" 2>/dev/null || true
done

echo
"$PY" "${REPO_ROOT}/loadtest/summarize_semantic.py" "$OUT"
