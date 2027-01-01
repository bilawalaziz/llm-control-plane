#!/usr/bin/env bash
# Semantic coalescing: does a paraphrase arriving mid-generation avoid a second one?
#
#   ./loadtest/run_coalesce.sh
#
# The semantic cache structurally cannot cover this window -- nothing is stored
# until the leader finishes -- so the README claimed the feature with a unit test
# behind it and no campaign. This is the campaign.
#
# Arms sweep **arrival spread**, not threshold. The in-flight registry is
# announced by the leader once it starts generating, so simultaneous arrivals all
# find it empty and all generate: that is the documented best-effort limit, and
# an arm run at a single spread would confirm whichever half of it that spread
# happened to land on.
#
# Six arms: each spread run twice, once with coalescing off and once on, so every
# comparison holds arrival timing fixed and varies only the feature.
#
#   off-000 / on-000   no spread -- the case the docs say cannot be caught
#   off-250 / on-250   250 ms
#   off-500 / on-500   500 ms
#
# Output: loadtest/results/coalesce/
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "${REPO_ROOT}/loadtest/redact.sh"
LOCUST="${REPO_ROOT}/.venv/bin/locust"
PY="${REPO_ROOT}/.venv/bin/python"
OUT="${REPO_ROOT}/loadtest/results/coalesce"
PORT="${LCP_PORT:-8080}"
# A local campaign on loopback, signed with the published development secret.
export LCP_ALLOW_DEV_JWT_SECRET="${LCP_ALLOW_DEV_JWT_SECRET:-true}"
MODEL="${LOADTEST_MODEL:-llama3.2:1b}"
# One user per wording: two users on the same string would be answered by the
# exact cache, which is a different feature and would read as a coalescing win.
USERS="${COALESCE_USERS:-5}"
WAVE="${LOADTEST_WAVE_SECONDS:-12}"
FAMILIES=8
# Ends after the last usable family and before the wrap. A user that runs out of
# families retires, and locust replaces it -- the replacement would start its own
# wave 1 on family 1 again, and a repeated family is answered by the semantic
# cache, which is a different feature reading as a coalescing win.
RUNTIME="${COALESCE_RUNTIME:-95s}"
# One request per user per wave, waves 1..FAMILIES-1. The arm is checked against
# this: a run that misses it by a wide margin measured something else.
EXPECTED=$(( USERS * (FAMILIES - 1) ))

# A campaign does not share a directory with an earlier one. The single-flight run
# reused loadtest/results/cache/ and git recorded the previous campaign's raw files
# as deleted, leaving two published tables pointing at output no longer in the
# tree. Move the old run aside rather than writing over it -- it is evidence of
# what happened, even when what happened was a run that measured nothing.
if [ -d "$OUT" ] && [ -n "$(ls -A "$OUT" 2>/dev/null)" ]; then
  echo "${OUT} is not empty; a campaign never writes over another campaign's output." >&2
  echo "  mv ${OUT} ${OUT}-<what-it-was>-$(date -u +%Y%m%d)" >&2
  exit 1
fi

mkdir -p "$OUT"
export LOADTEST_GATEWAY_BASE="http://127.0.0.1:${PORT}"
export LOADTEST_WAVE_SECONDS="$WAVE"
# Coalescing lives inside the semantic layer, which resolves to answers held by
# the exact cache, so both are required. See GatewayService._start_semantic.
export LCP_CACHE_ENABLED=true
export LCP_SEMANTIC_CACHE_ENABLED=true
export LCP_SEMANTIC_THRESHOLD="${LCP_SEMANTIC_THRESHOLD:-0.95}"

LOADTEST_TOKEN="$("$PY" "${REPO_ROOT}/scripts/mint_token.py" "${LOADTEST_SUBJECT:-acme-prod}")" || {
  echo "could not mint a token" >&2; exit 1; }
export LOADTEST_TOKEN

flush_state() {
  # Both keyspaces, every arm. A carried-over entry would let the semantic cache
  # answer a family this arm never generated, and the arm would credit
  # coalescing for it.
  docker exec lcp-redis sh -c \
    "redis-cli --scan --pattern 'lcp:cache:*' | xargs -r redis-cli del" >/dev/null 2>&1 || true
  docker exec lcp-redis sh -c \
    "redis-cli --scan --pattern 'lcp:semantic:*' | xargs -r redis-cli del" >/dev/null 2>&1 || true
  docker exec lcp-redis sh -c \
    "redis-cli --scan --pattern 'lcp:inflight-semantic:*' | xargs -r redis-cli del" >/dev/null 2>&1 || true
}

echo "[" > "${OUT}/arms.json.tmp"
FIRST=1

