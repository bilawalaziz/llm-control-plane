# Known rough edges — flag, don't silently "fix" unless asked

Check each against the code before acting on it. Entries here have gone stale
before: two described defects that had already been fixed.

- **`decision_log` gets additive migration only.**
  `Database._add_missing_columns` adds declared-but-absent columns at startup,
  with their `NOT NULL` and their default, backfilling rows that are already
  there. It cannot rename, retype or migrate data, and it never drops anything.
  Anything beyond "there is one more column now" still needs real tooling.
- **Request coalescing across distinct prompts is built, and off by default.**
  `LCP_SEMANTIC_COALESCE_ENABLED`. A paraphrase arriving while a near-enough
  request is generating waits for that answer instead of starting a second
  generation — the window the semantic index cannot cover, since nothing is
  stored until the leader finishes. Measured: 2 generations → 1. Off by default
  because it accepts the *same* false-hit rate as the semantic cache on a
  different corpus, and 0.95 is the knee rather than a safe point.
  **Still true, and the part to keep in mind:** two paraphrases arriving
  genuinely simultaneously both find an empty registry and both generate. Best
  effort by design — closing it means holding a lock across the embedding.
  Concurrent *identical* prompts share one embedding round trip.
- **A rate limit inside the process relocates work rather than removing it.**
  Far fewer requests reach policy/cache/admission, and total gateway stage time
  barely moves — the limiter's own Redis round trip absorbs it. Both figures are
  in [isolation](../docs/isolation.md). Bounding the floor needs something in
  front of this process.
- **The in-flight counter's TTL saves an idle tenant, not a busy one.** It is
  refreshed on every acquire, so a tenant still sending traffic renews the key
  holding its own leaked slot. Deliberate, and pinned by a test.
- **`release_slot` awaiting in a teardown is the shape to watch for.** It was
  fixed in the streaming path; the same hazard applies anywhere new work is added
  to a generator's `finally`. See `rules/conventions.md`.
- **Storm arms' decision logs are partial samples** by design; the writer sheds
  rows and counts them.
- **`other-project` is not used here.** This repo talks to host Ollama on 11434
  directly. The second Ollama on 11435 belongs to another project.
