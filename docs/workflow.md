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
make check     # lint, then the full suite (~120 s)
```

`.githooks/pre-commit` runs lint and the suite before the commit exists, and
`.github/workflows/ci.yml` runs them again on every pull request and on pushes to
`main`. The hook **refuses to run rather than
skipping** when Postgres or Redis is down — a hook that skips when
infra is down passes in exactly the situation where it was most needed.
`LCP_SKIP_HOOKS=1` bypasses it, loudly.

On Windows, or anywhere without `make`, only Docker is needed:
`git config core.hooksPath .githooks` turns the hooks on, and
`bash scripts/check.sh` runs the same gate in containers.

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

This machine has one RTX 4060 with ~6.0 GB usable (another desktop app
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
constraints a person would: standing rules in `rules/*.md`, commands for the gate
and for running a campaign safely, a skill covering how to tell a real
measurement from a clean-looking artefact, three review agents, and one hook.
**[`CLAUDE.md`](../CLAUDE.md) lists what each extension point holds** and is the
single place that mapping lives.

Reviewing the repo is **detect → plan → apply**, and the first two are different
agents writing different files:

1. `smell-auditor` sweeps the tree — a mechanical pass first (wider ruff
   selection, link resolution, hand-maintained counts, claims traced back to
   code), then the judgement pass against `rules/smells.md` — and writes
   `SMELLS.local.md`.
2. `remediation-planner` re-verifies each finding against the current tree, drops
   the ones that no longer hold, and writes `FIXPLAN.local.md`.
3. Applying is a person's call, from that plan.

Both files are gitignored. The split is deliberate: a finding repaired in the
same pass is a finding nobody reviewed, and an agent that plans its own findings
grades its own homework.

Two things worth knowing before relying on any of it. `.claude/agents/` is read
**when a session starts**, so an agent added mid-session is invisible to that
session — the "configuration that does nothing" case in `rules/smells.md`,
arriving from the tool rather than the repo. And no definition may carry a
measured constant: they go stale unwatched, which happened here to a
decision-log drop rate that a re-run had superseded.

**Every subagent run leaves a file in `.claude/prompts/`** — the prompt verbatim,
what came back, and what it changed. Gitignored, refused by the pre-commit hook,
and written when the agents are dispatched rather than after. A delegated search
is the one kind of work that otherwise leaves no artefact: the next session
re-dispatches the same agent against the same tree and pays again for the same
answer. [`rules/delegation.md`](../rules/delegation.md) is the rule.

## Commits and PRs

- Commit as soon as a coherent unit works; don't accumulate.
- Suite and linter before **each** commit, not before the PR.
- A message describing work the code does not do yet is a broken commit even if
  the tests pass.
- One PR per change, **merge commits rather than squash**, so the split history
  survives.
- Untracked scratch files in the working tree belong to whoever put them there.
  Leave them; never commit them.
