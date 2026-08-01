# The gate

```bash
ruff check .
pytest            # 275 tests, ~115s, needs Postgres and Redis up
```

There is **no `.github/workflows/` in this repo**, so that is the whole gate.
`.githooks/pre-commit` runs it before every commit — `make setup` points
`core.hooksPath` at it, and `LCP_SKIP_HOOKS=1` bypasses it, loudly. The hook
**refuses to run rather than skipping** when Postgres or Redis is down, so a
green commit always means the suite actually ran.

`.githooks/commit-msg` is where the account-wide `Co-Authored-By: Claude`
prohibition is actually enforced; it also rejects empty and contentless subjects.

**Never run `ruff format`.** This repo has never been formatted and is
hand-formatted with deliberate line grouping; the formatter would rewrite nearly
every file. The `git ls-files | xargs ruff format --check` rule that applies in
flex-e-trader **does not transfer here**. There is no `make format` target, on
purpose. Enforced, not just written down:
`.claude/hooks/guard-forbidden-commands.sh` blocks it at `PreToolUse`, registered
in `.claude/settings.json`.

The host has no `pg_isready` binary (account-wide rules explain why that matters).
Here, ask the container:
`docker compose exec -T postgres pg_isready -U lcp -d lcp`.
