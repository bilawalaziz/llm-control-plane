#!/usr/bin/env bash
# Does shedding actually fire under load, and what does it do to the numbers?
#
#   ./loadtest/run_shed.sh
#
# Two arms over the same ramp, same prompts, same model asked for:
#
#   off  -- LCP_SHED_ENABLED=false. Every request is answered by phi3:mini.
#   on   -- shedding armed. Requests are answered by llama3.2:1b once phi3's
#           observed p95 crosses the high watermark, and keep being until it
#           falls below the low one.
#
# ## This arm deliberately overrides the quality gate, and would not ship
#
# The committed measurement says shedding phi3:mini to llama3.2:1b costs 18.3
# accuracy points (95% CI [9.1, 27.4]) against a 10-point tolerance, so the
# gateway refuses to arm it. That refusal is the correct production behaviour and
# it is not being revised here.
#
# What this campaign measures is the *mechanism*: that pressure is detected, that
# traffic actually moves, that the latch does not flap, and what it does to p95
# and to modelled spend. Answering those needs shedding to happen, so the arm
# raises LCP_SHED_MAX_QUALITY_DELTA to 0.30 and says so in the output. Nobody
# should copy that value into a deployment; it exists so this script can observe
# a code path the evidence otherwise keeps closed.
#
# ## Two backends, both resident
#
# LCP_ENABLED_BACKENDS=mid,expensive rather than the default cheap,mid: shedding
# between two models means both are in VRAM at once, and the quality report
# covers this pair. Measured loaded footprint is 3814 + 2052 MiB against a
# ~6.0 GB working budget on this host, which fits with little to spare. If a
# third thing is on the card this will page and the numbers will be about paging.
#
# Output: loadtest/results/shed/, or SHED_OUT. A new campaign needs a new directory.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "${REPO_ROOT}/loadtest/redact.sh"
LOCUST="${REPO_ROOT}/.venv/bin/locust"
PY="${REPO_ROOT}/.venv/bin/python"
OUT="${SHED_OUT:-${REPO_ROOT}/loadtest/results/shed}"
CAPTURE="${REPO_ROOT}/loadtest/capture_env.sh"
PORT="${LCP_PORT:-8080}"
# A local campaign on loopback, signed with the published development secret.
export LCP_ALLOW_DEV_JWT_SECRET="${LCP_ALLOW_DEV_JWT_SECRET:-true}"
USERS="${SHED_USERS:-6}"
RUNTIME="${SHED_RUNTIME:-90s}"
EXPENSIVE="${LOADTEST_SHED_FROM:-phi3:mini}"
CHEAP="${LOADTEST_SHED_TO:-llama3.2:1b}"

mkdir -p "$OUT"
export LOADTEST_GATEWAY_BASE="http://127.0.0.1:${PORT}"
export LOADTEST_SHED_FROM="$EXPENSIVE"
export LOADTEST_SHED_TO="$CHEAP"
export LCP_ENABLED_BACKENDS="mid,expensive"
# The cache would serve most of this from Redis and there would be no pressure
# to shed under. Shedding is about what happens when work actually reaches a
# backend.
export LCP_CACHE_ENABLED=false

# Watermarks. The high mark has to sit above what a healthy phi3:mini does under
# this concurrency and below what a saturated one does, and those are properties
# of this host -- the off arm below prints its p95 so the choice can be checked
# against it rather than asserted.
export LCP_SHED_LATENCY_HIGH_S="${SHED_HIGH:-3.0}"
export LCP_SHED_LATENCY_LOW_S="${SHED_LOW:-1.5}"

LOADTEST_TOKEN="$("$PY" "${REPO_ROOT}/scripts/mint_token.py" "${LOADTEST_SUBJECT:-acme-prod}")" || {
  echo "could not mint a token" >&2; exit 1; }
export LOADTEST_TOKEN

echo "shed campaign: ${EXPENSIVE} -> ${CHEAP}, ${USERS} users, ${RUNTIME} per arm"
echo "watermarks: high=${LCP_SHED_LATENCY_HIGH_S}s low=${LCP_SHED_LATENCY_LOW_S}s"
echo

for ARM in off on; do
  echo "=== arm: ${ARM} ==="
  if [ "$ARM" = "off" ]; then
    export LCP_SHED_ENABLED=false
  else
    export LCP_SHED_ENABLED=true
    # See the header. Overridden to exercise the mechanism, not recommended.
    export LCP_SHED_MAX_QUALITY_DELTA="${SHED_RELAXED_TOLERANCE:-0.30}"
  fi
  export LOADTEST_LABEL="shed-${ARM}"

  "$PY" -m uvicorn llm_control_plane.main:app \
    --host 127.0.0.1 --port "$PORT" --log-level info \
    > "${OUT}/gateway-${ARM}.log" 2>&1 &
  GW=$!
  for _ in $(seq 1 120); do
    curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null && break
    sleep 0.5
  done

  # Preflight. A campaign that measures the error path and reports it as latency
  # is worse than one that does not run: the tables come out looking normal.
  PROBE="$(curl -s -o /dev/null -w '%{http_code}' -X POST \
    "http://127.0.0.1:${PORT}/v1/chat/completions" \
    -H "Authorization: Bearer ${LOADTEST_TOKEN}" \
    -H 'content-type: application/json' -H 'x-lcp-allow-downgrade: 1' \
    -d "{\"model\":\"${EXPENSIVE}\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"probe\"}]}")"
  if [ "$PROBE" != "200" ]; then
    echo "preflight returned HTTP ${PROBE}; refusing to measure the error path" >&2
    kill "$GW" 2>/dev/null || true
    exit 1
  fi

  # The arm cannot detect its own misconfiguration from the inside: an armed
  # gateway and an unarmed one both serve 200s and both produce a clean table.
  # So the on arm asserts here, before it measures anything, that the gateway
  # actually armed -- a previous campaign in this repo published three arms that
  # had silently done nothing.
  if [ "$ARM" = "on" ]; then
    if ! grep -q "load shedding ON" "${OUT}/gateway-${ARM}.log"; then
      echo "the 'on' arm did not arm shedding. Reason from the gateway log:" >&2
      grep -i "shedding" "${OUT}/gateway-${ARM}.log" >&2 || \
        echo "  (nothing about shedding in the log at all)" >&2
      kill "$GW" 2>/dev/null || true
      exit 1
    fi
  fi

  "$LOCUST" -f "${REPO_ROOT}/loadtest/locustfile_shed.py" \
    --headless -u "$USERS" -r "$USERS" -t "$RUNTIME" \
    --csv "${OUT}/${ARM}" --only-summary \
    2>&1 | redact > "${OUT}/${ARM}.stdout.txt" || true

  curl -s "http://127.0.0.1:${PORT}/metrics" > "${OUT}/${ARM}.metrics.txt"
  # After the arm, while both models are still resident.
  rm -f "${OUT}/${ARM}.env.txt"
  "$CAPTURE" "shed-${ARM}" "${OUT}/${ARM}.env.txt"
  [ "$ARM" = on ] && grep ' llm_control_plane.shed ' "${OUT}/gateway-on.log" > "${OUT}/on.shed.txt" || true
  kill "$GW" 2>/dev/null || true
  wait "$GW" 2>/dev/null || true
done

echo
"$PY" "${REPO_ROOT}/loadtest/summarize_shed.py" "$OUT"
