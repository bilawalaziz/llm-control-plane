# Known rough edges — flag, don't silently "fix" unless asked

Check each against the code before acting on it. Entries here have gone stale
before: two described defects that had already been fixed.

- **`decision_log` gets additive migration only.**
  `Database._add_missing_columns` adds declared-but-absent columns at startup,
  with their `NOT NULL` and their default, backfilling rows that are already
  there. It cannot rename, retype or migrate data, and it never drops anything.
  Anything beyond "there is one more column now" still needs real tooling.
  *(This entry said "no migration tooling" until 2026-08-01; that had been wrong
  since `f1ba25d`.)*
- **No request coalescing across *distinct* prompts.** Two callers asking the
  same thing in different words still generate twice; only an identical request
  hash coalesces, and a paraphrase arriving while the leader is still generating
  cannot hit the semantic index because nothing is stored yet. Measured: two
  concurrent paraphrases produce two generations. Closing it means treating a
  paraphrase as the same request *before either answer exists* — the semantic
  threshold decision made on a live request — and the labelled set says that
  threshold is not safe to run hot. Not a gap to close by building harder.
  Concurrent *identical* prompts no longer duplicate the embedding.
- **A rate limit inside the process relocates work rather than removing it.**
  99.6% fewer requests reach policy/cache/admission, but total gateway stage time
  fell only 6% — the limiter's own Redis round trip absorbs it. Bounding the
  floor needs something in front of this process.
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
