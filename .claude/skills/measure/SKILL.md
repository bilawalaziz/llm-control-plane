---
name: measure
description: Use when adding, changing or reviewing anything in the gateway's request path, or when a result looks clean and needs to be trusted. Covers proving a measurement is real rather than an artefact — verifying an arm can detect its own misconfiguration, reading effects from outside the process instead of from counters, and checking that a test is not vacuous.
---

# Measuring so the number can be trusted

This repository's contribution is the measurement. A change to the request path
is not finished until it has been measured, and the measurement goes in the
README next to the claim it supports.

The recurring failure here is not a wrong number. It is a **clean-looking number
produced by something that was not measuring anything**. Every instance below was
found by running rather than reading.

## 1. Can the thing you are measuring detect its own failure?

An arm that exists to observe a refusal must fail when no refusal happens.

- The A3 quota arm ran clean across two campaigns while testing nothing: the
  tenant settled at 91% of its ceiling, was never refused, and its isolation
  table was empty while every other table looked normal.
- Three semantic arms each ran 110 lookups, paid ~32 ms per request, hit nothing,
  and were reported clean because "misses > 0".

**Apply it:** before trusting a green result, ask what this arm would look like
if it were misconfigured. If the answer is "the same", the arm proves nothing.

## 2. Is the assertion true for a reason unrelated to the property?

- `test_a_hit_records_zero_spend` asserted `usd_cost == 0.0` and passed for the
  entire life of a defect that billed cache hits **$2.53e-6**. It used
  `stub-model`, which has no `RATE_CARD` entry, so `usd_cost` returns 0.0
  whatever the code does. The test was asserting that an unpriced model is free.

**Apply it:** when an assertion expects zero, ask whether zero is also what a
broken-but-different system produces. Any test asserting a cost must use a model
that is in the rate card, and should assert the fixture is priced so it cannot go
vacuous again.

## 3. Prove the test fails on the broken code

Disable the fix and re-run. If nothing goes red, the test is not pinning what you
think.

Two tests here **pass on the broken code** and say so in their docstrings —
`test_a_streaming_answer_reaches_the_index` and
`test_a_client_that_hangs_up_still_gives_its_slot_back`. They pin properties that
hold by accident of ordering, which is worth doing only when the accident is
named.

## 4. Read the effect from outside the process

Counters are a report, not ground truth. They are incremented after the write
awaits; when those awaits do not survive, Redis has the data and the counter does
not.

- `cache.put` issued its Redis SET and was cancelled on resumption. The exact
  cache looked perfectly healthy — 40 keys for 40 prompts — while `index.add`,
  the next statement, ran **once in ~450 opportunities**. The store counter read
  1 against 40 keys. Two full campaigns measured zero semantic hits.

**Apply it:** count keys in Redis on your own connection, query Postgres
directly, watch the upstream's own call count. Do not ask the system under test
whether it worked.

## 5. Check the workload can produce the effect at all

Without a within-family similarity check on the paraphrase corpus, zero semantic
hits would have been indistinguishable from a workload that could never hit.
`evals/family_similarity.py` is that check; it scores the same-family *and*
cross-family populations, because a same-family rate means nothing until you know
where unrelated pairs land.

That check carries its own lesson. For weeks it existed only as figures quoted in
the rules with **no committed script** behind them. Re-running it reproduced
those figures to within a rounding — which was luck, and would have been
indistinguishable from a fabrication if it had not been. **A pre-flight check
nobody can reproduce is one nobody can confirm you ran.** Commit the script with
the campaign.

## 6. Say what the measurement does not cover

- The semantic campaign contains **no near misses**, so it measures the benefit
  and none of the risk.
- The A/B campaign cannot see 10 ms once queueing dominates; reporting "no
  overhead under load" from it would report the instrument's limits as a property
  of the system.
- Cost is **modelled, never billed** — these are local models and real spend is
  zero.

State the gap next to the number. A figure whose limits are stated is usable; one
whose limits a reader has to discover is not.

## When a probe disagrees with the code

Suspect the probe first. Two measurements here looked like feature failures and
were both harness bugs: the stub keys embedding vectors by the **rendered,
lower-cased** prompt (`"user: …"`), and the similarity header is
`x-lcp-cache-similarity`. Check what the code actually reads and writes before
concluding the feature is broken.
