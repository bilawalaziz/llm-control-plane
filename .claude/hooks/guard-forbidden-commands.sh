#!/usr/bin/env bash
# PreToolUse(Bash) guard for the one prohibition in this repo that is a pure
# string match rather than a judgement call:
#
#   docker compose down -v  destroys the Postgres volume holding the decision log
#                           every published number in the README was read from
#
# It is worth enforcing because the cost of getting it wrong is not a bad diff --
# the data cannot be regenerated. Anything recoverable from git belongs in a
# convention, not in a guard.
#
# Registered in .claude/settings.json. A hook file on its own does nothing.
#
# Exit 2 blocks the call and shows stderr to the model. Any other non-zero would
# surface as a hook failure rather than a refusal, so 2 is load-bearing.

set -uo pipefail

payload=$(cat)
tool=$(printf '%s' "$payload" | jq -r '.tool_name // empty')
[ "$tool" = "Bash" ] || exit 0

command=$(printf '%s' "$payload" | jq -r '.tool_input.command // empty')
[ -n "$command" ] || exit 0

# One command per line, so each is judged on its own words. Splitting on the
# separators is what anchors the match at a *command* position: matching across
# the whole string would flag `grep "docker compose down -v" rules/*.md`, which
# is a search, not a teardown. A guard that blocks reading the rule it enforces
# gets switched off -- after which it guards nothing.
#
# Runs of horizontal whitespace collapse too, so "docker   compose" is matched
# the same way as the obvious spelling. Only horizontal: squeezing [:space:]
# would fold the newlines back into one line and undo the split.
segments=$(printf '%s' "$command" | tr ';&|()' '\n' | tr -s ' \t' ' ')

# `--volumes` as well as `-v`, and the legacy hyphenated `docker-compose`. The
# long form is the one a careful person reaches for, so missing it would leave
# the guard covering only the spelling nobody deliberate uses.
VOLUME_FLAG='( --volumes( |$)| -[a-zA-Z]*v( |$))'

if printf '%s' "$segments" \
   | grep -Eq "^ *docker( +compose|-compose)\b.* down\b.*${VOLUME_FLAG}"; then
  cat >&2 <<'EOF'
Blocked: `docker compose down -v` destroys the Postgres volume.

That volume holds the decision log every published number in the README was read
from, and it cannot be regenerated. Use `make down` (or `docker compose down`
without -v) to stop the stack while keeping the data.

See rules/data-and-secrets.md.
EOF
  exit 2
fi

exit 0
