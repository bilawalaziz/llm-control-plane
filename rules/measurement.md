# Measurement rules — this is the part that is graded

**A change to the request path is not finished until it has been measured**, and
the measurement goes in the README next to the claim it supports. This is the
standing consequence of what the repo claims to be; see `CLAUDE.md`.

Warming models before an arm is an account-wide rule — here it is `make warm`.

- **Check the workload can produce the effect before running the campaign**, with
  a script you commit. Without a within-family similarity check on the paraphrase
  corpus, zero semantic hits would have been indistinguishable from a workload
  that could never hit. `evals/family_similarity.py` is that check and it writes
  its raw output; [semantic](../docs/semantic.md) reports what it found. It also
  measures the *cross*-family population, because "N% of pairs clear 0.90" means
  nothing until you know unrelated pairs do not.
  For weeks this check existed only as figures quoted in these rules with no
  script behind them. Re-running it reproduced them to within a rounding — which
  was luck. **Unverifiable is unusable**, whether or not it turns out to be true.
- **Every arm that exists to observe a refusal must assert the refusal
  happened.** The A3 quota arm ran clean for two campaigns while testing nothing:
  the tenant settled at 91% of its ceiling, was never refused, and the isolation
  table was empty while every other table looked normal. **An arm cannot detect
  its own misconfiguration.** The same defect recurred in the semantic arms —
  three ran 110 lookups each, hit nothing, and were reported clean because
  "misses > 0".
- **Counters are a report, not ground truth.** Store counters are incremented
  after the write awaits; when those awaits do not survive, Redis has the data
  and the counter does not. Count keys directly from Redis, from outside the
  process. That is what caught the lost cache writes and it is the same method
  that should catch the next one.
- **Check `lcp_decision_log_write_failures_total` per arm.** Under a rejection
  storm the writer sheds rows — 121,880 of 186,382 (65%) in the in-flight-capped
  arm, 66% in the quota one. Reading the log at face value there would report a
  recovery as partial. Use locust's
  client-side view for any arm with heavy rejections.
- **Instrument before you campaign.** Gateway overhead took three campaigns and
  was finally answered by `lcp_stage_duration_seconds`, which never touches the
  backend's variance. Two of those chased a 4 ms signal through a backend with
  seconds of noise. Reach for the stage histograms first.
- **Cost is modelled, never billed.** These are local models; real spend is zero.
  Rates live in `cost.py` and every published figure says "modelled" next to it.
  A fabricated cost presented as measured would sink the whole artifact.
- **A test asserting a cost must use a model that is in the rate card**, and
  should assert the fixture is priced. `test_a_hit_records_zero_spend` passed for
  the entire life of a defect because `stub-model` has no `RATE_CARD` entry and
  costs zero however the code behaves. When an assertion expects zero, check
  whether zero is also what a broken-but-different system would produce.
- **The locustfile in the cache campaign fires two events per request** (total
  latency and TTFT), so locust's own request count and req/s are exactly **2×**
  the real figures. The gateway's Prometheus counters are authoritative.
- **A new campaign writes to a new directory.** The single-flight run reused
  `loadtest/results/cache/` under different arm names, and git recorded the
  earlier campaign's raw files as deleted — leaving two published tables pointing
  a reader at output no longer in the tree. Re-running an *existing* arm may
  overwrite it; a different campaign may not share its directory.
- **Quote a number by reading it, never by recall** — including when restating
  one that already exists in another file. The account-wide rule explains why.
  Anything you publish must name the raw file it came from.
