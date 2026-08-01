# CLAUDE.md

Guidance for Claude Code (and any agent) working in this repository.

## Project overview

An OpenAI-compatible LLM gateway: JWT auth, declarative-ish entitlements,
pre-flight spend admission, per-tenant rate and concurrency limits, routing with
circuit breaking across local Ollama backends, and an exact-match response cache.

**The proxy is not the contribution — the measurement is.** LiteLLM and Portkey
exist. What this repo claims is a cost and latency study of what a control plane
does to tail latency under pressure, with a working gateway attached so the
numbers mean something. That has a standing consequence for how work is done
here: **a change to the request path is not finished until it has been measured**,
and the measurement goes in the README next to the claim it supports.

`NEXT.md` carries current state and what to pick up next.

## Architecture map

Everything is under `src/llm_control_plane/`. The request path, in order:

| Stage | Module | Notes |
|---|---|---|
| trace id, request size cap | `app.py` | raw ASGI middleware; `BaseHTTPMiddleware` cancels streaming cleanup |
| auth | `auth.py`, `principals.py` | JWT in, entitlements resolved **server-side** from `config/principals.json` |
| rate limit | `ratelimit.py` | token bucket, Lua, **first** after auth — it bounds the gateway itself |
| policy / model selection | `policy.py`, `service.py`, `router.py` | declarative YAML rules (deny beats allow, no match denies), then ordering by `cheapest \| fastest \| quality` |
| cache | `cache.py`, `hashing.py` | exact match, per-tenant by default, single-flight via a Redis lock |
| admission | `estimation.py`, `quota.py`, `cost.py` | tiktoken estimate → atomic Redis check-and-reserve → settle against real usage |
| in-flight cap | `concurrency.py` | after admission, before dispatch; **fails open** |
| dispatch | `upstream.py`, `breaker.py` | streaming passthrough, no buffering; per-backend breaker |
| record | `db.py`, `metrics.py` | exactly one decision-log row per request, on every terminal path |
| *(read-side)* | `ops.py`, `ops_page.py` | `/ops` dashboard, **off by default** — it shows every tenant's spend |

`service.py` owns the order of the stages, and each placement has a written
reason in its docstring. Read those before moving anything: the cache sits after
policy so it cannot leak entitlement, and before admission because a hit performs
no inference and has no spend to reserve.

## Dev workflow

```bash
make setup     # venv, deps, and git hooks
make up        # Postgres on 5433, Redis on 6380
make check     # the gate: ruff check . && pytest
make warm      # load the load-test models before measuring anything
make gpu       # what is resident on the card right now
```

The stack ports are non-default **on purpose**. This machine runs other projects'
containers, and binding 5432/6379 would either collide with them or silently
point this gateway at another project's data.

Settings are pydantic-settings with the `LCP_` prefix (`config.py`); every one
carries a comment explaining the default, and the defaults are conservative on
purpose — the cache and all three limits are off unless asked for.

## The gate

```bash
ruff check .
pytest            # ~270 tests, ~70s, needs Postgres and Redis up
```

There is **no `.github/workflows/` in this repo**, so that is the whole gate, and
`.githooks/pre-commit` runs it before every commit (`make setup` points
`core.hooksPath` at it; `LCP_SKIP_HOOKS=1` bypasses, loudly).

**Never run `ruff format`.** This repo has never been formatted and is
hand-formatted with deliberate line grouping; the formatter would rewrite nearly
every file. The `git ls-files | xargs ruff format --check` rule that applies in
flex-e-trader **does not transfer here**. There is no `make format` target for
this reason.

**`pg_isready` is not installed on this host.** A wait loop written as
`until pg_isready -h localhost; do sleep 2; done` never fails — it spins forever
and reads as a hung test run. Ask the container:
`docker compose exec -T postgres pg_isready -U lcp -d lcp`.

## Measurement rules — this is the part that is graded

- **Warm every model an arm will touch.** A cold Ollama call measured **54.5 s**
  on this host against ~1 s warm. An unwarmed arm reports the model load as its
  own latency and invalidates the run. `make warm`.
- **Never start a GPU workload while something is measuring.** RTX 4060, 8188 MiB,
  and another desktop app holds ~2174 MiB permanently — models get **~6.0 GB**. Two
  Ollama processes on one card evict each other at ~54 s per reload, with no
  error, so the benchmark silently records the reload as its own latency.
- **Never edit a running bash script.** Bash reads scripts incrementally and an
  edit can corrupt execution mid-campaign. The same goes for source files while
  a campaign runs: each arm starts a fresh gateway, so an edit between arms means
  different arms ran different code. Wait for the run to finish.
- **Every arm that exists to observe a refusal must assert the refusal happened.**
  The A3 quota arm ran clean for two campaigns while testing nothing: the tenant
  settled at 91% of its ceiling, was never refused, and the isolation table was
  empty while every other table in the run looked normal. **An arm cannot detect
  its own misconfiguration.**
- **Check `lcp_decision_log_write_failures_total` per arm.** Under a rejection
  storm the decision-log writer sheds rows — 46,010 of 104,176 (44%) in one arm.
  Reading the log at face value there would have reported a recovery as partial.
  Use locust's client-side view for any arm with heavy rejections; the gateway's
  stage counters corroborate it.
- **Instrument before you campaign.** Gateway overhead took three campaigns and
  was finally answered by `lcp_stage_duration_seconds`, which never touches the
  backend's variance. Two of those campaigns chased a 4 ms signal through a
  backend with seconds of noise. Reach for the stage histograms first.
