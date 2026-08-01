# Working in this repository

Setup, the gate, and the two workflows that matter: adding a capability, and
running a measurement. The rules themselves live in `rules/*.md` and load
automatically for any agent working here; this document is the human-readable
version of the same ground.

## Setup

```bash
make setup     # venv, deps, and git hooks (core.hooksPath -> .githooks)
make up        # Postgres on 5433, Redis on 6380
make check     # the gate
```

Ports are non-default **on purpose**. This machine runs other projects'
containers, and binding 5432/6379 would either collide with them or silently
point this gateway at another project's data.

Configuration is pydantic-settings with the `LCP_` prefix (`config.py`). Every
setting carries a comment explaining its default, and the defaults are
conservative: the cache and all three limits are off unless asked for. Copy
`config/policy.example.yaml` and `config/principals.example.json` to their
non-`example` names to enable policy and principals; neither real file is
committed.

## The gate

```bash
make format    # ruff format .  -- applies
make lint      # ruff check . && ruff format --check .  -- reports only
make check     # lint, then the full suite (281 tests, ~120 s)
```

There is **no `.github/workflows/`**, so `.githooks/pre-commit` is the whole
gate. It runs lint and the suite before the commit exists, and **refuses to run
rather than skipping** when Postgres or Redis is down — a hook that skips when
infra is down passes in exactly the situation where it was most needed.
`LCP_SKIP_HOOKS=1` bypasses it, loudly.

The standing expectation is that **every point on a branch is green**, not just
its tip. A broken intermediate "to be fixed in the next commit" destroys the
bisectable history that makes the log worth keeping.

Keep a reflow in its own commit. A formatting change folded into a behaviour
change is a diff nobody can review.

## Adding a capability

1. **Decide where in the stage order it goes, and write down why.** Every
   placement in `service.py` carries its reason in a docstring. If you cannot
   state why it sits where it does, the placement is not a decision yet — see
   [design.md](design.md) for the ones already made.
2. **Decide which way it fails.** Policy-shaped things fail closed; limiter- and
   cache-shaped things fail open. Assert the direction in a test, because a
   fail-open path is never exercised in normal operation.
3. **Write the test as the behaviour it pins**, and say in its docstring what
   breaks without it. Then **disable the fix and watch it go red** — if nothing
   fails, the test is not pinning what you think.
4. **If it can serve an answer other than the one asked for, it defaults off**,
   and its error rate gets measured before it is offered.
5. **Measure it, and put the number next to the claim.** A capability with no
   number is a claim, and this repo's contribution is the measurement.
6. **Record what it does not cover.** A figure whose limits are stated is
   usable; one whose limits a reader has to discover is not.

## Running a measurement

```bash
make warm                         # not optional
./loadtest/run_direct.sh          # baseline, no gateway
```

`make warm` first, always: a cold Ollama call measured **54.5 s** on this host
against ~1 s warm, and an unwarmed arm reports the model load as its own
latency. `make gpu` shows what is resident.

This machine has one RTX 4060 with ~6.0 GB usable (a resident dictation app
holds ~2174 MiB permanently). **Never start a GPU workload while something else
is measuring** — two Ollama processes on one card evict each other at ~54 s per
reload with no error, and the benchmark records the reload as its own latency.

Before trusting a green result, ask **what this arm would look like if it were
misconfigured**. If the answer is "the same", the arm proves nothing. That has
happened here more than once: a quota arm that ran clean across two campaigns
while never triggering a refusal, and three semantic arms that each paid ~32 ms
per request to hit nothing. The full catalogue is in `.claude/skills/measure/`,
which loads itself when the task matches.

Read effects from **outside** the process — count keys in Redis on your own
connection, query Postgres directly, watch the upstream's call count. The
gateway's own counters are a report, and they are incremented after the writes
they describe.

Campaign write-ups live beside their raw output; see the [docs index](README.md).

## Recording defects

The moment a bug or anomaly turns up, add a **one-line** entry to `NEXT.md`
*before* writing any fix, and tick it in the commit that closes it. A finding
that lives only in a session's context is lost when the session ends, and
separating discovery from repair means a deferred fix still leaves the defect
recorded. Anomalies that turn out to be deliberate still get a line, as a
documented limit.

Check a recorded gap against the code before working it — entries go stale.

## Agent tooling

The repository is configured so an agent working here inherits the same
constraints a person would. Each extension point holds the kind of thing it is
for, and nothing is duplicated between them.

| | |
|---|---|
| `rules/*.md` | Standing constraints, `@`-imported by `CLAUDE.md` so they always load |
| `.claude/commands/` | `/gate` runs the gate, `/campaign` runs a measurement safely, `/smell` audits the repo |
| `.claude/skills/measure/` | How to tell a real measurement from a clean-looking artefact |
| `.claude/agents/` | `campaign-auditor` reviews a finished run; `smell-auditor` sweeps the tree |
| `.claude/hooks/` | `guard-forbidden-commands.sh`, registered in `.claude/settings.json` |
| `*.local.md` | Machine-local, gitignored, refused by the pre-commit hook |

One prohibition is enforced rather than trusted: `docker compose down -v`
destroys the volume holding the decision log every published number was read
from, and that data cannot be regenerated. Anything git can undo stays a
convention — a guard is for what git cannot.

`/smell` writes `SMELLS.local.md`, which is gitignored. It reports and does not
fix: a finding repaired in the same pass is a finding nobody reviewed.

## Commits and PRs

- Commit as soon as a coherent unit works; don't accumulate.
- Suite and linter before **each** commit, not before the PR.
- A message describing work the code does not do yet is a broken commit even if
  the tests pass.
- One PR per change, **merge commits rather than squash**, so the split history
  survives.
- Untracked scratch files in the working tree belong to whoever put them there.
  Leave them; never commit them.
