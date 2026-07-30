# NEXT

Working state, so the next session resumes cold. Read `CLAUDE.md` first for the
rules and the environment traps; this file is only *where things stand*.

Last updated 2026-07-30.

## Where `main` is

Steps 1–7 plus 12, single-flight, the per-tenant in-flight cap and the
per-tenant request-rate limit. Three PRs merged (#1 minimum-credible, #2
concurrency cap, #3 rate limit). Nothing open.

The gate is `make check` — `ruff check .` and the suite. **Never `ruff format`**;
see `CLAUDE.md`.

## In progress

**`semantic-cache` (local branch, not pushed).** One commit: the embedding
client — an Ollama `/api/embed` wrapper that fails open on every path, with the
prefix handling `nomic-embed-text` needs. Measured before writing it: **~25 ms
warm, 2.3 s cold, 768 dims, 567 MiB of VRAM.** Nothing is wired into the request
path, and there is no threshold and no index yet.

That ordering is deliberate and should be kept: **the threshold is measured
before the cache is built.** A semantic cache is the first thing in this gateway
that can serve a *wrong* answer — a paraphrase and a near-miss ("capital of
Austria" / "capital of Australia") sit very close together in embedding space —
so the next step is a labelled pair set and a threshold sweep reporting true-hit
against false-hit rate. The default comes out of that sweep, not out of a round
number, and if the sweep says the safe threshold catches few paraphrases then
that is the result and it gets published.

The 25 ms is the other half of the story: the gateway's entire measured stage
budget is **4.25 ms**, so this layer changes what the gateway costs by an order
of magnitude on every request that misses the exact cache. Both halves belong in
the README next to the hit rate.

## Next, in order

1. **Finish the semantic cache (step 10).** Threshold sweep → index → wire it in
   → paired load campaign. The index has no foundation to build on: plain
   `redis:7-alpine` has no vector search, so the search is a dot product over a
   bounded per-scope set, and how that is held and invalidated is the design
   decision to get right.
2. **Step 8 — the declarative policy engine.** Entitlements are currently a JSON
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
