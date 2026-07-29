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
#
# A1 and A2 answer "is there latency isolation" (predicted: no, and by how
# much). A3 answers "is there budget isolation" (predicted: yes, and the
# victim recovers once the noisy tenant is refused).
#
# Output: loadtest/results/noisy/
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCUST="${REPO_ROOT}/.venv/bin/locust"
PY="${REPO_ROOT}/.venv/bin/python"
CAPTURE="${REPO_ROOT}/loadtest/capture_env.sh"
OUT="${REPO_ROOT}/loadtest/results/noisy"
PORT="${LCP_PORT:-8080}"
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

flush_quota() {
  # The quota counter is a *monthly* Redis key that outlives the process. Without
  # this, arm 2 silently continues arm 1's spend and arm 3 exhausts early for
  # the wrong reason.
  docker exec lcp-redis sh -c \
    "redis-cli --scan --pattern 'lcp:quota:*' | xargs -r redis-cli del" >/dev/null 2>&1 || true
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
  flush_quota
  probe "$LOADTEST_TOKEN_VICTIM" "victim"
  probe "$LOADTEST_TOKEN_NOISY" "noisy"

  # Wall-clock window, so the summarizer can slice the decision log by arm.
  local started ended
  started="$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)"
  # shellcheck disable=SC2086
  "$LOCUST" -f "${REPO_ROOT}/loadtest/locustfile_noisy.py" $classes \
    --headless -u "$total" -r "$total" -t "$RUNTIME" \
    --csv "${OUT}/${name}" --only-summary \
    > "${OUT}/${name}.stdout.txt" 2>&1 || true
  ended="$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)"

  printf '%s\t%s\t%s\n' "$name" "$started" "$ended" >> "${OUT}/windows.tsv"
  curl -s "http://127.0.0.1:${PORT}/metrics" > "${OUT}/${name}.metrics.txt"
  [ -x "$CAPTURE" ] && bash "$CAPTURE" > "${OUT}/${name}.env.txt" 2>&1 || true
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
        p["monthly_usd_quota"] = float("${NOISY_QUOTA_USD:-0.004}")
pathlib.Path("${OUT}/principals-capped.json").write_text(json.dumps(src, indent=2))
print("noisy quota capped at \${NOISY_QUOTA_USD:-0.004}")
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

echo
"$PY" "${REPO_ROOT}/loadtest/summarize_noisy.py" "$OUT"
