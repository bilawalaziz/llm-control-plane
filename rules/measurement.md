# Measurement rules — this is the part that is graded

**A change to the request path is not finished until it has been measured**, and
the measurement goes in the README next to the claim it supports. Warming models
first is `make warm`.

- **Check the workload can produce the effect before running the campaign**, with
  a script you commit. Without a within-family similarity check on the paraphrase
  corpus, zero semantic hits would have been indistinguishable from a workload
  that could never hit. `evals/family_similarity.py` is that check, it writes its
  raw output, and [semantic](../docs/semantic.md) reports what it found —
  including the *cross*-family population, because "N of pairs clear 0.90" means
  nothing until you know unrelated pairs do not. For weeks this existed only as
  figures quoted here with no script behind them. **Unverifiable is unusable**,
  whether or not it later reproduces.
- **Every arm that exists to observe a refusal must assert the refusal
  happened.** The A3 quota arm ran clean for two campaigns while testing nothing:
  the tenant was never refused, and the isolation table was empty while every
  other table looked normal ([isolation](../docs/isolation.md)). The same defect
  recurred in the semantic arms, reported clean because "misses > 0". **An arm
  cannot detect its own misconfiguration** — `run_coalesce.sh` is the shape to
  copy, asserting its own request count against what the wave design predicts.
- **Counters are a report, not ground truth.** Store counters are incremented
  after the write awaits; when those awaits do not survive, Redis has the data and
  the counter does not. Count keys directly from Redis, from outside the process.
  That is what caught the lost cache writes.
- **Check `lcp_decision_log_write_failures_total` per arm.** Under a rejection
  storm the writer sheds most of its rows; the figure and the arm it came from are
  in [ops](../docs/ops.md). Reading the log at face value there reports a recovery
  as partial. Use locust's client-side view for any arm with heavy rejections.
- **Instrument before you campaign.** Gateway overhead took three campaigns and
  was finally answered by `lcp_stage_duration_seconds`, which never touches the
  backend's variance. Two of those chased a 4 ms signal through a backend with
  seconds of noise. Reach for the stage histograms first.
- **Cost is modelled, never billed.** These are local models; real spend is zero.
  Rates live in `cost.py` and every published figure says "modelled" next to it. A
  fabricated cost presented as measured would sink the whole artifact.
- **The locustfile in the cache campaign fires two events per request** (total
  latency and TTFT), so locust's own request count and req/s are exactly **2×** the
  real figures. The gateway's Prometheus counters are authoritative.
- **A new campaign writes to a new directory.** Re-running an *existing* arm may
  overwrite it; a different campaign may not share its directory.
- **Quote a number by reading it, never by recall**, including when restating one
  that already exists in another file. Anything published names the raw file it
  came from.

**What is checked rather than trusted** is in `tests/test_repo_hygiene.py`: that
no document cites a results path missing from the tree, that every load-tested
model is priced in `RATE_CARD`, that environment captures hold machine state
rather than a usage message, and that nothing in this directory quotes a figure
without naming its source. Each replaced a paragraph that used to be here, and
the defect each one prevents is written in its docstring — read once, when it
fires, instead of every session.
