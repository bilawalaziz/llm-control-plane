# llm-control-plane

An OpenAI-compatible LLM gateway with JWT auth, pre-flight quota admission,
per-backend circuit breaking and an exact-match cache.

**The proxy is not the contribution — the measurement is.** LiteLLM and Portkey
already exist. What follows is a cost and latency study of what a control plane
in front of a saturated inference backend actually does to your tail latency,
with a working gateway attached so the numbers mean something.

Every number below was produced by a committed load test that you can re-run.
Read [Honesty of these numbers](#honesty-of-these-numbers) before quoting any of
them.

---

## Results

### What the gateway costs — matched A/B, full stack in the path

Direct and through-gateway, **interleaved at each concurrency level** rather than
run as two campaigns (see [Honesty](#honesty-of-these-numbers) for why that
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
[`loadtest/results/ab/`](loadtest/results/ab/).

### What the gateway itself costs — measured per stage

The A/B above resolves the gateway's overhead only at concurrency 1, because a
serialising backend buries 10 ms under seconds of queueing. **Raising
`OLLAMA_NUM_PARALLEL` to 4 did not fix that** — it replaced queueing with
variance. At 50 users the gateway came out *faster than no gateway* on every
percentile, which is not a result, it is the signature of noise exceeding the
signal. That run is kept with its own post-mortem in
[`loadtest/results/ab-np4/`](loadtest/results/ab-np4/).

The measurement that does work does not involve the backend at all. Every stage
is already instrumented, so the gateway's cost can be read directly from
`lcp_stage_duration_seconds` and the backend's variance never enters it:

| stage | mean | what it is |
|---|---|---|
| cache lookup | 2.452 ms | Redis GET, key derivation |
| admission | 1.593 ms | tiktoken estimate + atomic Redis check-and-reserve |
| auth | 0.171 ms | JWT signature verification |
| policy | 0.031 ms | entitlement and routing decision |
| **total** | **4.25 ms** | |
| *upstream, for scale* | *1223.6 ms* | |

Taken over 415 requests of the 512-prompt cache arm. **Mean, not p50** — the
histogram buckets are coarse at this scale and a percentile would be a
stretch of them.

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

### What the cache does — hit rate against workload repeat rate

**A cache hit rate on its own is not a result.** Feed any cache eight distinct
prompts and a few thousand requests and it will report ~99%, which says nothing
about the cache and everything about the corpus. So the workload's distinct-prompt
count is swept and the hit rate reported against it. 4 users, 90 s per arm,
cache flushed and gateway restarted between arms.

| distinct prompts | requests | hits | misses | hit rate | upstream calls | req/s | p50 | p95 |
|---|---|---|---|---|---|---|---|---|
| 8 | 24,233 | 24,217 | 16 | 99.9% | **16** | 270 | 11 ms | 16 ms |
| 64 | 16,767 | 16,689 | 78 | 99.5% | **78** | 186 | 10 ms | 15 ms |
| 512 | 415 | 126 | 289 | 30.4% | **289** | 4.6 | 950 ms | 1400 ms |

Modelled spend avoided: $0.191, $0.144, $0.0011 respectively. Modelled, never
billed — see [Honesty](#honesty-of-these-numbers).

**The hit-rate column is the least interesting one in the table.** It tracks the
repeat rate by construction. The column that says something about the system is
*upstream calls*: 16 requests reached a backend out of 24,233.

**The result is what that does to the shape of the system.** A hit is served from
Redis in ~11 ms; a miss waits on a serialising GPU for ~950 ms. So the same
gateway, same hardware, same concurrency, delivers **270 req/s or 4.6 req/s**
depending only on how often the traffic repeats — a 59× spread. The cache does
not make the backend faster. It removes requests from the queue, and on a
queue-bound backend that is the only lever that changes throughput at all.

#### Single-flight: measured against the defect it fixes

The first campaign found a **cache stampede** — 8 distinct prompts produced 16
upstream calls, 64 produced 78, where a perfect cache gives 8 and 64. Concurrent
callers missed the same key before the first response was stored, so all of them
went upstream for the same answer. One caller now takes a Redis lock and the rest
wait briefly for its result. `LCP_CACHE_SINGLE_FLIGHT` runs both arms:

| distinct prompts | single-flight | requests | hits | misses | coalesced | **upstream calls** |
|---|---|---|---|---|---|---|
| 8 | off | 76,666 | 76,648 | 18 | 0 | **18** |
| 8 | **on** | 79,582 | 79,567 | 15 | 6 | **9** |
| 64 | off | 63,780 | 63,699 | 81 | 0 | **81** |
| 64 | **on** | 67,317 | 67,238 | 79 | 14 | **65** |
| 512 | off | 576 | 218 | 358 | 0 | **358** |
| 512 | **on** | 584 | 231 | 353 | 1 | **352** |

**Every duplicate upstream call is gone.** The `+1` in each on-arm is the
campaign's own preflight probe, which is a real request on a different key — so
8 distinct prompts cost **8** upstream calls and 64 cost **64**, exactly the
floor. The miss column confirms it independently rather than by assertion:
`15 = 8 keys + 1 probe + 6 followers that missed before they waited`, and
`79 = 64 + 1 + 14`.

The 512-prompt arm barely moves (358 → 352) and should not. With 512 keys and
584 requests almost nothing repeats inside the window, so there is no stampede
to prevent. A fix that improved that arm would be measuring something other than
what it claims.

**The miss column does not fall, deliberately.** A follower's first `GET` is a
genuine miss before it decides to wait. Redefining "miss" so the number improved
would make the fix look better by moving the definition; the fix is reported
against upstream calls, which is what it actually changes.

**What it costs.** A coalesced follower gets nothing until the leader finishes,
so on a streaming request its time-to-first-token becomes the leader's *total*
latency rather than the leader's TTFT — `as_sse()` replays the whole answer as
one chunk. The bound is `LCP_CACHE_WAIT_SECONDS` (2s), after which a follower
gives up and calls upstream itself. The trade is against having queued behind
the leader anyway on a single-slot backend.

**Not built:** relaying the leader's chunks to followers live. It would require
publishing every chunk from inside the loop `upstream.py` exists to keep
unbuffered, and a follower mid-relay when the leader dies is already committed —
partial content and a 200, with no failover. That is the same asymmetry
`run_stream` documents, doubled.

> **Reading the raw CSVs:** locust's request count and `Requests/s` are exactly
> **double** the real figures in this table. The locustfile fires two events per
> request — one for total latency, one for TTFT — and locust counts both. The
> gateway's own Prometheus counters are authoritative and are what the table
> uses. Anyone quoting 539 req/s from `u8_stats.csv` would be off by 2×.

Reproduce with `./loadtest/run_cache.sh`. Raw scrapes and CSVs:
[`loadtest/results/cache/`](loadtest/results/cache/).

### Noisy neighbour: does one tenant's burst harm another?

Two tenants on distinct `tenant_id`s, one backend, cache off, auth on. The victim
is **open-loop** (fixed request rate regardless of latency); the neighbour is
closed-loop. That asymmetry is deliberate: a closed-loop victim issues fewer
requests exactly when it is being harmed, and the measured damage would come out
smaller than the real damage.

| arm | victim p95 | Δ vs baseline | victim requests | noisy admitted |
|---|---|---|---|---|
| victim alone | **956 ms** | — | 121 | 0 |
| victim + noisy | **6314 ms** | **+5358 ms** | 41 | 355 |

**Latency isolation does not hold, and it cannot.** A neighbour's burst costs the
victim **6.6× its p95**. The only isolation mechanism this gateway has is the
monthly spend ceiling, and a spend ceiling does not bound instantaneous
concurrency — nothing stops an in-budget tenant filling a single-slot backend's
queue. This is a property of the architecture, not a tuning problem.

**And that number is a lower bound.** The victim's completed requests fell from
121 to 41. Even open-loop, it could not sustain its 2 s pacing at 6 s latency, so
it lost **66% of its throughput** on top of the latency — and the p95 is measured
over the requests it did manage.

#### Budget isolation, unlike latency isolation, does work

Third arm: same load, but the noisy tenant's quota is sized to exhaust part-way
through. Split at its first quota denial, because averaging the two regimes
produces a number that looks like partial isolation and is an artefact of where
the boundary fell:

| period | victim requests | victim p50 | victim p95 | noisy admitted |
|---|---|---|---|---|
| before exhaustion | 16 | 6184 ms | 6433 ms | 152 |
| **after exhaustion** | 54 | **527 ms** | **1767 ms** | 8 |

**The victim recovers.** p50 returns to 527 ms against a 629 ms solo baseline,
and it completes 54 requests in the recovered period against 16 in the degraded
one. Pre-flight admission control does exactly what it claims: one tenant cannot
spend past its ceiling, and the neighbour gets its backend back.

**But a spend cap is not a rate cap.** After exhaustion the noisy tenant kept
sending — and kept being refused — at roughly 600 req/s. Across that arm
**73,621 requests reached the admission stage and 247 reached a backend**. The
victim's p95 recovered to 1767 ms, not to its 956 ms baseline, because refusing a
request is cheap but not free: it still costs a connection, a JWT verification
and a quota round trip on a single-worker gateway. Admission's own mean cost rose
from 2.00 ms to 3.37 ms under that storm.

#### The audit log dropped rows, and said so

That rejection storm exceeded what the decision-log writer could persist:
**`lcp_decision_log_write_failures_total` = 17,982** for that arm. The queue is
bounded and drops rather than blocking the request path, which is the intended
trade — but it means **the third arm's per-tenant figures are drawn from an
incomplete sample** and should be read as indicative. The counter is why that is
knowable at all; `db.py` calls a silently lossy audit log worse than one that
admits it lost rows, and this is the case it was written for.

#### The fix, and the same measurement again

A **per-tenant in-flight concurrency cap** — a Redis INCR/DECR behind a
registered Lua script, following `quota.py`, acquired after admission and before
dispatch, released on every terminal path. The cap is a per-principal
entitlement beside `monthly_usd_quota`. Fourth arm, same load as the second,
noisy tenant capped at 2 in flight:

| arm | victim p95 | victim requests completed |
|---|---|---|
| victim alone | 945 ms | 120 |
| victim + noisy | 6326 ms | 42 |
| **victim + noisy, cap on** | **~1000 ms** | **118 of 120** |

**Latency isolation now holds.** The victim's p95 lands within ~55 ms of its
solo baseline and it completes 118 of the 120 requests it offered, against 42
without the cap. The neighbour is not starved either — it was admitted ~199
requests across the arm, which is what a ceiling of 2 in-flight against ~860 ms
generations allows.

**Read the arm's numbers from locust, not from the decision log.** A working cap
turns a burst into a *rejection storm* — 103,464 attempts from the noisy tenant
in 120 s — and that is precisely the load the decision-log writer sheds: it
dropped **46,010 of 104,176 rows (44%)** for this arm, capturing 10 of the
victim's 118 requests. Percentiles over that sample are meaningless, so
`summarize_noisy.py` now checks the drop counter and refuses to let the table be
read without the warning. The gateway's own stage counters corroborate locust:
104,176 requests reached auth, 322 reached a backend.

**Refusing is still not free.** Admission's mean cost rose from 2.00 ms to
3.69 ms under the storm, and a refused request still costs a connection, a JWT
verification and a Redis round trip. A cap bounds the *backend* queue, which is
what the neighbour feels; it does not make the gateway immune to being shouted
at. Bounding that too is a request-rate limit, which is a third instrument and
is not built.

Reproduce with `./loadtest/run_noisy.sh`. Per-tenant percentiles come from the
decision log rather than Prometheus — only `USD_SPEND` carries a tenant label —
and are exact rather than bucket-interpolated. Raw output:
[`loadtest/results/noisy/`](loadtest/results/noisy/).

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

Raw locust output and CSVs: [`loadtest/results/direct/`](loadtest/results/direct/).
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

## Honesty of these numbers

- **Hardware is laptop-class and shared.** One RTX 4060 Laptop GPU, 8188 MiB
  total, of which a resident dictation application permanently holds ~2174 MiB.
  Roughly 6.0 GB was actually available to Ollama. These are not production
  numbers and no capacity claim should be derived from them.
- **Models are warmed before every measurement.** A cold call loads weights from
  disk into VRAM. Measured on this host: `phi3:mini` 29.8 s cold vs 0.68 s warm;
  `mistral:latest` 42.6 s cold vs 0.81 s warm; `llama3.2:1b` has been seen as
  high as 54.5 s cold vs ~0.6 s warm. Reporting a cold start as a latency figure
  would make the whole table meaningless, so `warm_models()` runs on locust's
  `test_start` event and prints the cold and warm timings into the committed
  stdout for each run.
- **`OLLAMA_NUM_PARALLEL` was not tuned.** The host Ollama runs as a systemd
  service and this machine has no passwordless sudo, so the setting could not be
  changed. Every run here is at the default `-np 1`. The serialisation you see
  is the environment, not a choice made to flatter a curve — and it was not
  quietly tuned between runs either.
- **Only one model stays resident at a time.** Verified directly: after calling
  `llama3.2:1b` and then `phi3:mini`, `/api/ps` reports only `phi3:mini`. With
  ~6 GB usable and a 4.6 GB `mistral`, the host evicts rather than co-resides.
  This has a large consequence for multi-backend routing, documented in the
  routing section.
- **Sample counts are small at high concurrency.** The p99 at 50 users rests on
  ~3 samples out of 269. Treat p99 there as indicative; p50 and p95 are solid.
- **Cost is modelled, never billed.** These are local models, so real spend is
  zero. The USD figures come from a published third-party rate card recorded in
  one config file with its source and retrieval date. Any table containing them
  says so in its caption.

---

## Reproducing

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e '.[dev]'
docker compose up -d              # postgres on 5433, redis on 6380
./loadtest/run_direct.sh          # step 1 baseline, no gateway
```

The load tests talk to host Ollama on `http://localhost:11434`. There is a
second Ollama on 11435 belonging to another project; do not point this at it.

---

## Status

**Minimum credible: complete.** 55 tests, ruff clean.

- [x] Step 1 — committed baseline load test, no gateway in the path
- [x] Step 2 — streaming gateway + Postgres decision log
- [x] Step 3 — JWT auth and principals
- [x] Step 4 — pre-flight admission control
- [x] Step 5 — three backends and routing
- [x] Step 6 — per-backend circuit breaker
- [x] Step 7 — exact-match cache
- [x] Step 12 — noisy-neighbour isolation experiment

Not done, and deliberately not claimed:

- **A coalesced follower's TTFT is the leader's total latency**, not the leader's
  TTFT. Live chunk relay to followers is not built; see the cache section.
- **Shed-to-cheaper under load is not built.** It needs a measured quality delta
  first, and without one it should not ship.
- **No declarative policy engine, no ops dashboard, no semantic cache, no
  noisy-neighbour experiment.** Steps 8–12.
- **Proxy overhead is resolved per stage, not end to end.** The load test cannot
  see 4 ms through a backend with seconds of variance; two campaigns tried. The
  stage histograms answer it directly — see above.
- **No per-tenant concurrency cap.** Measured: a neighbour's burst costs the
  victim 6.6× its p95. Budget isolation works, latency isolation does not. See
  the noisy-neighbour section for the number and the fix.
