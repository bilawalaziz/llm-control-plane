# NEXT

Working state, so the next session resumes cold. Read `CLAUDE.md` first for the
rules and the environment traps; this file is only *where things stand*.

Last updated 2026-08-01 (step 11, then cost attribution).

## Where `main` is

Steps 1–10 and 12. Seven PRs merged (#1 minimum-credible, #2 concurrency cap,
#3 rate limit, #4 repo tooling, #5 semantic cache, #6 policy engine, #7 ops
dashboard). Nothing open at time of writing.

The gate is `make check` — `ruff check .` and the suite. **Never `ruff format`**;
see `CLAUDE.md`.

## In progress

**`shed-to-cheaper`.** Step 11, complete. See its section below — the headline is
that the feature is built, tested, and **correctly refuses to arm** on this
hardware's measured quality delta.

## Step 10 is done

`semantic-cache` branch, 6 commits on top of `repo-tooling`, **135 tests, ruff
clean**. Threshold measured before the cache was built, index on plain Redis,
wired in behind a startup canary, and a paired campaign published.

Three defects came out of it, each found by running rather than reading:

- **the embedding backend collapsed every capitalised token to one id** (`Cat` ==
  `Dog` == `Zanzibar`, byte-identical), so entity flips were unseparable at any
  threshold. Lower-casing fixes it; a startup canary now refuses to arm the layer
  if the probe pair does not separate;
- **the populations overlap**, so no threshold on the labelled set is both useful
  and safe — 0.95 serves 37.5% of paraphrases at a 5% false-hit rate, and the
  pairs that survive every threshold are permutations of identical tokens;
- **cache writes were lost in the streaming teardown** — `cache.put` landed,
  `index.add` ran once in ~450 opportunities, and two campaigns measured zero
  hits while every table looked normal.

## Step 8 is done — branch `policy-engine`

pydantic-parsed YAML rules, hand-rolled evaluator, no OPA or Casbin. Four
semantics decide everything and each is pinned by a test: **deny beats allow
whatever the order**, **no match is a deny**, **overlapping allows intersect
their constraints rather than relaxing them**, and **a malformed file stops the
gateway** rather than degrading to "no policy".

Delegation is strictly subtractive — an `act` claim (RFC 8693 shaped) makes the
caller's grant the intersection with its delegator's, so no rule written on a
delegate can widen it, and a forged claim is not an escalation. Cross-tenant
delegation is refused.

`matched_rule` in the decision log now holds the policy rule; the router's rule
moved to a new `routing_rule` column, since overwriting one with the other left
the log able to explain the backend choice but not the authorisation.

**There is deliberately no `requests_per_second` constraint.** The rate limit is
checked before the model is known, so a per-model rate rule could only apply
after the stage that enforces it had already run.

## Step 9 is done — same branch, `ops-dashboard`

`/ops` and `/ops/api/snapshot`, **off by default** because the page shows every
tenant's spend in one table. When disabled the routes are not registered at all,
so they do not appear in the schema. Percentiles come from Postgres over
successful requests only; breaker lights come from the live breakers, not the
log. A non-zero decision-log drop count marks the snapshot **partial** and puts
a banner on the page — the writer sheds hardest during the incidents somebody
opens this page to understand.

**No ramp-load button**, deliberately: it would be a load-generating endpoint
inside a multi-tenant gateway. One of the two original reasons has since expired
— shedding is built — and the footer now says which one still stands.

## Step 11 is done — branch `shed-to-cheaper`

**The feature is built, tested, and off, and that is the result rather than an
unfinished edge.** The plan said do not ship shedding without measuring the
answer-quality delta; the delta was measured and it refuses the substitution.

    phi3:mini    106/115  0.922
    llama3.2:1b   85/115  0.739
    delta +0.183, 95% CI [+0.091, +0.274], McNemar p = 0.0001
    gate: upper bound +0.274 vs a +0.100 tolerance -> will not arm

115 machine-graded tasks, no LLM judge, greedy decoding (the run reproduces
exactly). The tolerance was fixed before the first run. The gate compares the
**upper bound** of the interval, so an under-powered eval fails on width alone —
measuring less must not make shedding easier to turn on.

