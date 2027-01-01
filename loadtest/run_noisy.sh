#!/usr/bin/env bash
# Noisy-neighbour: does one tenant's burst degrade another tenant's p95?
#
#   ./loadtest/run_noisy.sh
#
# Three arms against one gateway, run back to back rather than as separate
# campaigns (same reason as run_ab.sh: the machine drifts between campaigns and
# the drift is larger than the effect).
#
#   A1 victim-alone   the baseline every other arm is compared against
#   A2 victim+noisy   the damage, unmitigated
#   A3 victim+noisy   with the noisy tenant's quota sized to exhaust mid-arm
#   A4 victim+noisy   with the noisy tenant capped at N in-flight
#   A5 victim+noisy   with the noisy tenant capped at N req/s
#   A6 victim+noisy   with both caps, the configuration you would actually run
#
# A1 and A2 answer "is there latency isolation" (predicted: no, and by how
# much). A3 answers "is there budget isolation" (predicted: yes, and the
# victim recovers once the noisy tenant is refused). A4, A5 and A6 answer which
# of the three instruments bounds *what*: a quota bounds spend, an in-flight cap
# bounds the backend queue, a rate cap bounds the gateway's own capacity. Each is
# measured alone before they are measured together, because an arm with two
# controls on can only show that something worked.
#
# Output: loadtest/results/noisy/
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "${REPO_ROOT}/loadtest/redact.sh"
LOCUST="${REPO_ROOT}/.venv/bin/locust"
PY="${REPO_ROOT}/.venv/bin/python"
CAPTURE="${REPO_ROOT}/loadtest/capture_env.sh"
OUT="${REPO_ROOT}/loadtest/results/noisy"
PORT="${LCP_PORT:-8080}"
# A local campaign on loopback, signed with the published development secret.
export LCP_ALLOW_DEV_JWT_SECRET="${LCP_ALLOW_DEV_JWT_SECRET:-true}"
RUNTIME="${NOISY_RUNTIME:-120s}"
VICTIM_USERS="${VICTIM_USERS:-2}"
NOISY_USERS="${NOISY_USERS:-18}"

mkdir -p "$OUT"
export LOADTEST_GATEWAY_BASE="http://127.0.0.1:${PORT}"
# The cache must be OFF. With the 8-prompt corpus a cache turns 99.9% of
# requests into Redis reads, no queue forms at the backend, and both tenants
# look wonderfully isolated -- from a backend they never reached.
export LCP_CACHE_ENABLED=false
# Two tenants require real auth. With auth off every request collapses onto the
# 'auth-disabled' principal and one tenant_id, and the per-tenant table would be
# fabricated from a single population.
export LCP_AUTH_REQUIRED=true

LOADTEST_TOKEN_VICTIM="$("$PY" "${REPO_ROOT}/scripts/mint_token.py" victim)"
LOADTEST_TOKEN_NOISY="$("$PY" "${REPO_ROOT}/scripts/mint_token.py" noisy)"
export LOADTEST_TOKEN_VICTIM LOADTEST_TOKEN_NOISY

# --- tenant distinctness -----------------------------------------------------
# Quota keys on tenant_id, not subject. Two subjects sharing a tenant would
# measure quota contention rather than backend contention and produce a
# perfectly plausible, entirely meaningless table. principals.json makes that a
# one-word mistake, so it is checked rather than trusted.
"$PY" - <<'PYCHECK'
import json, sys
principals = {p["subject"]: p["tenant_id"] for p in json.load(open("config/principals.json"))}
victim, noisy = principals.get("victim"), principals.get("noisy")
if victim is None or noisy is None:
    sys.exit("principals.json needs both 'victim' and 'noisy'")
if victim == noisy:
    sys.exit(f"both principals are on tenant '{victim}'; this would measure quota contention")
print(f"tenants ok: victim={victim} noisy={noisy}")
PYCHECK

start_gateway() {
  "$PY" -m uvicorn llm_control_plane.main:app \
    --host 127.0.0.1 --port "$PORT" --log-level warning \
    > "${OUT}/gateway-$1.log" 2>&1 &
  GW=$!
  for _ in $(seq 1 100); do
    curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null && break
    sleep 0.5
  done
}

probe() {  # probe <token> <who>
  local code
  code="$(curl -s -o /dev/null -w '%{http_code}' -X POST \
    "http://127.0.0.1:${PORT}/v1/chat/completions" \
    -H "Authorization: Bearer $1" -H 'content-type: application/json' \
    -d "{\"model\":\"${LOADTEST_MODEL:-llama3.2:1b}\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"probe\"}]}")"
  if [ "$code" != "200" ]; then
    echo "preflight for $2 returned HTTP ${code}; refusing to measure the error path" >&2
    kill "$GW" 2>/dev/null || true
    exit 1
  fi
  echo "preflight ok: $2"
}

