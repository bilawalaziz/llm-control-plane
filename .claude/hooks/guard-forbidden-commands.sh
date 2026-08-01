#!/usr/bin/env bash
# PreToolUse(Bash) guard for the two prohibitions in this repo that are pure
# string matches rather than judgement calls.
#
# Both were prose in CLAUDE.md, which means they held only for as long as an
# agent read and remembered them. These two are worth enforcing because the cost
# of getting them wrong is not a bad diff:
#
#   ruff format             rewrites nearly every file in a repo that has never
#                           been formatted, burying any real change
#   docker compose down -v  destroys the Postgres volume holding the decision log
#                           every published number in the README was read from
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

# Collapse runs of whitespace so "ruff   format" and a line-broken command are
# matched the same way as the obvious spelling.
normalised=$(printf '%s' "$command" | tr '\n' ' ' | tr -s '[:space:]' ' ')

# Anchored at a *command* position -- start of line, or after ; && || | ( -- and
# not merely after a space. Matching anywhere flagged `grep ruff format
# rules/gate.md`, which is a search, not a formatting run. A guard that blocks
# reading the rule it enforces gets switched off, and then it guards nothing.
CMD_START='(^|[;&|(])[[:space:]]*'

if printf '%s' "$normalised" | grep -Eq "${CMD_START}ruff[[:space:]]+format([[:space:]]|$)"; then
  cat >&2 <<'EOF'
Blocked: `ruff format` is forbidden in this repository.

This code has never been formatted and is hand-formatted with deliberate line
grouping; the formatter would rewrite nearly every file. There is no `make
format` target for this reason. The gate is `ruff check .` only.

See rules/gate.md. If this is genuinely intended, run it outside Claude Code.
EOF
  exit 2
fi

# `--volumes` as well as `-v`, and the legacy hyphenated `docker-compose`. The
# long form is the one a careful person reaches for, so missing it would leave
# the guard covering only the spelling nobody deliberate uses.
VOLUME_FLAG='([[:space:]]--volumes([[:space:]]|$)|[[:space:]]-[a-zA-Z]*v([[:space:]]|$))'

if printf '%s' "$normalised" \
   | grep -Eq "${CMD_START}docker([[:space:]]+compose|-compose)\b.*[[:space:]]down\b.*${VOLUME_FLAG}"; then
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
