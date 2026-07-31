# NEXT

Working state, so the next session resumes cold. Read `CLAUDE.md` first for the
rules and the environment traps; this file is only *where things stand*.

Last updated 2026-07-31.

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

## Next, in order

1. **Step 8 — the declarative policy engine.** Entitlements are currently a JSON
   principal store plus hand-written checks in `service.py`. The plan calls for
   pydantic-parsed YAML rules with a hand-rolled evaluator — deliberately not OPA
   or Casbin, which would turn the judgment being assessed into configuration.
   Policy evaluation must **fail closed**.
3. **Step 9 — the ops dashboard.** Greenfield: three routes, no template, static
   or frontend anything exists yet. Reads the decision log and the Prometheus
   counters. The plan's visible surface is tenant spend bars, per-model
   percentiles, breaker lights and a ramp-load button.
4. **Step 11 — shed-to-cheaper.** Gated on a measured quality delta, so it needs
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
