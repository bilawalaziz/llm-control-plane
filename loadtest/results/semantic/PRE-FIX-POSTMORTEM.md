# The two campaigns that measured nothing

The first two semantic-cache campaigns (2026-07-31, before commit `46fc3bb`)
reported **zero semantic hits in every arm**. Both are recorded here because the
result was not "the feature is weak" — it was "the feature never ran", and the
tables looked entirely normal while that was true.

**The raw CSVs and metrics scrapes in this directory are from the post-fix run**;
re-running the campaign overwrote them. The numbers below are what those runs
printed, kept because the reasoning matters more than the bytes.

## What the arms reported

Campaign 2, 45 s per arm, 4 users, 8 families × 5 wordings:

| threshold | requests | exact hits | semantic hits | upstream calls |
|---|---|---|---|---|
| off (control) | 525 | 415 | 0 | 107 |
| 0.90 | 407 | 297 | **0** | 106 |
| 0.93 | 393 | 280 | **0** | 106 |
| 0.95 | 376 | 264 | **0** | 107 |

Every semantic arm paid ~32 ms per request for an embedding and returned nothing.
The stage histograms confirmed the lookup ran: 110–113 semantic lookups per arm,
all misses.

## Why the counters did not show it

`lcp_cache_events_total{event="store"}` read **1**. Redis held **39 answer keys**.
Those two cannot both be right, and the keys were right.

The store counter is incremented *after* `await redis.set(...)`. The cache write
was awaited inside the streaming generator's `finally`, which runs as the request
scope is torn down. The SET was issued and applied; the coroutine never resumed.
So:

* the exact-match cache filled up normally and looked healthy,
* the counter after the await almost never ran,
* **`index.add`, the statement after that, ran once in roughly 450 opportunities.**

Ground truth, counted from outside the process:

```
0.90 arm:  cache_keys=39   semantic_partitions=0   semantic_vectors=
0.93 arm:  cache_keys=40   semantic_partitions=0   semantic_vectors=
0.95 arm:  cache_keys=40   semantic_partitions=0   semantic_vectors=
```

After the fix, the same arms:

```
0.90 arm:  cache_keys=14   semantic_partitions=1   semantic_vectors=14
0.93 arm:  cache_keys=15   semantic_partitions=1   semantic_vectors=15
0.95 arm:  cache_keys=18   semantic_partitions=1   semantic_vectors=18
```

The answer-key count falling from 39 to 14 *is* the feature: 40 distinct prompts
collapsing onto 14 generated answers.

## What the sanity check said at the time

`clean`, for all three broken arms.

It checked whether the semantic stage had run at all, and it had — 110 misses per
arm is not zero. An arm that executes its stage, achieves nothing, and reports
clean is the same failure as the A3 quota arm that ran for two campaigns while
testing nothing. The check now fails an arm that recorded zero semantic hits or
indexed no vectors, and every arm records Redis key counts alongside the
counters.

## The lesson worth keeping

**A counter incremented after an await is a report, not evidence.** Where the
await may not survive — anything in a streaming teardown — the only trustworthy
measurement is taken from outside the process. Two campaigns and roughly twenty
minutes of GPU time went into measuring a feature that was never running, and
nothing in the gateway's own output said so.