- **Cost is modelled, never billed.** These are local models; real spend is zero.
  Rates live in `cost.py` and every published figure says "modelled" next to it.
  A fabricated cost presented as measured would sink the whole artifact.

## Known rough edges (flag, don't silently "fix" unless asked)

- **`decision_log` has no migration tooling.** The table is created by
  `metadata.create_all` and never migrated, so a new column needs a manual
  `ALTER TABLE decision_log ADD COLUMN IF NOT EXISTS …` against any existing
  database. `attempts` already required this once. Adding a column is therefore
  a real change, not a free one.
- **No request coalescing beyond the exact-match key.** Measured and documented,
  not fixed: with single-flight on, distinct concurrent prompts still each reach
  a backend.
- **A rate limit inside the process relocates work rather than removing it.**
  99.6% fewer requests reach policy/cache/admission, but total gateway stage time
  fell only 6% — the limiter's own Redis round trip absorbs it. Bounding the
  floor needs something in front of this process.
- **`config/policy.yaml` is optional and changes behaviour when present**: the
  per-principal `allowed_models` list is then ignored entirely. Absent falls back
  to it; malformed refuses to start. `config/policy.example.yaml` is tracked.
- **`config/principals.json` is gitignored**; `principals.example.json` is the
  tracked template. It has drifted from the live backend set before — an entry
  for a model no backend serves, and nobody entitled to a newly added tier.
- The locustfile in the cache campaign fires **two events per request** (total
  latency and TTFT), so locust's own request count and req/s are exactly **2×**
  the real figures. The gateway's Prometheus counters are authoritative.

## Conventions used in this codebase

- **Comments explain the decision, not the mechanism.** Nearly every non-obvious
  line carries why it is that way and what broke when it was not. Match that
  density; a change with no rationale reads as an accident here.
- **Redis operations that check-then-act are one registered Lua script**
  (`quota.py`, `ratelimit.py`, `concurrency.py`, `cache.py`). Two round trips
  race across workers. Follow the `register_script` idiom rather than adding a
  new pattern.
- **Fail closed on policy, fail open on limiters.** Losing the policy engine must
  deny; losing a limiter should cost isolation, not availability. Both directions
  are deliberate and are stated where they are implemented.
- **Every terminal path writes exactly one decision row**, including refusals —
  a denied request is the one you will later be asked to explain.
- **Tests are named as the behaviour they pin**, and their docstrings say what
  breaks without them. Integration tests run a real uvicorn on a real port; an
  in-process ASGI transport buffers responses and would make the no-buffering
  test quietly meaningless.
- **`StubBackend.reset()` is authoritative.** Add new stub state there, never
  only in `__init__`; `tests/test_stub_backend.py` enforces it.

## Rules — this repo

- Never `docker compose down -v`: the Postgres volume holds the decision log
  every published number was read from.
- Never commit `config/principals.json` or any `.env`. Provider keys come from
  the environment only, and prompt bodies are never written to the decision log —
  it stores a SHA-256 instead.
- `loadtest/results/**` is committed raw, including the runs that failed and
  their post-mortems. Do not tidy them: a campaign that was thrown away is part
  of the record of how the number was arrived at.

## Rules — all repos in this account

Standing decisions. Not defaults to weigh — they hold until the user changes them.

**Decide, don't ask.** Pick the best option and proceed; branch locally and work
there. State the choice and the assumption in your report. Stop and ask **only**
for: deleting a repo, branch, or file; anything destroying history or uncommitted
work; irreversible external disclosure. When creating a remote, default private.

**Never destroy.** Archive or unpin, never delete. No force-push to a shared
branch, no `reset --hard` over uncommitted work, no rewriting published history.

**Commit identity** lives in `CLAUDE.local.md`, which is gitignored and not
checked in. Set it **per-repo, never `--global`** — a global identity would
rewrite unrelated work repos on this machine. **Never write a
`Co-Authored-By: Claude` trailer** — 74 such commits were stripped across four
repos on 2026-07-28 and all four force-pushed; merged PRs still point at dead
SHAs. `.githooks/commit-msg` rejects it.

**Commit early, and keep every commit green.** Commit as soon as a coherent unit
works. Green at *every* point on the branch, not by its end — never commit a
broken intermediate to fix in the next commit. Suite and linter before **each**
commit, not before the PR. A message describing work the code doesn't do yet is a
broken commit even if tests pass. If tests fail, say so with the output; never
report an unfinished step as done.

**Reproduce CI locally before pushing.** A red remote after a push is a rule
violation, not bad luck. Here that means `make check`, since there is no CI.

**Diverge, never overwrite.** Any chance of mismatch → branch off and continue
there. Never resolve a conflict by discarding the other side. Suspect drift →
diff local against remote first; **local is the source of truth** on this machine.
Keep the divergent branch and report what diverged.

**PR flow.** One PR per repo, never straight to `main`. **Merge commits, not
squash**, so the split history survives. Merge this repo **before** the portfolio
page describing it — the site documents what the code contains. Branch off `main`
after the previous merge, never a stale base.

**If a page claims more than the code does, build it** — don't strip the claim.
Genuinely unbuilt work goes in an explicit "Planned" section plus a tracked task.

**Untracked scratch files** in the working tree (`TODO.md`, `runit.py`,
`error.md`, `burst_request.sh`, …) are the user's own work. Leave them; never
commit them.
