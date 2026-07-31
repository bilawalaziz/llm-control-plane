# NEXT

Working state, so the next session resumes cold. Read `CLAUDE.md` first for the
rules and the environment traps; this file is only *where things stand*.

Last updated 2026-07-31 (step 8).

## Where `main` is

Steps 1–7 plus 12, single-flight, the per-tenant in-flight cap and the
per-tenant request-rate limit. Three PRs merged (#1 minimum-credible, #2
concurrency cap, #3 rate limit). Nothing open.

The gate is `make check` — `ruff check .` and the suite. **Never `ruff format`**;
see `CLAUDE.md`.

## In progress

**`semantic-cache` (local branch, not pushed at time of writing).** See the next
section — the work is complete; the branch is off `repo-tooling`, so
[PR #4](https://github.com/bilawalaziz/llm-control-plane/pull/4) merges first.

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
inside a multi-tenant gateway, and the thing it existed to demonstrate
(shed-to-cheaper) is step 11 and is not built.

## Next, in order

1. **Step 11 — shed-to-cheaper.** Gated on a measured quality delta, so it needs
   the eval scaffolding from step 10 first. Shipping a load-shedder that silently
   downgrades answer quality without having measured the downgrade is the one
   version of this feature that must not ship.

## Known gaps carried forward

- **`decision_log` has no migration tooling.** A new column needs a manual
  `ALTER TABLE … ADD COLUMN IF NOT EXISTS` on any existing database; `attempts`
  needed it once already.
- **No request coalescing across distinct prompts** — measured, documented, not
  fixed.
- **The rate limit relocates a storm's cost** one stage earlier rather than
  removing it. The floor is auth plus one Redis call, and bounding it needs
  something in front of this process.
- **Storm arms' decision logs are partial samples** by design; the writer sheds
  rows and counts them.
- **`other-project` is not used here.** This repo talks to host Ollama on 11434
  directly. The second Ollama on 11435 belongs to another project.
