# The gate

```bash
make format       # ruff format . -- run it before the gate, not during
make check        # ruff check . && ruff format --check . && pytest
```

The suite takes ~2 minutes and needs Postgres and Redis up. Its size is whatever
`make test` reports — a count written here is a hand-maintained number that goes
stale on the next test added, which is a smell this repo lists.

`.github/workflows/ci.yml` runs the same lint and suite on every pull request
and on pushes to `main`, with a pinned ruff.
`.githooks/pre-commit` runs the gate before every commit — `make setup` points
`core.hooksPath` at it, and `LCP_SKIP_HOOKS=1` bypasses it, loudly. The hook
**refuses to run rather than skipping** when Postgres or Redis is down, so a
green commit always means the suite actually ran.

**Merging runs this same gate twice**, through `make merge PR=<n>` — once on the
branch and once on the updated base, because a base that moved underneath a
branch is exactly what a branch-only run cannot see. The checks around it, and
why none of them is optional, are the account-wide `~/.claude/rules/pr-merge.md`;
`scripts/merge-pr.sh` is the implementation. Never run its steps by hand.

`.githooks/commit-msg` is where the account-wide `Co-Authored-By: Claude`
prohibition is actually enforced; it also rejects empty and contentless subjects.

**Formatting is `ruff format`, and the gate only checks it.** `make format`
rewrites; `make lint` and the pre-commit hook run `--check` and report. A hook
that reformats mid-commit would stage code the author never read.

Keep formatting commits separate from behaviour commits. A reflow mixed into a
change is a diff nobody can review.

The host has no `pg_isready` binary (account-wide rules explain why that matters).
Here, ask the container:
`docker compose exec -T postgres pg_isready -U lcp -d lcp`.