The loss is not evenly spread and the report breaks it out: factual recall gives
up 11 points, instruction-following *gains* 4, and arithmetic collapses from
0.920 to 0.520. An average would have hidden the one population that is actually
harmed.

**The declared cheap tier is not a shed target and this is worth remembering.**
`qwen3.5:0.8b` is a reasoning model: 134 tokens to answer "Paris", 496 to answer
"156", and at a 2048-token ceiling 57 of 115 responses still returned no content
at all. Under the gateway's own 512-token cap it answers roughly half of a
trivial set with an empty string. It is cheaper per 1000 tokens and far more
expensive per answer, which the rate card cannot see — hence the gate's
`cheaper_per_answer` condition.

Design notes that will not be obvious from the diff:

- **The report decides which pair may be shed**, not a setting. There is no
  `LCP_SHED_FROM_MODEL`, because it would let an operator point shedding at a
  model nobody measured — the gate defeated by an environment variable.
- **Two watermarks, not one threshold.** Shedding suppresses the signal that
  caused it, so a single threshold oscillates at the request rate.
- **And a release timer**, because the fix above creates the opposite trap: a
  backend with no traffic produces no observations, its rolling p95 freezes
  above the low watermark, and the latch would be permanent.
- **`model` in the decision log now holds what actually answered**, with
  `shed_from` holding what was asked for. Not tidiness: leaving the requested
  model there would price a shed request at the rate of the model it was shed
  away from, so spend shedding would save nothing in the one place anyone checks.
- **A named model needs `x-lcp-allow-downgrade`.** The router already treats a
  named model as a correctness statement rather than a preference.
- **Shedding runs on `enabled_backends=mid,expensive`**, not the default
  `cheap,mid`, because that is the pair with a quality report. Both fit in VRAM
  at 3814 + 2052 MiB against a ~6.0 GB budget, with little to spare.

`loadtest/run_shed.sh` deliberately raises the tolerance to 0.30 to exercise the
mechanism under load. **That value must not reach a deployment**; it exists so
the campaign can observe a code path the evidence otherwise keeps closed, and
the script says so at the top and in its output.

## Cost attribution — fixed, branch `failover-pricing`

`record.model` was seeded from the request and never updated, so a row's cost was
computed from the model the caller *named* rather than the one that generated the
tokens. Three paths were wrong and the biggest was not the one that was recorded
as a known gap:

- **a request that named no model was free.** `model` stayed `""`, `usd_cost("")`
  is 0.0, so it recorded zero spend and refunded its whole quota reservation. The
  routing policy exists to serve exactly these requests;
- **a failed-over request was priced at the tier it failed away from**;
- **a cache hit was billed as spend** — `finish` recomputed `usd_cost` from the
  replayed token counts, overwriting the zero `lookup_cache` had set. $2.53e-6 per
  hit on phi3:mini, counted as spend *and* as cost-avoided.

The cache one had a test asserting `usd_cost == 0.0`. It used `stub-model`, which
has no rate-card entry and costs zero however the code behaves, so it passed for
the whole life of the defect. **When a cost assertion uses a fixture model, check
the fixture is priced** — the test now asserts that too.

`model` now always names what answered; `requested_model` is a new nullable column
for what was asked. Failover and shedding stay distinguishable: `shed_from` marks
a deliberate substitution under pressure, `attempts > 1` marks a fallback after a
break.

## Three shed candidates, none of them viable — and that is the finding

    llama3.2:1b -> qwen3.5:0.8b   disqualified: empty answers under the cap
    phi3:mini   -> llama3.2:1b    +0.183  95% CI [+0.091, +0.274]
    llama3.2:3b -> llama3.2:1b    +0.148  95% CI [+0.066, +0.230]

Against a 10-point tolerance fixed before any of them ran. **The cheap side is
the anchor**: `llama3.2:1b` sits at 0.739 and every partner that fits this GPU
beats it by more than the tolerance allows. Arithmetic is the recurring hole —
0.520, against 0.760 even for the same-family 3B.

The conclusion is not "keep hunting". At this parameter scale the quality step
between adjacent tiers is larger than any tolerance worth shipping, so shedding
between them cannot be made safe by picking a different pair. It becomes viable
when the expensive side is large enough that a small model is a *near* substitute
rather than a different capability — which this 8 GB card cannot hold two of.

