# NEXT

Working state, so the next session resumes cold. `CLAUDE.md` and `rules/*.md`
carry the rules and the environment traps; this file is only *where things
stand*.

## Where `main` is

**All twelve planned steps are complete**, plus the per-tenant concurrency cap
and rate limit. The gate is `make check` — `ruff check .` and the suite, 281
tests. **Never `ruff format`**; see `rules/gate.md`.

| | |
|---|---|
| 1–2 | baseline load test with no gateway in the path, then a streaming gateway + Postgres decision log |
| 3–4 | JWT auth and principals; pre-flight quota admission |
| 5–6 | three backends with routing; per-backend circuit breakers |
| 7 | exact-match cache with single-flight |
| 8 | declarative policy engine, hand-rolled |
| 9 | ops dashboard, off by default |
| 10 | semantic cache, threshold measured before it was built |
| 11 | shed-to-cheaper, gated on a measured delta |
| 12 | noisy-neighbour isolation experiment |

Three layers can serve an answer other than the one asked for — the semantic
cache, semantic coalescing and shedding — and **all three are off by default**.
Each is a decision about a measured error rate, not a flag to flip.

## Open defects

One line each, written when found and ticked when fixed. A finding that lives
only in a session's context is lost when the session ends.

*(none open)*

## Known limits

These are measured and deliberate. Check each against the code before acting on
one — an entry can outlive the thing it describes.

- **Shed-to-cheaper does not arm on this hardware.** Three candidate pairs were
  measured against 115 graded tasks and a 10-point tolerance fixed before any
  run; all three failed. `llama3.2:1b` anchors the cheap side at 0.739 and every
  partner that fits this GPU beats it by more than the tolerance allows —
  including its own family one size up. The step between adjacent tiers at this
  parameter scale is a change in capability, not a discount, so a fourth
  candidate will not change it. Shedding is a **cost** control here and never a
  latency one: both models share one card, so moving a request between them
  shortens no queue.
- **No request coalescing across *distinct* prompts unless enabled.**
  `LCP_SEMANTIC_COALESCE_ENABLED` lets a paraphrase wait for a near-enough
  request that is already generating (measured 2 generations → 1). Two
  paraphrases arriving genuinely simultaneously both find an empty registry and
  both generate — best effort by design, since closing it means holding a lock
  across the embedding.
- **The rate limit relocates a storm's cost** one stage earlier rather than
  removing it. The floor is auth plus one Redis call, and bounding it needs
  something in front of this process.
- **`decision_log` gets additive migration only.** Columns are added at startup
  with their `NOT NULL` and default, backfilling existing rows. Renames, retypes
  and data migrations still need real tooling.
- **The in-flight counter's TTL saves an idle tenant, not a busy one.** It is
  refreshed on every acquire, so a tenant still sending traffic renews the key
  holding its own leaked slot.
- **Storm arms' decision logs are partial samples** by design; the writer sheds
  rows under load and counts them.
- **`other-project` is not used here.** This repo talks to host Ollama on 11434
  directly; the second Ollama on 11435 belongs to another project.

## Next, in order

1. **Nothing is blocking.** The limits above are the remaining work, in no
   forced order, and several are hardware questions rather than code ones.
2. **The noisy-neighbour re-run with shedding available** needs a shed target
   that passes, which this 8 GB card cannot supply.
3. **A campaign for semantic coalescing.** The published semantic table is one
   user per prompt, so it can neither show nor refute the feature; measuring it
   needs a workload with concurrent paraphrases.
