#!/usr/bin/env bash
# The gate in containers, for a machine without make or a Linux venv.
#
#   scripts/check.sh            what is in the working tree
#   scripts/check.sh --staged   what is staged; the pre-commit hook uses this
#
# Each group of test files gets its own throwaway Postgres and Redis, so groups
# run side by side and the decision-log volume is never touched.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 1

GROUPS_N=4
ID="lcp-check-$$"
mkdir -p .scratch
LOGS="$(mktemp -d .scratch/check.XXXXXX)"

# Git Bash rewrites arguments that look like paths before docker sees them.
docker() { MSYS_NO_PATHCONV=1 command docker "$@"; }

cleanup() {
  for i in $(seq 0 $((GROUPS_N - 1))); do
    docker rm -f "$ID-test$i" "$ID-pg$i" "$ID-redis$i"
  done >/dev/null 2>&1
  docker rm -f "$ID-lint" "$ID-collect" >/dev/null 2>&1
  docker image rm "$ID" >/dev/null 2>&1
}
trap cleanup EXIT
trap 'exit 130' INT TERM

if [ "${1:-}" != "--staged" ]; then
  cp "$(git rev-parse --git-path index)" "$LOGS/index"
  export GIT_INDEX_FILE="$PWD/$LOGS/index"
  git add -A 2>/dev/null
fi
TREE="$(git write-tree)" || exit 1

echo "check: building"
if ! git archive "$TREE" | docker build -q -t "$ID" -f scripts/check.Dockerfile - >"$LOGS/build.log" 2>&1; then
  tail -20 "$LOGS/build.log" >&2
  exit 1
fi

run_group() {
  local i="$1"
  docker run -d --name "$ID-redis$i" redis:7-alpine \
    redis-server --port 6380 --save "" --appendonly no >/dev/null || return 1
  docker run -d --name "$ID-pg$i" --network "container:$ID-redis$i" \
    -e POSTGRES_USER=lcp -e POSTGRES_PASSWORD=lcp -e POSTGRES_DB=lcp -e PGPORT=5433 \
    --tmpfs /var/lib/postgresql/data postgres:16-alpine >/dev/null || return 1
  # Over TCP: the image's first, socket-only server would answer too early.
  for _ in $(seq 60); do
    docker exec "$ID-pg$i" pg_isready -q -h 127.0.0.1 -p 5433 -U lcp -d lcp 2>/dev/null && break
    sleep 0.5
  done
  # The suite has hung rather than failed before, so it is capped.
  docker run --name "$ID-test$i" --network "container:$ID-redis$i" "$ID" timeout 600 \
    sh -c "python -m pytest -q \$(ls -S tests/test_*.py | awk 'NR % $GROUPS_N == $i')"
}

echo "check: lint and suite"
pids=()
docker run --name "$ID-lint" "$ID" sh -c 'ruff check . && ruff format --check .' >"$LOGS/lint.log" 2>&1 &
pids+=($!)
docker run --name "$ID-collect" "$ID" python -m pytest --collect-only -q >"$LOGS/collect.log" 2>&1 &
pids+=($!)
for i in $(seq 0 $((GROUPS_N - 1))); do
  run_group "$i" >"$LOGS/test$i.log" 2>&1 &
  pids+=($!)
done
failed=0
for pid in "${pids[@]}"; do wait "$pid" || failed=1; done

tail -qn 1 "$LOGS"/lint.log "$LOGS"/test*.log
# Splitting by file could drop one without anything failing, so the groups must
# add up to what pytest collects.
collected="$(grep -c '::' "$LOGS/collect.log")"
ran="$(grep -ohE '[0-9]+ (passed|skipped|xfailed)' "$LOGS"/test*.log | awk '{n += $1} END {print n + 0}')"
if [ "$failed" = 0 ] && [ "$collected" -gt 0 ] && [ "$ran" = "$collected" ]; then
  echo "check: green, $ran of $collected tests"
  rm -rf "$LOGS"
  exit 0
fi
grep -hE '^(FAILED|ERROR|Would reformat|E  )' "$LOGS"/*.log | head -40 >&2
echo "check: FAILED ($ran of $collected tests accounted for); logs in $LOGS" >&2
exit 1