Use `--rebuild` on an archive to replay a report without spending GPU time.

## Next, in order

1. **Nothing is blocking.** The plan's steps 1–12 are complete and the known
   gaps below are the remaining work, in no forced order.
2. **The noisy-neighbour re-run with shedding available** needs a shed target
   that passes, and per the section above that is a hardware question rather
   than a search problem.

## Open defects

One line each, written when found and ticked when fixed. A finding that lives
only in a session's context is lost when the session ends.

- [x] `lookup_semantic` embeds **before** `cache.acquire`, so N concurrent
      identical misses pay N embedding round trips; single-flight coalesces the
      upstream call and not the embedding — `service.py:640`. Measured 8→1
- [x] `_add_missing_columns` adds a column without its `NOT NULL` or its
      default, so a **migrated** database's schema differs from a **fresh** one
      — `db.py:246`. Preventive: the live database has no drift today, checked
      column by column
- [x] The suite only ever builds fresh databases, so no test can see that drift;
      `_add_missing_columns` has no test at all
- [x] The gaps list below claimed `decision_log` has no migration tooling —
      stale since `f1ba25d`, which added exactly that
- [x] `release_slot` awaits Redis inside the streaming teardown, so a client
      disconnect cancels it and **`finish` never runs**: no decision row, no
      latency metric, and no quota settlement — `service.py:1222`
- [x] A disconnected request's quota reservation is therefore never returned;
      `schedule_settlement` is cancellation-proof but is called from the code
      that gets skipped
- [x] The in-flight counter's TTL is refreshed on every acquire, so an abandoned
      slot drains only for an *idle* tenant; `concurrency.py`'s docstring and
      `test_an_abandoned_counter_drains_rather_than_leaking` both claim it always
      drains — documented and pinned by a test, the behaviour itself is
      deliberate
- [x] `Path("")` is `Path(".")`, so a blank `LCP_POLICY_FILE` parses the working
      directory instead of falling back to the allow-list — `service.py:1366`
- [x] `config/principals.example.json` grants `mistral:latest`, which is no
      longer a backend
- [x] Nothing checks a principal's `allowed_models` against the models the
      backends actually serve, so a stale grant surfaces as a 404 at request
      time — which is how the example above stayed wrong

## Known gaps carried forward

- **Cost attribution is fixed as of 2026-08-01** — see the section below. The
  gap recorded here (failover pricing) turned out to be one of three.
- **~~`Path("")` is `Path(".")`~~ — guarded as of 2026-08-01.** Blank is
  normalised to absent; a path that is set but is not a file is fatal. The
  workaround (use a named-but-absent path) is no longer needed.

- **`decision_log` gets additive migration only.** `Database._add_missing_columns`
  adds declared-but-absent columns at startup, with their `NOT NULL` and their
  default, backfilling rows that are already there. It cannot rename, retype or
  migrate data, and it never drops anything — those still need real tooling. (An
  earlier version of this entry said there was no tooling at all; that has been
  wrong since `f1ba25d`.)
- **Request coalescing across distinct prompts is built and off by default**
  (`LCP_SEMANTIC_COALESCE_ENABLED`, 2026-08-01). A paraphrase arriving while a
  near-enough request is generating waits for that answer instead of starting a
  second generation: measured 2 generations → 1. It is off for the same reason
  the semantic cache is — it accepts the same false-hit rate on a different
  corpus, and the labelled set says that threshold is not safe to run hot.
  What it does **not** do: two paraphrases arriving genuinely simultaneously both
  find an empty registry and both generate. Best effort by design; closing that
  means holding a lock across the embedding.
  **Concurrent *identical* prompts no longer duplicate the embedding** either,
  which they did until 2026-08-01: the embed happens before the single-flight
  lock, so 8 concurrent misses paid 8 round trips. One call per prepared text now.
- **The rate limit relocates a storm's cost** one stage earlier rather than
  removing it. The floor is auth plus one Redis call, and bounding it needs
  something in front of this process.
- **Storm arms' decision logs are partial samples** by design; the writer sheds
  rows and counts them.
- **`other-project` is not used here.** This repo talks to host Ollama on 11434
  directly. The second Ollama on 11435 belongs to another project.
