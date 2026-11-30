# What the gateway costs

Proxy overhead, measured two ways — end to end against no gateway at all, and per stage from the gateway's own histograms. The second exists because the first cannot resolve milliseconds through a backend with seconds of variance.

Part of the [llm-control-plane](../README.md) measurement write-up.

---

### What the gateway costs — matched A/B, full stack in the path

Direct and through-gateway, **interleaved at each concurrency level** rather than
run as two campaigns (see [Honesty](../README.md#honesty-of-these-numbers) for why that
matters). `llama3.2:1b`, `max_tokens=64`, streaming, closed loop, zero think
time, model warmed. **Zero failures in either arm.** The gateway path includes
JWT verification, policy evaluation, tiktoken estimation, an atomic Redis
check-and-reserve, routing across three configured backends, and one Postgres
decision-log row per request.

**Total latency, p50 / p95 / p99 (ms)**

| users | direct | gateway | added at p50 |
|---|---|---|---|
| 1 | 670 / 750 / 770 | 680 / 760 / 790 | **+10 ms** |
| 10 | 3300 / 3600 / 3800 | 3300 / 3700 / 3800 | 0 |
| 50 | 17000 / 17000 / 18000 | 17000 / 17000 / 18000 | 0 |

**Time to first token, p50 / p95 / p99 (ms)**

| users | direct | gateway |
|---|---|---|
| 1 | 360 / 400 / 420 | 360 / 410 / 420 |
| 10 | 3000 / 3300 / 3400 | 3000 / 3300 / 3400 |
| 50 | 16000 / 17000 / 17000 | 16000 / 17000 / 17000 |

**Throughput (req/s):** 1.49 → 1.47 at one user, 3.00 → 2.95 at ten,
2.98 → 2.96 at fifty.

#### Read this before quoting the zeros

**The gateway costs about 10 ms per request, and that is only visible at
concurrency 1.** At 10 and 50 users the two arms are indistinguishable — and the
honest reading is *not* "the gateway is free at load". It is that **the
measurement cannot see 10 ms once queueing dominates.** Ollama serialises
generation; at 50 users a request spends ~17 seconds mostly waiting for a turn,
so a millisecond-scale proxy cost is three orders of magnitude below the noise.
Reporting "no overhead under load" from this data would be reporting the
limitations of the instrument as a property of the system.

The number that would change this is a backend that does not serialise. Against
one, the 10 ms would stay 10 ms while the backend latency fell, and the ratio
would matter. That measurement has not been taken here.

**Throughput is ~1% lower through the gateway** at every level. That is the
right direction and the right magnitude for a proxy doing real work per request,
and it is small enough to be within run-to-run drift on this host — it should not
be quoted as a precise figure.

Raw locust output, CSVs and captured machine state:
[`loadtest/results/ab/`](../loadtest/results/ab/).

### What the gateway itself costs — measured per stage

The A/B above resolves the gateway's overhead only at concurrency 1, because a
serialising backend buries 10 ms under seconds of queueing. **Raising
`OLLAMA_NUM_PARALLEL` to 4 did not fix that** — it replaced queueing with
variance. At 50 users the gateway came out *faster than no gateway* on every
percentile, which is not a result, it is the signature of noise exceeding the
signal. That run is kept with its own post-mortem in
[`loadtest/results/ab-np4/`](../loadtest/results/ab-np4/).

The measurement that does work does not involve the backend at all. Every stage
is already instrumented, so the gateway's cost can be read directly from
`lcp_stage_duration_seconds` and the backend's variance never enters it:

| stage | mean | what it is |
|---|---|---|
| cache lookup | 2.452 ms | Redis GET, key derivation |
| admission | 1.593 ms | tiktoken estimate + atomic Redis check-and-reserve |
| auth | 0.171 ms | JWT signature verification |
| policy | 0.031 ms | allow-list check and routing decision, before the YAML engine existed |
| **total** | **4.25 ms** | |
| *upstream, for scale* | *1223.6 ms* | |

Taken over 415 requests of the 512-prompt cache arm. **Mean, not p50** — the
histogram buckets are coarse at this scale and a percentile would be a
stretch of them.

**The policy row predates the YAML policy engine.** The scrape
([`u512.metrics.txt`](../loadtest/results/cache/u512.metrics.txt)) was taken on
2026-07-29 and the engine was added on 2026-07-31, so the row is not the cost of
evaluating rules. For that, see the sweep in [policy](policy.md).

Two things follow that the end-to-end number could not tell you:

- **The cache lookup is the most expensive thing the gateway does**, and it runs
  on every request including the ones that miss. With the cache disabled the
  overhead is closer to 1.8 ms. That is a real trade, not a free feature.
- **~4.25 ms of the ~10 ms seen end-to-end at concurrency 1 is in instrumented
  stages.** The remainder is ASGI framing, HTTP hop and response assembly, which
  these timers do not cover. Both numbers are honest; they measure different
  boundaries, and neither is "the" overhead on its own.

**This should have been the first attempt rather than the third.** Two load-test
campaigns went into trying to see 4 ms through a backend with seconds of
variance, when the instrumentation to measure it directly was already in the
request path.

### Earlier baseline: backend direct, no gateway in the path

> Kept for the record. These were taken before routing, failover, breaking and
> the cache existed, against a single-backend path. They are superseded by the
> A/B above, which measures the current system.

`llama3.2:1b` on host Ollama 0.32.1, `max_tokens=64`, `temperature=0`,
streaming, closed loop with zero think time. Model warmed before measurement.

**Total latency** (request start → last token)

| concurrent users | requests | failures | p50 (ms) | p95 (ms) | p99 (ms) | throughput (req/s) |
|---|---|---|---|---|---|---|
| 1 | 103 | 0 | 1700 | 2000 | 2200 | 0.58 |
| 10 | 140 | 0 | 13000 | 15000 | 16000 | 0.73 |
| 50 | 269 | 0 | 67000 | 69000 | 70000 | 0.74 |

**Time to first token** (request start → first content token)

| concurrent users | requests | failures | p50 (ms) | p95 (ms) | p99 (ms) | throughput (req/s) |
|---|---|---|---|---|---|---|
| 1 | 103 | 0 | 360 | 510 | 550 | 0.58 |
| 10 | 140 | 0 | 12000 | 14000 | 14000 | 0.73 |
| 50 | 269 | 0 | 65000 | 68000 | 68000 | 0.74 |

Raw locust output and CSVs: [`loadtest/results/direct/`](../loadtest/results/direct/).
Reproduce with `./loadtest/run_direct.sh`.

### What the baseline actually shows

**Throughput is flat at ~0.74 req/s from 10 users upward. Latency is the only
thing that moves.** Going from 1 to 50 concurrent users bought 1.28× the
throughput and cost 39× the p50 latency.

This host runs `llama-server` with `-np 1` (`OLLAMA_NUM_PARALLEL=1`), so the
backend serves one request at a time and everything else queues. The measurement
is a near-perfect closed-loop queue — Little's Law holds to within 2% at every
level:

| users | throughput λ (req/s) | mean latency W (s) | λ·W | actual users |
|---|---|---|---|---|
| 1 | 0.58 | 1.72 | 1.00 | 1 |
| 10 | 0.73 | 13.11 | 9.57 | 10 |
| 50 | 0.74 | 61.39 | 45.4 | 50 |

The consequence for the control plane is the point of the whole exercise:
**when the backend is a single-slot queue, admission control is the only lever
that exists.** Retrying is actively harmful — a retry does not find spare
capacity, it adds another item to the queue that everyone else now waits behind.
Load shedding and per-tenant quota enforcement are not niceties here; they are
the difference between a bounded p99 and an unbounded one. That is why quota is
checked *before* the upstream call and why the breaker exists.

Note also that at 10 and 50 users, TTFT converges on total latency (12s of a 13s
request, 65s of a 67s request). Under saturation TTFT stops measuring the model
and starts measuring the queue. TTFT is only a model property at low
concurrency; above that it is a scheduling property.

---

