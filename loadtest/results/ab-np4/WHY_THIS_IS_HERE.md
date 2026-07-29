# Why this directory is kept

An attempt to resolve the gateway's ~10 ms overhead, which the `ab/` run could
not see because a serialising backend buries it under queueing. The idea was
sound: raise `OLLAMA_NUM_PARALLEL` to 4 so the backend stops serialising, then
re-run the same matched A/B.

**The concurrency change worked. The measurement did not.**

Throughput rose from ~3 req/s to ~5 req/s, so the backend genuinely stopped
serialising. But the two arms came out like this:

| users | direct p50 / p95 / p99 (ms) | gateway p50 / p95 / p99 (ms) | req/s direct → gateway |
|---|---|---|---|
| 1 | 510 / 600 / 620 | 530 / 600 / 630 | 1.75 → 1.88 |
| 10 | 2100 / 2800 / **10000** | 2400 / 3200 / 3500 | 4.44 → 4.16 |
| 50 | 9000 / 13000 / 14000 | **8600 / 11000 / 12000** | 5.07 → **5.65** |

At 50 users the gateway is *faster than no gateway*, on every percentile, with
higher throughput. That is not a result. A proxy cannot make a backend generate
tokens faster, so the only thing this measures is that **the run-to-run
variance now exceeds the signal being looked for**. The direct arm's 10 s p99 at
10 users is the same story from the other side: a stall in one arm that the
other did not get.

Interleaving the arms bounds *drift*, which is what it was built for after the
first campaign-vs-campaign mistake. It does not bound *variance*, and at
`NUM_PARALLEL=4` this backend's variance is larger than 10 ms by two orders of
magnitude.

So the honest state is unchanged from `ab/`: **the gateway costs ~10 ms at
concurrency 1, and no measurement here resolves it above that.** Raising
parallelism moved the obstacle from queueing to noise rather than removing it.

What would actually work, none of it done:

- **Many short repetitions, paired.** One A/B pair per concurrency level is a
  sample size of one. Twenty alternating pairs and a paired statistical test on
  the differences would separate a 10 ms effect from this variance; a single
  pair never will.
- **A backend with no variance.** The test suite's stub answers in
  microseconds. Measured against it, the gateway's own cost is the whole signal.
  It would not tell you what the gateway costs *in production*, but it would
  tell you what the gateway costs, which is the question being asked.
- **Per-stage histograms instead of end-to-end.** `lcp_stage_duration_seconds`
  already breaks the request into auth, policy, cache, admission and upstream.
  Summing the non-upstream stages measures the overhead directly and never
  touches the backend's variance at all. This is the cheapest of the three and
  should have been the first attempt.

Do not quote these numbers as a gateway-versus-direct comparison. They are kept
as the evidence for why the question is still open.
