#!/usr/bin/env bash
# Matched-conditions A/B: the same load, direct and through the gateway.
#
#   ./loadtest/run_ab.sh
#
# Runs direct and through-gateway *back to back at each concurrency level*
# rather than as two separate campaigns. This is not fussiness. The first
# attempt in this repo ran the whole direct campaign, then the whole gateway
# campaign twenty minutes later, and the machine was in a different state by
# then -- the gateway came out faster than no gateway at all, which is not a
# result, it is a warning. Interleaving bounds the drift to the gap between two
# adjacent runs, and capture_env.sh records the machine state around each one so
# a reader can check rather than trust.
#
# Output: loadtest/results/ab/{direct,gateway}/
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "${REPO_ROOT}/loadtest/redact.sh"
LOCUST="${REPO_ROOT}/.venv/bin/locust"
PY="${REPO_ROOT}/.venv/bin/python"
CAPTURE="${REPO_ROOT}/loadtest/capture_env.sh"
OUT_ROOT="${REPO_ROOT}/loadtest/results/ab"
PORT="${LCP_PORT:-8080}"
# A local campaign on loopback, signed with the published development secret.
export LCP_ALLOW_DEV_JWT_SECRET="${LCP_ALLOW_DEV_JWT_SECRET:-true}"
mkdir -p "${OUT_ROOT}/direct" "${OUT_ROOT}/gateway"

export LOADTEST_GATEWAY_BASE="http://127.0.0.1:${PORT}"

# Mint a token so the measured path is the real one, auth included.
#
# Without this the gateway arm returns 401 to every request and locust records
# a complete campaign of failures -- 50,524 of them the first time this was run
# after auth became required by default. That is worse than an obvious crash:
# the run finishes, writes plausible-looking CSVs, and reports response times
# for what is actually the error path. Measuring the gateway with its own auth
# disabled would be the other way to make this pass, and it would understate the
# overhead by exactly the stage being skipped.
LOADTEST_SUBJECT="${LOADTEST_SUBJECT:-acme-prod}"
LOADTEST_TOKEN="$("$PY" "${REPO_ROOT}/scripts/mint_token.py" "$LOADTEST_SUBJECT")" || {
  echo "could not mint a token for '${LOADTEST_SUBJECT}'; is it in config/principals.json?" >&2
  exit 1
}
export LOADTEST_TOKEN

declare -A RUNTIME=( [1]=120s [10]=120s [50]=240s )

"$PY" -m uvicorn llm_control_plane.main:app \
  --host 127.0.0.1 --port "$PORT" --log-level warning \
  > "${OUT_ROOT}/gateway/gateway.log" 2>&1 &
GATEWAY_PID=$!
trap 'kill "$GATEWAY_PID" 2>/dev/null || true; wait "$GATEWAY_PID" 2>/dev/null || true' EXIT

for _ in $(seq 1 100); do
  curl -sf "http://127.0.0.1:${PORT}/healthz" > /dev/null && break
  sleep 0.5
done
curl -sf "http://127.0.0.1:${PORT}/healthz" > /dev/null || {
  echo "gateway failed to start; see ${OUT_ROOT}/gateway/gateway.log" >&2
  tail -40 "${OUT_ROOT}/gateway/gateway.log" >&2
  exit 1
}

# One real request before committing sixteen minutes to the campaign. A load
# test that cannot tell "the system is slow" from "every request is being
# rejected" is not a measurement instrument, and locust will happily report
# percentiles for the rejection path.
PROBE_STATUS="$(curl -s -o /dev/null -w '%{http_code}' -X POST \
  "http://127.0.0.1:${PORT}/v1/chat/completions" \
  -H "Authorization: Bearer ${LOADTEST_TOKEN}" \
  -H 'content-type: application/json' \
  -d "{\"model\":\"${LOADTEST_MODEL:-llama3.2:1b}\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"probe\"}]}")"
if [ "$PROBE_STATUS" != "200" ]; then
  echo "preflight request returned HTTP ${PROBE_STATUS}, not 200. Refusing to run." >&2
  echo "The campaign would have measured the error path. See ${OUT_ROOT}/gateway/gateway.log" >&2
  exit 1
fi
echo "preflight ok (HTTP 200)"

ENVFILE="${OUT_ROOT}/environment.txt"
: > "$ENVFILE"
{
  echo "host: loadtest-host"
  echo "started: $(date -Is)"
  echo "ollama version: $(curl -s http://localhost:11434/api/version || echo unknown)"
  echo "gateway: single uvicorn worker, no reverse proxy, port ${PORT}"
  echo "enabled backends: ${LCP_ENABLED_BACKENDS:-cheap}"
  echo "auth required: ${LCP_AUTH_REQUIRED:-default}"
  echo "cache enabled: ${LCP_CACHE_ENABLED:-default}"
  echo "model: ${LOADTEST_MODEL:-llama3.2:1b}"
  echo "max_tokens: ${LOADTEST_MAX_TOKENS:-64}"
  echo "run times: 1u=${RUNTIME[1]} 10u=${RUNTIME[10]} 50u=${RUNTIME[50]}"
  echo
} >> "$ENVFILE"

run_one() {
  local arm="$1" users="$2" locustfile="$3"
  local out="${OUT_ROOT}/${arm}"
  echo "=== ${arm}: ${users} users, ${RUNTIME[$users]} ==="
  "$CAPTURE" "before ${arm} c${users}" "$ENVFILE"
  LOADTEST_LABEL="$arm" "$LOCUST" \
    -f "${REPO_ROOT}/loadtest/${locustfile}" \
    --headless \
    --users "$users" \
    --spawn-rate "$users" \
    --run-time "${RUNTIME[$users]}" \
    --stop-timeout 300 \
    --csv "${out}/c${users}" \
    --csv-full-history \
    --only-summary \
    2>&1 | redact | tee "${out}/c${users}.stdout.txt"
  "$CAPTURE" "after ${arm} c${users}" "$ENVFILE"
}

for USERS in 1 10 50; do
  run_one direct  "$USERS" locustfile_direct.py
  run_one gateway "$USERS" locustfile_gateway.py
done

curl -s "http://127.0.0.1:${PORT}/metrics" > "${OUT_ROOT}/gateway/metrics.prom" || true
echo "done. raw output in ${OUT_ROOT}"
