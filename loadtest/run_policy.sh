#!/usr/bin/env bash
# What the policy engine costs, per request, in the request path.
#
#   ./loadtest/run_policy.sh
#
# Measured with the cache **on** and a small prompt pool, so most requests are
# hits. That is deliberate: the policy stage runs on every request whether it
# hits or misses, so serving from cache gives thousands of samples in a short
# arm without the GPU's variance anywhere near the number. The lesson from the
# gateway-overhead campaigns applies -- read the stage histogram, do not try to
# see microseconds through a backend with seconds of noise.
#
# Arms: no policy file (the per-principal allow-list), then policy files of
# growing size. Evaluation is linear in rules x served models, so the sweep is
# the honest way to report it rather than one number from one file.
#
# Output: loadtest/results/policy/
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "${REPO_ROOT}/loadtest/redact.sh"
LOCUST="${REPO_ROOT}/.venv/bin/locust"
PY="${REPO_ROOT}/.venv/bin/python"
OUT="${REPO_ROOT}/loadtest/results/policy"
PORT="${LCP_PORT:-8080}"
# A local campaign on loopback, signed with the published development secret.
export LCP_ALLOW_DEV_JWT_SECRET="${LCP_ALLOW_DEV_JWT_SECRET:-true}"
USERS="${POLICY_USERS:-4}"
RUNTIME="${POLICY_RUNTIME:-30s}"
MODEL="${LOADTEST_MODEL:-llama3.2:1b}"

mkdir -p "$OUT"
export LOADTEST_GATEWAY_BASE="http://127.0.0.1:${PORT}"
export LCP_CACHE_ENABLED=true
export LOADTEST_UNIQUE_PROMPTS=8

LOADTEST_TOKEN="$("$PY" "${REPO_ROOT}/scripts/mint_token.py" "${LOADTEST_SUBJECT:-acme-prod}")" || {
  echo "could not mint a token" >&2; exit 1; }
export LOADTEST_TOKEN

# Generate a policy of N rules that ends in one permitting the load-test
# principal. The permitting rule goes LAST on purpose: evaluation examines every
# rule rather than stopping at the first match, because a deny anywhere wins, so
# putting it first would not shorten the walk. This makes that explicit.
make_policy() {
  local count="$1" path="$2"
  {
    echo "version: 1"
    echo "rules:"
    for i in $(seq 1 "$count"); do
      echo "  - id: filler-${i}"
      echo "    effect: allow"
      echo "    match:"
      echo "      subjects: [nobody-${i}]"
    done
    echo "  - id: loadtest-allow"
    echo "    effect: allow"
    echo "    match:"
    echo "      models: [\"*\"]"
  } > "$path"
}

for ARM in none 1 10 100 1000; do
  echo "=== policy rules: ${ARM} ==="
  if [ "$ARM" = "none" ]; then
    export LCP_POLICY_FILE="${OUT}/absent.yaml"
    rm -f "${OUT}/absent.yaml" 2>/dev/null || true
  else
    make_policy "$ARM" "${OUT}/policy-${ARM}.yaml"
    export LCP_POLICY_FILE="${OUT}/policy-${ARM}.yaml"
  fi

  docker exec lcp-redis sh -c \
    "redis-cli --scan --pattern 'lcp:cache:*' | xargs -r redis-cli del" >/dev/null 2>&1 || true

  "$PY" -m uvicorn llm_control_plane.main:app \
    --host 127.0.0.1 --port "$PORT" --log-level warning \
    > "${OUT}/gateway-${ARM}.log" 2>&1 &
  GW=$!
  for _ in $(seq 1 100); do
    curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null && break
    sleep 0.5
  done

  PROBE="$(curl -s -o /dev/null -w '%{http_code}' -X POST \
    "http://127.0.0.1:${PORT}/v1/chat/completions" \
    -H "Authorization: Bearer ${LOADTEST_TOKEN}" -H 'content-type: application/json' \
    -d "{\"model\":\"${MODEL}\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"probe\"}]}")"
  if [ "$PROBE" != "200" ]; then
    echo "preflight returned HTTP ${PROBE}; refusing to measure the error path" >&2
    kill "$GW" 2>/dev/null || true
    exit 1
  fi

  "$LOCUST" -f "${REPO_ROOT}/loadtest/locustfile_gateway.py" \
    --headless -u "$USERS" -r "$USERS" -t "$RUNTIME" \
    --csv "${OUT}/${ARM}" --only-summary \
    2>&1 | redact > "${OUT}/${ARM}.stdout.txt" || true

  curl -s "http://127.0.0.1:${PORT}/metrics" > "${OUT}/${ARM}.metrics.txt"
  kill "$GW" 2>/dev/null || true
  wait "$GW" 2>/dev/null || true
done

echo
"$PY" "${REPO_ROOT}/loadtest/summarize_policy.py" "$OUT"