run_arm() {
  local NAME="$1" COALESCE="$2" STAGGER="$3"
  echo "=== arm ${NAME}: coalescing=${COALESCE} stagger=${STAGGER}ms ==="

  export LCP_SEMANTIC_COALESCE_ENABLED="$COALESCE"
  export LOADTEST_STAGGER_MS="$STAGGER"
  export LOADTEST_LABEL="$NAME"
  flush_state

  "$PY" -m uvicorn llm_control_plane.main:app \
    --host 127.0.0.1 --port "$PORT" --log-level warning \
    > "${OUT}/gateway-${NAME}.log" 2>&1 &
  local GW=$!
  for _ in $(seq 1 100); do
    curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null && break
    sleep 0.5
  done

  # Two ways this arm can run clean and measure nothing: a gateway answering the
  # error path, and a semantic layer that refused to arm and quietly became a
  # second control. Both are fatal rather than noted -- an arm that cannot
  # produce the effect proves nothing by not producing it.
  local PROBE
  PROBE="$(curl -s -o /dev/null -w '%{http_code}' -X POST \
    "http://127.0.0.1:${PORT}/v1/chat/completions" \
    -H "Authorization: Bearer ${LOADTEST_TOKEN}" -H 'content-type: application/json' \
    -d "{\"model\":\"${MODEL}\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"probe\"}]}")"
  if [ "$PROBE" != "200" ]; then
    echo "preflight returned HTTP ${PROBE}; refusing to measure the error path" >&2
    kill "$GW" 2>/dev/null || true; exit 1
  fi
  if grep -qi "semantic layer stays off\|CANARY FAILED" "${OUT}/gateway-${NAME}.log"; then
    echo "the semantic layer refused to arm; this arm would silently be a control" >&2
    grep -i "semantic\|canary" "${OUT}/gateway-${NAME}.log" | tail -5 >&2
    kill "$GW" 2>/dev/null || true; exit 1
  fi
  flush_state   # the probe populated an entry; start the arm cold

  local STARTED
  STARTED="$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)"

  "$LOCUST" -f "${REPO_ROOT}/loadtest/locustfile_coalesce.py" \
    --headless -u "$USERS" -r "$USERS" -t "$RUNTIME" \
    --csv "${OUT}/${NAME}" --only-summary \
    2>&1 | redact > "${OUT}/${NAME}.stdout.txt" || true

  # **The arm checks that it measured what it claims to have measured.**
  #
  # The first run of this campaign issued 79,304 requests in this arm against the
  # 35 the wave design predicts, because a task overridden in a subclass without
  # @task silently runs the parent's -- and it still produced a full stats CSV, a
  # metrics scrape and a clean-looking table. Nothing downstream could tell.
  #
  # The bound is one-sided upward on purpose. `pick_prompt` computes
  # `int(elapsed // WAVE) + 1`, so a user always targets the *next* wave and can
  # never issue two requests in one; any excess means the wave gate is not
  # holding, which is the whole workload. Below, one full wave of slack: the run
  # ends mid-wave, so the last one may be cut.
  local COUNT
  COUNT="$(awk -F, -v n="${NAME} total" '$2 == n {print $3}' "${OUT}/${NAME}_stats.csv")"
  if [ -z "$COUNT" ]; then
    echo "no '${NAME} total' row in ${OUT}/${NAME}_stats.csv; the arm produced no requests" >&2
    kill "$GW" 2>/dev/null || true; exit 1
  fi
  if [ "$COUNT" -gt "$EXPECTED" ] || [ "$COUNT" -lt "$(( EXPECTED - USERS ))" ]; then
    echo "arm ${NAME} issued ${COUNT} requests; the wave design predicts ${EXPECTED}" >&2
    echo "  (allowed $(( EXPECTED - USERS ))..${EXPECTED} -- one wave of slack for the tail)" >&2
    echo "  this arm measured something other than what it claims. Refusing to continue." >&2
    kill "$GW" 2>/dev/null || true; exit 1
  fi
  echo "    ${COUNT} requests (predicted ${EXPECTED})"

  curl -s "http://127.0.0.1:${PORT}/metrics" > "${OUT}/${NAME}.metrics.txt"
  # Residency and clocks next to the numbers, per arm. Two arguments, and the
  # failure is not swallowed: this call used to pass one and hide the error
  # behind `2>/dev/null || true`, so six arms of the noisy campaign recorded a
  # bash usage message where the machine state should have been.
  "${REPO_ROOT}/loadtest/capture_env.sh" "$NAME" "${OUT}/${NAME}.env.txt"

  # Stop the gateway before closing the window, so a request still draining
  # cannot be counted against the next arm.
  kill "$GW" 2>/dev/null || true
  wait "$GW" 2>/dev/null || true
  sleep 1
  local ENDED
  ENDED="$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)"

  [ "$FIRST" = 1 ] || echo "," >> "${OUT}/arms.json.tmp"
  FIRST=0
  printf '{"name":"%s","coalescing":%s,"stagger_ms":%s,"started_at":"%s","ended_at":"%s"}' \
    "$NAME" "$([ "$COALESCE" = true ] && echo true || echo false)" \
    "$STAGGER" "$STARTED" "$ENDED" >> "${OUT}/arms.json.tmp"
}

# **A control at every spread, paired with the arm it is the control for.**
#
# The first version of this ran one control at the middle spread, reasoning that
# with coalescing off every request generates either way, so arrival timing
# cannot matter. It does. The semantic cache is on in every arm -- it has to be,
# the in-flight registry lives inside that layer -- and whether a paraphrase
# finds a stored answer depends entirely on whether the leader finished before it
# arrived. That control took 11 semantic hits out of 35, which is a number that
# moves with spread. Comparing a 0 ms arm against a 250 ms control measured the
# spread as much as the feature.
run_arm "off-000" false 0
run_arm "off-250" false 250
run_arm "off-500" false 500
run_arm "on-000"  true  0
run_arm "on-250"  true  250
run_arm "on-500"  true  500

echo "]" >> "${OUT}/arms.json.tmp"
mv "${OUT}/arms.json.tmp" "${OUT}/arms.json"

"$PY" "${REPO_ROOT}/loadtest/summarize_coalesce.py" "$OUT" | tee "${OUT}/summary.md"
