# NEXT

Working state, so the next session resumes cold. `CLAUDE.md` and `rules/*.md`
carry the rules and the environment traps; this file is only *where things
stand*.

## Where `main` is

Everything planned is built, including the operator surface: `/ops` with a
per-tenant drill-down, `/admin` for changing the rules at runtime, and an MCP
server over the admin API. The README's *What it does* is the capability list and
is not repeated here; this file carries only what is still open.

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
- [x] A locust task overridden in a subclass **without `@task`** silently runs
      the parent's: `tasks[0]` holds the parent function object, so the first
      coalescing run measured a random-prompt tight loop (79,304 requests for an
      expected 35) and still printed a clean table. `StreamingChatUser.pick_prompt`
      is the hook to override instead, and `run_coalesce.sh` now asserts its own
      request count.
- [x] The ops page had never worked in a browser. `ops_page.py` fetched
      `"api/snapshot"` **relative**, which from `/ops` resolves to
      `/api/snapshot` — not a route. `tests/test_ops_dashboard.py` asked for
      `/ops/api/snapshot` directly and the page test only grepped the HTML, so
      the suite was green either way. The new check reads the URL *out of the
      served page* and requests that, so it cannot pass for an unrelated reason;
      it was confirmed failing before the fix.
- [x] `ops.py`'s module docstring still quotes the superseded decision-log drop
      rate (46,010 of 104,176, 44%); `docs/ops.md` says 121,880 of 186,382 (65%).
      The sweep that fixed this covered the docs and three rule files and missed
      the source. It should cite `docs/ops.md`, not carry a second copy.
- [x] `summarize_coalesce.py` counted a cache hit as a refusal: the predicate was
      `decision <> 'allow'` and a served-from-cache row is `cache_hit`. Every arm
      of a clean run was flagged "not measuring what they claim", the count being
      exactly `coalesced + semantic hits`. It cried wolf on every run, which is
      how a real refusal would get read as noise.
- [x] The coalescing campaign ran **one control, at the middle spread**, on the
      stated ground that "generations with coalescing off do not depend on arrival
      timing". They do: the control took 11 semantic cache hits out of 35, and
      which paraphrases hit depends entirely on whether the leader stored its
      answer before the next arrival. Now a control at every spread, each treated
      arm compared only against the one sharing its timing.
- [x] **`capture_env.sh` was called wrongly by two runners and failed silently in
      both.** It takes `<label> <output-file>`; `run_coalesce.sh` passed one
      argument and `run_noisy.sh` passed none, both with `|| true`. Both fixed,
      and the coalescing campaign now captures per arm.
- [ ] All six committed `loadtest/results/noisy/*.env.txt` contain only that bash
      usage error instead of GPU residency and clocks. The noisy campaign is where
      the README's victim p95 780 → 5800 ms comes from, so its headline numbers
      have no machine state recorded beside them. **Not recoverable without
      re-running that campaign** — listed as a documented gap, not a pending fix.
- [x] The README and `docs/design.md` called cross-prompt coalescing "best
      effort" in terms that read as far more pessimistic than the measurement:
      at 0 ms designed spread it absorbed **10 of 35, more than at any wider
      spread**. The pairwise race is real; the aggregate claim was not.
- [x] `scripts/merge-pr.sh` read the repo slug with `([^/]+/[^/]+?)(\.git)?$`.
      ERE has no lazy quantifier — `+?` is "one or more, optionally", still
      greedy — so the slug came out `owner/repo.git` and **every merge 404'd**.
      Stripping `.git` in its own expression fixes it; the guard now rejects any
      slug without a `/` instead of accepting a non-empty string.
- [x] `tests/test_ops_dashboard.py`'s module docstring carried the same
      superseded 44% drop rate as `ops.py` — the sweep that fixed the docs and
      three rule files missed both. Neither should hold a second copy.
- [x] `rules/gate.md` stated the suite size as a hand-maintained count (281
      tests), which is the "number maintained by hand" smell the same rule set
      lists. It now says how to get the figure instead of carrying one.
- [x] Four rules were prose with no enforcement, all of them mechanically
      decidable: hooks registered in `.claude/settings.json`, `capture_env.sh`
      called with both arguments and without `|| true`, documents citing results
      that exist, and load-tested models being priced in `RATE_CARD`.
      `tests/test_repo_hygiene.py` now holds them, and the paragraphs describing
      them came out of the always-loaded rule files.
- [x] **`Authenticator` keeps its own reference to the principal store**, bound
      at construction (`service.py:162`). Nothing rebound the store, so it was
      latent until the admin surface reloaded entitlements — at which point
      assigning `service.principals` alone left authentication deciding from the
      old file while `entitlements()` and the ops page read the new one, and a
      credential added by a reload came back **401 unknown principal** from a
      gateway that had just been told about it. Confirmed by patching the reload
      to the naive form and watching the test fail. `reload_from_disk` swaps the
      dict inside the one shared object instead, so every holder of the
      reference sees the whole new set or the whole old one.

- [x] `test_a_leader_that_fails_does_not_strand_the_paraphrase` raced on a fixed
      `sleep(0.1)` before flipping the stub back to 200. The stub reads
      `status_code` at handler entry (`stub_backend.py:154`), *before*
      `first_chunk_delay`, so on a busy machine the leader reached it after the
      flip, succeeded, stored an answer, and the paraphrase came back `semantic`
      instead of `miss`. Passed alone and failed in the full suite. Found while
      running the gate for the admin surface; it now waits for `call_count` to
      move rather than for an interval.

- [x] `README.md:27` opened with **"281 tests"** while the suite was at 347 —
      the same hand-maintained count `rules/gate.md` was corrected for, missed by
      that sweep, in the most-read file in the repo. It now says the size is
      whatever `make test` reports, and `test_repo_hygiene.py` refuses any
      document that writes a suite size down.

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
   that passes, which this 8 GB card cannot supply. A re-run would also replace
   that campaign's six empty environment captures.
3. **Re-run `evals.family_similarity` against a cased embedding model.** The
   same-family and cross-family populations overlap at the bottom (0.7855 against
   0.7929) on `nomic-embed-text`; whether that is the corpus or the model is
   unanswered, and it takes ~40 s to find out.

**The operator surface is finished** and is no longer on this list. The plan at
`~/.claude/plans/steady-dancing-zebra.md` is complete in all four phases: the
coalescing campaign, the per-tenant drill-down at `/ops/t/{id}`, the admin
surface at `/admin`, and the MCP server over that same API. What each decided and
why is in [`docs/ops.md`](docs/ops.md), [`docs/admin.md`](docs/admin.md) and
[`docs/mcp.md`](docs/mcp.md) rather than repeated here.

Three things it left deliberately unbuilt, so they are not rediscovered as gaps:
**no rollback button** in the admin panel (the `.bak` files and git are a better
revert), **no replay of the decision log against a candidate policy** (the log
does not store prompts, deliberately), and **no audit log of who changed what** —
there is one operator credential and no operator identity, so attributing every
change to "the token holder" would read as accountability and provide none.
