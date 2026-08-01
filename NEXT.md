# NEXT

Working state, so the next session resumes cold. `CLAUDE.md` and `rules/*.md`
carry the rules and the environment traps; this file is only *where things
stand*.

## Where `main` is

Everything planned is built. The README's *What it does* is the capability list
and is not repeated here; this file carries only what is still open.

The gate is `make check` — `ruff check .`, `ruff format --check .`, and the full
suite. `make format` applies the formatting; see `rules/gate.md`.

Three layers can serve an answer other than the one asked for — the semantic
cache, semantic coalescing and shedding — and **all three are off by default**.
Each is a decision about a measured error rate, not a flag to flip.

## Open defects

One line each, written when found and ticked when fixed. A finding that lives
only in a session's context is lost when the session ends.

- [x] README findings table and `docs/design.md` quoted the victim p95 as 956 →
      6314 ms; the raw CSVs say 780 → 5800. Stale pair from the superseded first
      run (`c78625d`).
- [x] `CLAUDE.md` and `docs/workflow.md` carried the same agent-tooling table;
      `NEXT.md` and `rules/rough-edges.md` carried the same limits list.
- [x] `docs/policy.md` cited a 1.44 ms gateway baseline with no source — it is
      the [semantic](docs/semantic.md) control arm, now named.
- [x] The cache campaign's raw output (`u8`/`u64`/`u512`) had been deleted when a
      later campaign reused the directory, leaving two published tables pointing
      at output no longer in the tree. Restored from `38939bc`.
- [x] `docs/ops.md` and three rule files quoted a 44% decision-log drop rate from
      a superseded arm; the committed metrics say 65%.
- [x] `docs/shedding.md` and `docs/semantic.md` carried modelled-cost figures
      from before the 2026-08-01 pricing fix without saying so.
- [x] The within-family similarity check quoted as 74% / 61% / 35% had **no
      committed script**. `evals/family_similarity.py` now reproduces it —
      73.8% / 61.3% / 35.0%, with the cross-family population the original never
      reported.

## Known limits

**`rules/rough-edges.md` is the list**, and it is `@`-imported so it always
loads. It is not repeated here — the same list in two files is edited in one, and
these entries have gone stale before.

The one that shapes what is worth attempting next: **shed-to-cheaper does not arm
on this hardware.** Three candidate pairs against 115 graded tasks and a
10-point tolerance fixed before any run; all three failed. `llama3.2:1b` anchors
the cheap side at 0.739 and every partner that fits this GPU beats it by more
than the tolerance allows, including its own family one size up. The step between
adjacent tiers at this parameter scale is a change in capability, not a discount,
so a fourth candidate will not change it.

## Next, in order

1. **Nothing is blocking.** The limits above are the remaining work, in no
   forced order, and several are hardware questions rather than code ones.
2. **The noisy-neighbour re-run with shedding available** needs a shed target
   that passes, which this 8 GB card cannot supply.
3. **A campaign for semantic coalescing.** The published semantic table is one
   user per prompt, so it can neither show nor refute the feature; measuring it
   needs a workload with concurrent paraphrases.
4. **Re-run `evals.family_similarity` against a cased embedding model.** The
   same-family and cross-family populations overlap at the bottom (0.7855 against
   0.7929) on `nomic-embed-text`; whether that is the corpus or the model is
   unanswered, and it takes ~40 s to find out.