flush_limits() {
  # Every limiter's state is a Redis key that outlives the gateway process, and
  # each one carries an arm's worth of history into the next arm if it is left.
  #
  #   quota    a *monthly* counter -- arm 2 would silently continue arm 1's
  #            spend and arm 3 would exhaust early for the wrong reason
  #   rate     a token bucket with a 300s TTL against 120s arms, so A6 would
  #            start with A5's bucket already drained and throttle from its
  #            first request
  #   inflight a counter whose slots are released by the process that took
  #            them; killing a gateway between arms leaks whatever was in
  #            flight, and the next arm starts that much closer to its ceiling
  #
  # All three would produce a plausible table. None would produce a true one.
  docker exec lcp-redis sh -c \
    "redis-cli --scan --pattern 'lcp:quota:*' | xargs -r redis-cli del; \
     redis-cli --scan --pattern 'lcp:rate:*' | xargs -r redis-cli del; \
     redis-cli --scan --pattern 'lcp:inflight:*' | xargs -r redis-cli del" \
    >/dev/null 2>&1 || true
}

run_arm() {  # run_arm <name> <victim_users> <noisy_users>
  local name="$1" vu="$2" nu="$3" total=$(( $2 + $3 ))
  # Locust splits users across classes by *weight*, not by any count we pass.
  # For the victim-alone arm that would still spawn noisy users (weight 9 vs 1)
  # and the "baseline" would quietly contain the very load it is the baseline
  # for. Name the classes explicitly instead.
  local classes="VictimUser NoisyUser"
  if [ "$nu" -eq 0 ]; then classes="VictimUser"; fi
  echo "=== arm ${name}: victim=${vu} noisy=${nu} ==="
  flush_limits
  probe "$LOADTEST_TOKEN_VICTIM" "victim"
  probe "$LOADTEST_TOKEN_NOISY" "noisy"

  # Wall-clock window, so the summarizer can slice the decision log by arm.
  local started ended
  started="$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)"
  # shellcheck disable=SC2086
  "$LOCUST" -f "${REPO_ROOT}/loadtest/locustfile_noisy.py" $classes \
    --headless -u "$total" -r "$total" -t "$RUNTIME" \
    --csv "${OUT}/${name}" --only-summary \
    2>&1 | redact > "${OUT}/${name}.stdout.txt" || true
  ended="$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)"

  printf '%s\t%s\t%s\n' "$name" "$started" "$ended" >> "${OUT}/windows.tsv"
  curl -s "http://127.0.0.1:${PORT}/metrics" > "${OUT}/${name}.metrics.txt"
  # <label> <output-file>, both required, and the failure is not swallowed. This
  # passed neither and redirected the resulting usage error into the file, so
  # every arm of this campaign recorded a bash error where the GPU state and
  # model residency should have been.
  bash "$CAPTURE" "$name" "${OUT}/${name}.env.txt"
}

: > "${OUT}/windows.tsv"

# A1 and A2 share one gateway: same process, same warm backend, arms adjacent in
# time. A3 needs a different quota so it gets its own.
start_gateway "a1a2"
trap 'kill "$GW" 2>/dev/null || true; wait "$GW" 2>/dev/null || true' EXIT
run_arm "a1-victim-alone" "$VICTIM_USERS" 0
run_arm "a2-victim-plus-noisy" "$VICTIM_USERS" "$NOISY_USERS"
kill "$GW" 2>/dev/null || true; wait "$GW" 2>/dev/null || true

# A3: the noisy tenant gets a budget it will exhaust part-way through, so the
# arm contains both a degraded and a recovered period. The summarizer segments
# it at the first quota denial rather than averaging the two into something
# that looks like partial isolation and is an artefact.
export LCP_PRINCIPALS_FILE="${OUT}/principals-capped.json"
"$PY" - <<PYCAP
import json, pathlib
src = json.load(open("config/principals.json"))
for p in src:
    if p["subject"] == "noisy":
        # Sized from the worst-case reservation the gateway actually makes:
        # (est_tokens_in + max_tokens) at the llama3.2:1b rate. Deliberately
        # small so exhaustion lands inside the arm.
        #
        # \$0.004 was the original figure and it silently stopped working. A
        # later run settled at \$0.00363 across 398 requests -- 91% of the
        # ceiling -- so the arm ended before the tenant was ever refused, and
        # the "budget isolation" table it exists to produce was empty while
        # every other arm looked normal. The arm cannot detect its own
        # misconfiguration, so the figure is set well below one arm's spend
        # rather than just under it: ~\$9e-6 per request means \$0.0008
        # exhausts around request 90 of ~400, leaving most of the arm in the
        # recovered regime. Re-check it whenever per-request cost moves.
        p["monthly_usd_quota"] = float("${NOISY_QUOTA_USD:-0.0008}")
pathlib.Path("${OUT}/principals-capped.json").write_text(json.dumps(src, indent=2))
# Read back from the object rather than re-echoing the default. The literal was
# escaped, so it printed "\${NOISY_QUOTA_USD:-0.004}" no matter what the arm
# actually used -- and once the default changed, the log confidently reported a
# figure the run had not applied.
print("noisy quota capped at \$%s" % next(
    p["monthly_usd_quota"] for p in src if p["subject"] == "noisy"))
PYCAP

start_gateway "a3"
trap 'kill "$GW" 2>/dev/null || true; wait "$GW" 2>/dev/null || true' EXIT
run_arm "a3-noisy-quota-capped" "$VICTIM_USERS" "$NOISY_USERS"

kill "$GW" 2>/dev/null || true; wait "$GW" 2>/dev/null || true

# A4: the same unmitigated load as A2, but the noisy tenant is capped at a
# handful of in-flight requests. Its quota is left ample on purpose -- this arm
# must isolate the *concurrency* control, not re-run A3's budget control.
export LCP_PRINCIPALS_FILE="${OUT}/principals-inflight.json"
"$PY" - <<PYCAP2
import json, pathlib
src = json.load(open("config/principals.json"))
for p in src:
    if p["subject"] == "noisy":
        p["max_in_flight"] = int("${NOISY_MAX_IN_FLIGHT:-2}")
pathlib.Path("${OUT}/principals-inflight.json").write_text(json.dumps(src, indent=2))
print("noisy capped at ${NOISY_MAX_IN_FLIGHT:-2} in-flight")
PYCAP2

start_gateway "a4"
trap 'kill "$GW" 2>/dev/null || true; wait "$GW" 2>/dev/null || true' EXIT
run_arm "a4-noisy-inflight-capped" "$VICTIM_USERS" "$NOISY_USERS"

kill "$GW" 2>/dev/null || true; wait "$GW" 2>/dev/null || true

# A5: the rate cap alone. A4 showed a working in-flight cap bounds the *backend*
# queue and leaves the gateway being shouted at -- 103,464 attempts in 120s, of
# which 322 reached a backend, every one of the rest paying policy, a cache
# lookup and an admission round trip on its way to a refusal. This arm bounds the
# door instead of the queue, so max_in_flight is deliberately left unset: the two
# instruments must be measured apart before they are measured together, or a
# combined arm proves only that *something* worked.
#
# The prediction, stated before the run so it can be wrong: the gateway storm
# collapses and the victim's latency does NOT recover, because the default 5 req/s
# still admits four times what a serialising backend can serve.
export LCP_PRINCIPALS_FILE="${OUT}/principals-rate.json"
"$PY" - <<PYCAP3
import json, pathlib
src = json.load(open("config/principals.json"))
for p in src:
    if p["subject"] == "noisy":
        p["requests_per_second"] = float("${NOISY_RPS:-5}")
        p["rate_burst"] = int("${NOISY_BURST:-10}")
pathlib.Path("${OUT}/principals-rate.json").write_text(json.dumps(src, indent=2))
print("noisy capped at ${NOISY_RPS:-5} req/s, burst ${NOISY_BURST:-10}")
PYCAP3

start_gateway "a5"
trap 'kill "$GW" 2>/dev/null || true; wait "$GW" 2>/dev/null || true' EXIT
run_arm "a5-noisy-rate-capped" "$VICTIM_USERS" "$NOISY_USERS"

kill "$GW" 2>/dev/null || true; wait "$GW" 2>/dev/null || true

# A6: both caps, which is the configuration a real deployment would run. If A4
# and A5 each fix half of the problem, this is the arm that has to show they
# compose rather than interfere -- a rate cap admitting 5 req/s into an in-flight
# cap of 2 is two queues in series, and series queues are where limits usually
# stop behaving additively.
export LCP_PRINCIPALS_FILE="${OUT}/principals-both.json"
"$PY" - <<PYCAP4
import json, pathlib
src = json.load(open("config/principals.json"))
for p in src:
    if p["subject"] == "noisy":
        p["max_in_flight"] = int("${NOISY_MAX_IN_FLIGHT:-2}")
        p["requests_per_second"] = float("${NOISY_RPS:-5}")
        p["rate_burst"] = int("${NOISY_BURST:-10}")
pathlib.Path("${OUT}/principals-both.json").write_text(json.dumps(src, indent=2))
print("noisy capped at ${NOISY_MAX_IN_FLIGHT:-2} in-flight AND ${NOISY_RPS:-5} req/s")
PYCAP4

start_gateway "a6"
trap 'kill "$GW" 2>/dev/null || true; wait "$GW" 2>/dev/null || true' EXIT
run_arm "a6-noisy-both-caps" "$VICTIM_USERS" "$NOISY_USERS"

echo
"$PY" "${REPO_ROOT}/loadtest/summarize_noisy.py" "$OUT"
