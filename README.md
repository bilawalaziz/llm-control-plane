# llm-control-plane

An OpenAI-compatible LLM gateway: JWT auth with server-side entitlements, a
declarative policy engine, pre-flight spend admission, per-tenant rate and
concurrency limits, routing with circuit breaking across local Ollama backends,
and a response cache that matches exactly or semantically.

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

### Semantic cache: what it buys, what it costs, and what it can get wrong

The exact-match cache asks whether anyone sent *this request* before. The
semantic cache asks whether anyone sent a request that **means** the same thing.
That makes it the only layer in this gateway that can return a **wrong answer**,
so the threshold was measured against labelled data before the cache was built —
[`evals/README.md`](evals/README.md) — on the same principle that put the load
test before the routing logic.

#### The threshold is not a tuning knob, it is a risk setting

80 labelled pairs: 40 paraphrases where a hit is correct, 40 near misses where a
hit is a wrong answer served with a 200 and nothing to say so. The near misses
are deliberately adversarial — entity flips, negation, reversed direction,
swapped units — because those are the pairs embeddings place closest together.

| threshold | paraphrases served | near misses served (**wrong answers**) |
|---|---|---|
| 0.90 | 90.0% | 37.5% |
| 0.93 | 65.0% | 12.5% |
| **0.95** (default) | **37.5%** | **5.0%** |
| 0.99 | 0.0% | 5.0% |
| 0.995 | 0.0% | 0.0% |

**There is no threshold on that set that is both useful and safe.** Paraphrases
span 0.760–0.990 and near misses 0.771–0.993 — the populations overlap almost
entirely. The lowest threshold with zero false hits serves no paraphrases at all.
The two pairs that survive every useful threshold are *permutations of identical
tokens* — "Convert 32 °C to °F" against "Convert 32 °F to °C" at 0.9932, "100 USD
to EUR" against "100 EUR to USD" at 0.9904. No bag-of-words guard catches those
(the multisets are equal) and no higher threshold does either. **A cache in front
of a unit-conversion or currency workload is unsafe at any setting.**

That is why the layer is off by default, why a semantic hit is marked
`x-lcp-cache: semantic` with its similarity on the response rather than passed
off as an ordinary hit, and why the decision log gained `cache_kind` and
`similarity` columns.

#### What it does to real traffic

Eight questions, five wordings each — 40 distinct cache keys for 8 information
needs. 4 users, 45 s per arm, fresh gateway and flushed state per arm,
`llama3.2:1b`, embeddings from `nomic-embed-text` on the same GPU.

| threshold | requests served | exact hits | semantic hits | **distinct answers generated** | modelled USD avoided |
|---|---|---|---|---|---|
| off (control) | 461 | 334 | 0 | **33** | $0.0033 |
| 0.90 | 1018 | 351 | 555 | **14** | $0.0088 |
| 0.93 | 896 | 322 | 463 | **15** | $0.0078 |
| 0.95 | 552 | 214 | 221 | **18** | $0.0043 |

**Read the "distinct answers" column, not the request count.** The backend
generated 33 different answers in the control and 14 at 0.90 — the paraphrases
collapsed onto each other, which is precisely what the feature is for.

**Total upstream calls barely moved** (121 → 111), and that is not a
disappointment, it is the closed loop showing through: every arm has four users
with zero think time, so faster responses immediately become *more* requests
rather than less backend work. The arm served 2.2× the traffic from the same
backend effort. On an open-loop workload the same effect appears as fewer calls
instead; measuring it as "upstream calls saved" here would have understated it,
which is why the raw key count from Redis is the column that means something.

#### What it costs, and this is the headline

| threshold | auth | policy | cache | **semantic** | of which embedding | admission | gateway total |
|---|---|---|---|---|---|---|---|
| off (control) | 0.064 | 0.013 | 0.348 | **0.000** | 0.000 | 1.015 | **1.44 ms** |
| 0.90 | 0.074 | 0.014 | 0.315 | **18.810** | 18.095 | 1.046 | **20.26 ms** |
| 0.93 | 0.074 | 0.014 | 0.316 | **19.108** | 18.369 | 1.122 | **20.63 ms** |
| 0.95 | 0.074 | 0.014 | 0.329 | **18.908** | 18.185 | 1.080 | **20.41 ms** |

Milliseconds, mean, per stage. **The semantic layer makes the gateway roughly
14× more expensive per request** — 1.44 ms to 20.4 ms — and ~95% of that is one
embedding round trip. It is paid on **every exact miss**, including the ones that
go on to miss semantically too, so it is charged to the requests it fails to help
as well as the ones it serves.

That trade is only worth it when the backend is slow relative to 18 ms, which
here it is by two orders of magnitude (a miss is ~1 s on a serialising GPU). In
front of a fast backend the arithmetic inverts. The embedding model also costs
**567 MiB of a ~6.0 GB budget** — it competes for the card with the models it is
avoiding calls to.

**Concurrent identical prompts used to pay for that round trip once each.** The
gateway embeds *before* it takes the cache's single-flight lock, so the lock
coalesced the upstream generation and did nothing about the embedding: measured
through a live gateway, 8 concurrent identical misses produced **one generation
and eight embedding round trips**. Since the embedding is ~95% of the layer's
cost, the duplicates were most of the bill — and they arrive together exactly
when the backend is busiest. `EmbeddingClient` now runs one call per prepared
text at a time and the same measurement gives **one generation and one
embedding**; `lcp_embedding_coalesced_total` counts the calls that joined
another. **The table above is unchanged and was not re-run:** it is a
single-user-per-prompt workload, so it never paid this cost and cannot show its
removal. In-process, like the router's latency window — coalescing through Redis
would need a round trip to save a round trip.

#### Honesty about this workload

**It contains no near misses.** Every prompt family is genuinely equivalent, so
this campaign measures the *benefit* and none of the *risk*; the 5% false-hit
rate at the default threshold comes from the labelled set, not from here. A
campaign that mixed them would be measuring two things at once and reporting
neither well.

#### Two defects this found, both invisible from the outside

**The embedding backend could not tell prompts apart.** `nomic-embed-text` served
as GGUF through Ollama 0.23.2 does not apply the uncased-BERT lowercasing the
model expects, so **every capitalised token collapses to the same id**:
`cos("Cat","Dog") = cos("Microsoft","Zanzibar") = 1.000000`, byte-identical
vectors. "What is the capital of Austria?" and "…Australia?" were literally the
same string by the time the model saw them, and **no threshold can separate
identical vectors.** Lower-casing fixes it (1.000000 → 0.779). A startup canary
now probes exactly that pair and the gateway **refuses to arm the semantic cache
if it fails** — every other dependency here fails towards less service, this one
fails towards confident wrong answers, so it fails closed.

**The index was never written.** The first two campaigns reported *zero* semantic
hits across all six arms. The gateway's own counters looked plausible; counting
keys in Redis from outside the process did not — `cache_keys=39,
semantic_partitions=0`. The cache store was awaited inside the streaming
generator's `finally`, which runs during request teardown: `cache.put` issued its
Redis SET and went no further, so the exact cache filled up and looked perfectly
healthy while `index.add`, the next statement, ran **once in ~450 opportunities**.
Every semantic arm searched an empty index and paid ~32 ms per request to do it.
The store is now scheduled as its own task so the teardown performs no awaits.

Both failures produced clean-looking tables, which is why every arm now counts
keys directly from Redis and the summary refuses to call an arm "clean" when it
recorded zero semantic hits or indexed nothing.

Reproduce with `./loadtest/run_semantic.sh`. Raw scrapes, CSVs and key counts:
[`loadtest/results/semantic/`](loadtest/results/semantic/). Threshold sweep:
`.venv/bin/python -m evals.threshold_sweep --write`.

### Noisy neighbour: does one tenant's burst harm another?

Two tenants on distinct `tenant_id`s, one backend, cache off, auth on. The victim
is **open-loop** (fixed request rate regardless of latency); the neighbour is
closed-loop. That asymmetry is deliberate: a closed-loop victim issues fewer
requests exactly when it is being harmed, and the measured damage would come out
smaller than the real damage.

| arm | victim p95 | Δ vs baseline | victim requests | noisy completed |
|---|---|---|---|---|
| victim alone | **780 ms** | — | 120 | 0 |
| victim + noisy | **5800 ms** | **+5020 ms** | 46 | 403 |

**Latency isolation does not hold, and it cannot.** A neighbour's burst costs the
victim **7.4× its p95**. The only isolation mechanism this gateway has is the
monthly spend ceiling, and a spend ceiling does not bound instantaneous
concurrency — nothing stops an in-budget tenant filling a single-slot backend's
queue. This is a property of the architecture, not a tuning problem.

**And that number is a lower bound.** The victim's completed requests fell from
120 to 46. Even open-loop, it could not sustain its 2 s pacing at 5 s latency, so
it lost **62% of its throughput** on top of the latency — and the p95 is measured
over the requests it did manage.

#### Budget isolation, unlike latency isolation, does work

Third arm: same load, but the noisy tenant's quota is sized to exhaust part-way
through. Split at its first quota denial, because averaging the two regimes
produces a number that looks like partial isolation and is an artefact of where
the boundary fell:

| period | victim requests | victim p50 | victim p95 | noisy admitted |
|---|---|---|---|---|
| before exhaustion | 9 | 5243 ms | 5519 ms | 80 |
| **after exhaustion** | 38 | **414 ms** | **1711 ms** | 8 |

**The victim recovers.** p50 returns to 414 ms against a 519 ms solo baseline,
and it completes 38 requests in the recovered period against 9 in the degraded
one. Pre-flight admission control does exactly what it claims: one tenant cannot
spend past its ceiling, and the neighbour gets its backend back.

**But a spend cap is not a rate cap.** After exhaustion the noisy tenant kept
sending — and kept being refused — at **1,556 req/s**. Across that arm
**186,699 requests reached the admission stage and 196 reached a backend**. The
victim's p95 recovered to 1711 ms, not to its 780 ms baseline, because refusing a
request is cheap but not free: it still costs a connection, a JWT verification
and a quota round trip on a single-worker gateway.

> **The quota for this arm has to be sized against what the tenant can actually
> spend in one arm, and that is not a constant.** An earlier campaign ran with
> `NOISY_QUOTA_USD=0.004` and the tenant settled at $0.00363 — 91% of the
> ceiling — so it was never refused, the split table was empty, and every other
> table in the arm looked entirely normal. An arm cannot detect its own
> misconfiguration, so `summarize_noisy.py` now says so explicitly when a
> quota-capped arm produces zero quota denials.

#### The audit log dropped rows, and said so

Every rejection-storm arm exceeds what the decision-log writer can persist. This
campaign dropped **123,975 of 186,699 rows (66%)** in the quota arm, and 65% in
each of the two others. The queue is bounded and drops rather than blocking the
request path, which is the intended trade — but it means **those arms' per-tenant
figures are drawn from an incomplete sample** and the tables above take their
percentiles from locust's client-side view instead. The counter is why that is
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
| victim alone | 780 ms | 120 |
| victim + noisy | 5800 ms | 46 |
| **victim + noisy, cap on** | **1000 ms** | **120 of 120** |

**Latency isolation now holds.** The victim's p95 lands within ~220 ms of its
solo baseline and it completes every one of the 120 requests it offered, against
46 without the cap. The neighbour is not starved either — it completed 225
requests across the arm, which is what a ceiling of 2 in-flight against ~540 ms
generations allows.

**Read the arm's numbers from locust, not from the decision log.** A working cap
turns a burst into a *rejection storm* — **186,253 attempts** from the noisy
tenant in 120 s, 1,553 req/s — and that is precisely the load the decision-log
writer sheds: it dropped **121,880 of 186,382 rows (65%)** for this arm.
Percentiles over that sample are meaningless, so `summarize_noisy.py` checks the
drop counter and refuses to let the table be read without the warning. The
gateway's own stage counters corroborate locust: 186,382 requests reached auth,
347 reached a backend.

**Refusing is still not free**, and that is the next section.

### The third instrument: bounding the gateway rather than the backend

A quota bounds what a tenant **costs**. An in-flight cap bounds how much of the
**backend queue** it holds. Neither bounds how often it may **knock on the
door** — and the arm above is what that omission looks like: 186,382 requests
each paying a JWT verification, a policy pass, a cache lookup and an admission
round trip in order to be told no, so that 347 could reach a backend.

So: a per-tenant **request-rate limit**, a token bucket in a registered Lua
script, checked immediately after auth and before everything else. Two arms, the
first measuring it alone and the second alongside the in-flight cap, because an
arm with two controls on can only show that *something* worked.

| arm | victim p95 | victim requests | noisy attempts | noisy completed |
|---|---|---|---|---|
| victim alone | 780 ms | 120 | — | — |
| victim + noisy | 5800 ms | 46 | 403 | 403 |
| in-flight cap only | **1000 ms** | **120** | 186,253 | 225 |
| **rate cap only** (5 req/s) | 5700 ms | 45 | 5,356 | 403 |
| **both** | **1200 ms** | **120** | 191,361 | 302 |

**A rate cap does not protect the backend, and the prediction said so before the
run.** At 5 req/s the limit sits far above what a serialising backend can serve
(~3.4 req/s), so it admits essentially everything the backend was already the
constraint on — the noisy tenant completed 403 requests either way — and the
victim stays at 5700 ms. Latency isolation comes from the in-flight cap or from
nothing.

#### Where the storm actually lands

The stage histograms answer the question the latency table cannot. Counts are
requests *reaching* that stage; means are what it charged each one.

| arm | auth | ratelimit | policy | cache | admission | upstream |
|---|---|---|---|---|---|---|
| in-flight cap only | 186,382 @ 0.05 ms | — | 186,382 @ 0.01 | 186,382 @ 0.00 | **186,382 @ 2.09** | 347 |
| rate cap only | 5,423 @ 0.05 ms | 5,375 @ 0.68 | 470 | 470 | 470 @ 0.80 | 470 |
| **both** | 191,501 @ 0.05 ms | 191,380 @ **1.90** | **730** @ 0.01 | 730 @ 0.00 | **730 @ 1.83** | 426 |

**Structurally the limit does exactly what it claims.** Against a near-identical
offered storm — 186,382 requests versus 191,501 — the number reaching policy,
the cache and admission falls from **186,382 to 730**, a 99.6% reduction. Nothing
downstream of the limiter sees the burst at all.

#### It relocated the cost. It did not remove it.

| arm | requests arriving | total gateway stage time | per request |
|---|---|---|---|
| in-flight cap only | 186,382 | **400.1 s** | 2.15 ms |
| **both caps** | 191,501 | **374.4 s** | 1.96 ms |

**99.6% fewer requests reach the pipeline, and the gateway does 6% less work.**
Over a 120-second arm both configurations spend around six minutes of wall-clock
inside instrumented stages.

The reason is in the stage table and is worth stating plainly: **the limiter's
own Redis round trip cost 1.90 ms under the storm against 0.68 ms in the
uncontended arm** — same code, same Redis, 35× the call rate, 2.8× the per-call
cost. It absorbed almost exactly what admission used to charge. A rate limit
implemented *inside* the process it is protecting moves the work one stage
earlier; it does not make the work go away.

**The floor is auth plus one Redis round trip**, and every refused request pays
it. Bounding *that* means refusing before the request has been attributed to
anyone — a connection-level limit in front of the process — which is a different
component, not a fourth entitlement. This gateway cannot fix it from the inside,
and the number above is what it costs not to.

**Use both.** They fail differently and they compose: the rate cap absorbed
191,059 of the 191,094 refusals in the combined arm and the in-flight cap only 35,
but the in-flight cap is still the one keeping the victim at 1200 ms rather than
5700. Neither is a substitute for the other, and the quota is a third thing
again.

Reproduce with `./loadtest/run_noisy.sh`. Per-tenant percentiles come from the
decision log rather than Prometheus — only `USD_SPEND` carries a tenant label —
and are exact rather than bucket-interpolated, except in the storm arms where the
log is a partial sample and locust's client-side view is used instead. Raw
output: [`loadtest/results/noisy/`](loadtest/results/noisy/).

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

### Declarative policy: what the rules cost to evaluate

Who may call what is a YAML file, versioned in git, so a change to entitlements
is a reviewable diff. The evaluator is hand-rolled and about a hundred lines —
**OPA and Casbin were both deliberately not used**, because an off-the-shelf
engine turns this into a configuration exercise and moves the semantics into
someone else's documentation.

Four decisions define those semantics, and each is pinned by a test:

- **an explicit `deny` beats an `allow`, wherever either sits in the file.** A
  revocation that a later rule can undo is not a revocation, and first-match-wins
  makes the meaning of a file depend on where somebody pasted a line.
- **no matching rule is a deny.** No implicit wildcard, so a truncated file
  denies everything rather than granting everything.
- **overlapping allows intersect their constraints.** Match a 1024-token rule and
  a 256-token rule and you get 256. Taking the maximum would mean adding a rule
  could only ever widen access.
- **a malformed file stops the gateway.** Absent means "not adopted yet" and
  falls back to the per-principal allow-list; unparseable means the rules cannot
  be trusted, and serving traffic under whatever the last valid state happened to
  be is worse than not serving it. Evaluation failure denies, which is the one
  handler here that turns a fault into a refusal rather than a degradation.

**Delegation is strictly subtractive.** An agent acting for a user presents an
`act` claim (RFC 8693 shaped) and gets the *intersection* of its own grant and
its delegator's — allowed only where both are, constrained by the tighter of each
ceiling. No rule written on the delegate can widen it, because the delegator's
decision is evaluated independently and then intersected. That is also why the
token is allowed to assert the claim at all: there is no value of `act` that
grants anything, so a forged one is not an escalation.

#### The cost, swept against rule count

Evaluation is linear in rules × served models, so one number from one file would
say nothing transferable. 4 users, 30 s per arm, **cache on** with 8 distinct
prompts — the policy stage runs on every request whether it hits or misses, and
serving from cache keeps the GPU's variance out of a microsecond-scale figure.

| rules | requests | policy stage (mean) | auth, for scale |
|---|---|---|---|
| none (allow-list) | 21,643 | **0.0150 ms** | 0.0507 ms |
| 1 | 21,466 | **0.0337 ms** | 0.0511 ms |
| 10 | 21,693 | **0.0359 ms** | 0.0498 ms |
| 100 | 22,960 | **0.0581 ms** | 0.0483 ms |
| 1000 | 17,837 | **0.2978 ms** | 0.0511 ms |

Two components, and they behave differently. **Having an engine at all costs
~0.019 ms** — the jump from the allow-list to a single rule, which is object
construction and the walk setup rather than matching. **Each additional rule
costs ~265 ns**, flat, which is what a linear scan of small tuples should cost.

**At any plausible policy size this is not where your latency is.** A thousand
rules put the stage at 0.30 ms against a gateway baseline of 1.44 ms and an
upstream call of ~1200 ms. The sweep's value is knowing where that stops being
true: the cost is linear with no index, so ten thousand rules would be ~3 ms and
would want one. Nothing here is optimised for a scale the project has not reached.

Every arm reports **zero policy denials**, and the summary checks it. A denied
request skips every stage after policy, so an arm quietly refusing its traffic
would be timing a shorter path and reporting it as the same one — the A3 quota
arm's lesson applied before rather than after.

Reproduce with `./loadtest/run_policy.sh`. Raw scrapes:
[`loadtest/results/policy/`](loadtest/results/policy/). Example rules:
[`config/policy.example.yaml`](config/policy.example.yaml).

### Shed-to-cheaper: measured, built, and refused

The plan for this project said it in one line: *only ship shedding if you first
measure the answer-quality delta on a held-out set.* The measurement was made and
**it refuses the feature**, so the gateway ships with load shedding built, tested
and off. That is the result, not an unfinished edge.

115 machine-graded tasks across four families — no LLM judge anywhere, because a
judge makes the headline number depend on a third model whose own delta nobody
measured. Greedy decoding, so the run reproduces byte-for-byte.

| model | correct | n | accuracy |
|---|---|---|---|
| `phi3:mini` | 106 | 115 | 0.922 |
| `llama3.2:1b` | 85 | 115 | 0.739 |

**delta +0.183, 95% CI [+0.091, +0.274], McNemar p = 0.0001.** Twenty-five of the
twenty-nine disagreements go against the cheaper model and four go the other way.
The tolerance was fixed at 10 points before the first run; the gate compares the
interval's **upper bound**, not the point estimate, so an under-powered eval fails
on width alone. Measuring less must never make shedding easier to turn on.

The loss is not spread evenly, which is why the report breaks it down:

| category | n | `phi3:mini` | `llama3.2:1b` | delta |
|---|---|---|---|---|
| factual | 35 | 1.000 | 0.886 | +0.114 |
| classification | 30 | 0.933 | 0.667 | +0.267 |
| format | 25 | 0.800 | 0.840 | **−0.040** |
| arithmetic | 25 | 0.920 | 0.520 | **+0.400** |

Instruction-following gets *better*. Arithmetic collapses: 25% of 240 answered
"12", 15 minutes in seconds answered "840". An average would have hidden the one
population that is actually harmed, and it is the population most likely to be
parsing the answer programmatically.

**The declared cheap tier never got this far.** `qwen3.5:0.8b` is a reasoning
model — 134 tokens to answer "Paris", 496 to answer "156", and at a 2048-token
ceiling 57 of 115 responses still returned no content at all. Under this
gateway's own 512-token cap it answers roughly half of a trivial set with an
empty string. It is cheaper per 1000 tokens and far more expensive per answer,
which is why the gate checks cost *per answer* and not the rate card.

#### What it does when you force it on

The mechanism still has to be shown to work, so `./loadtest/run_shed.sh` raises
the tolerance to 0.30 to open a path the evidence keeps closed. **That value must
not reach a deployment** and the script says so in its header and its output.
Same ramp, same prompts, same model requested, 6 users, 90 s per arm:

| arm | requests | failures | p50 ms | p95 ms | p99 ms |
|---|---|---|---|---|---|
| shedding off | 232 | 0 | 2200 | 2800 | 3100 |
| shedding on | 231 | 0 | 2200 | 2700 | 3000 |

| arm | → `phi3:mini` | → `llama3.2:1b` | shed | modelled spend |
|---|---|---|---|---|
| off | 241 | 0 | 0 | $0.002942 |
| on | 155 | 85 | 85 (all latency) | $0.002505 |

Shedding fired, moved 35% of the traffic, and cut modelled spend **14.9%**. Split
by whether the request was actually shed, from the decision log:

| | n | mean ms | p95 ms | TTFT ms | modelled cost |
|---|---|---|---|---|---|
| shed to `llama3.2:1b` | 85 | 2235 | 2638 | 1876 | $0.000648 |
| served by `phi3:mini` | 384 | 2216 | 2770 | 1867 | $0.004799 |

**Shedding bought no latency at all.** Per request it cost 39% less and took the
same time — mean 2235 ms against 2216 ms, TTFT identical to within 9 ms.

That is not a bug, and it is the most useful thing this campaign produced.
Shed-to-cheaper relieves latency only when the cheaper tier has **independent
capacity**. Here both models sit on one RTX 4060 and Ollama serialises them, so
moving a request from a 3.8B model to a 1.2B model makes its own generation
cheaper without shortening the queue it waits in. The gateway did exactly what it
was asked; the bottleneck was never the thing being shed.

It is the same shape as the rate-limit finding above — a limit inside the gateway
relocates a storm's cost rather than removing it. Both are cases of a control
that moves work around a boundary it cannot move work across. On a fleet where
the cheap tier is a separate pool, the latency argument for shedding returns; on
one shared accelerator, shedding is a **cost** control and should be sold as one.

#### Three candidates, and why the answer is not "pick a different pair"

The obvious response to a failed gate is to try another model. Three were
measured against the same 115 tasks:

| pair | delta | 95% CI | verdict |
|---|---|---|---|
| `llama3.2:1b` → `qwen3.5:0.8b` | — | — | disqualified: empty answers under the cap |
| `phi3:mini` → `llama3.2:1b` | +0.183 | [+0.091, +0.274] | over tolerance |
| `llama3.2:3b` → `llama3.2:1b` | +0.148 | [+0.066, +0.230] | over tolerance |

**The cheap side is the anchor.** `llama3.2:1b` scores 0.739, and every partner
that fits alongside it on an 8 GB card beats it by more than a 10-point tolerance
allows — including a model from its own family one size up. Arithmetic is the
recurring hole: 0.520, against 0.760 for the 3B and 0.920 for `phi3:mini`.

So the finding is structural rather than a search that has not finished yet. At
this parameter scale the step between adjacent tiers is a change in capability,
not a discount, and no pairing of them clears a tolerance worth shipping.
Shed-to-cheaper becomes viable when the expensive side is large enough that a
small model is a *near* substitute — which is a hardware statement about this
host, and it is the honest place to stop.

#### The parts worth defending

- **The report decides which pair may be shed**, not a setting. There is no
  `LCP_SHED_FROM_MODEL`, because it would let an operator point shedding at a
  model nobody measured — the whole gate defeated by an environment variable.
- **Two watermarks, never one threshold.** Shedding suppresses the signal that
  caused it, so a single threshold oscillates at the request rate.
- **And a release timer**, because that fix creates the opposite trap: a backend
  with no traffic produces no observations, its rolling p95 freezes above the low
  watermark, and the latch would be permanent. A quiet backend is released to find
  out whether it recovered — the bet the breaker's half-open state already makes.
- **A named model is not downgraded without `x-lcp-allow-downgrade`.** The router
  treats a named model as a correctness statement rather than a preference, and
  overriding it silently would contradict that in the one case where the caller
  cannot tell: a 200 carrying a plausible answer from something else.
- **The decision log records what answered.** `model` holds the served model and
  `shed_from` holds what was asked for. Leaving the requested model in `model`
  would price a shed request at the rate it was shed away from, so spend shedding
  would save nothing in the one place anybody would check.

Reproduce the measurement with `python -m evals.shed_quality --write` and the
campaign with `./loadtest/run_shed.sh`. Raw data:
[`evals/results/shed-quality/`](evals/results/shed-quality/),
[`loadtest/results/shed/`](loadtest/results/shed/).

### The ops view

`/ops` is a single self-contained page polling `/ops/api/snapshot`: tenant spend
against quota, per-model p50/p95/p99, breaker state lights, decisions by outcome,
and the cache split by kind. No template engine, no static directory, nothing
fetched from a CDN — an ops page that goes blank when the network is unhappy is
backwards, since the network being unhappy is when you want to look at it.

**It is off by default** (`LCP_OPS_DASHBOARD_ENABLED`). The page shows every
tenant's spend and volume in one table, which is exactly the cross-tenant view
the rest of the gateway works to prevent. When disabled the routes are not
registered at all rather than registered and returning 404 — a route that 404s
still appears in the schema and tells a prober what this deployment could be made
to expose. It carries no authentication of its own: the JWTs here identify
callers, not operators.

**It says when it is looking at a partial sample.** The decision-log writer sheds
rows under load — 44% in one measured arm — and it sheds hardest during exactly
the incidents this page exists for. A non-zero drop count puts a banner at the
top stating that every number below is a floor rather than a total. Rendering a
floor as a total would produce confident wrong conclusions, which is worse than
an obvious gap.

Two smaller decisions worth stating: percentiles are computed in Postgres over
**successful requests only**, because a refusal's latency is the time to refuse
and mixing those in would make a gateway that is denying everything look like the
fastest one you have ever run; and a tenant with no ceiling reports a **null**
quota fraction rather than 0%, because it is not "0% used", it is a tenant the
question does not apply to.

**There is still no ramp-load button**, which the plan sketched. Two things
justified leaving it out and only one of them has expired: shedding is built now,
and the page has a panel for it. The other stands — it would be a load-generating
endpoint inside a multi-tenant gateway, reachable by anything that can reach the
page. Drive load with `./loadtest/run_shed.sh` and watch it.

The shed panel prices shed traffic's tokens at the model they were shed away
from, and labels that column **counterfactual**: the other model would not have
produced the same token counts, so it indicates scale rather than money anybody
saved.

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
- **Spend figures published before 2026-08-01 undercounted.** The decision log
  priced each row at the model the caller *named* rather than the one that
  answered, so a request that named no model was recorded at `usd_cost("")` —
  zero — and refunded its whole quota reservation. Failed-over requests were
  priced at the tier they failed away from, and cache hits were billed for tokens
  nobody generated. Fixed, with the shape of each defect in `NEXT.md`. Load-test
  spend columns from earlier campaigns were not regenerated and are left as
  published; treat them as floors.

---

## Reproducing

```bash
make setup                        # venv, deps, git hooks
make up                           # postgres on 5433, redis on 6380
make check                        # ruff check . && pytest -- the whole gate
make warm                         # load the models an arm will touch
./loadtest/run_direct.sh          # step 1 baseline, no gateway
```

`make warm` is not optional before a campaign: a cold Ollama call measured
**54.5 s** on this host, and an unwarmed arm reports the model load as its own
latency.

The load tests talk to host Ollama on `http://localhost:11434`. There is a
second Ollama on 11435 belonging to another project; do not point this at it.

---

## What it does

281 tests, ruff clean. Every capability below is measured somewhere above.

**Who may call what.** JWT auth with entitlements resolved server-side, and a
declarative policy engine over YAML rules: deny beats allow whatever the order,
no match is a deny, overlapping allows intersect rather than relax, and a
malformed file stops the gateway rather than degrading to "no policy".
Delegation is strictly subtractive, so a forged claim cannot escalate.

**What it may cost.** Pre-flight spend admission — a tiktoken estimate, an atomic
Redis check-and-reserve, then settlement against real usage. Every request is
priced at the model that actually answered it.

**How much of the backend one tenant may hold.** A per-tenant in-flight cap and a
per-tenant request rate limit. These bound different resources and neither
substitutes for the other; see below.

**Where the request goes.** Routing across three configured Ollama backends by
`cheapest | fastest | quality`, with a per-backend circuit breaker and failover
that is only possible before the first byte reaches the client.

**What it can avoid doing twice.** An exact-match cache with single-flight, and a
semantic cache with a threshold measured before the layer was built. Concurrent
identical prompts share one embedding round trip; a paraphrase can optionally
wait for a near-enough answer already generating.

**What it will not do quietly.** Load shedding to a cheaper model, built and
gated on a measured quality delta — which on this hardware refuses to arm. An
`/ops` view, off by default because it shows every tenant's spend, which marks
its own snapshot partial when the decision log has dropped rows.

**Three layers can serve an answer other than the one asked for** — the semantic
cache, semantic coalescing and shedding — and **all three are off by default**.
Each is a decision about a measured error rate, not a flag to flip.

**Three limits, three different resources**, and the campaign measures each
against the others rather than asserting they are complementary: `quota.py`
bounds spend, `concurrency.py` bounds the tenant's share of the backend queue,
`ratelimit.py` bounds its share of the gateway. Only the second recovers the
victim's latency; only the third keeps a rejection storm out of the pipeline;
neither substitutes for the other.

Not done, and deliberately not claimed:

- **A rate limit inside the gateway relocates the cost of a storm rather than
  removing it** — 99.6% fewer requests reach the pipeline for 6% less total
  gateway work, because the limiter's own Redis round trip costs what the
  pipeline behind it did. Bounding the floor needs a connection-level limit in
  front of the process, which is not built and is not an entitlement.
- **A coalesced follower's TTFT is the leader's total latency**, not the leader's
  TTFT. Live chunk relay to followers is not built; see the cache section. This
  applies to a semantically coalesced request too, and matters more there: it
  waited for an answer it may then be told is only 0.95 similar to what it asked.
- **Semantic coalescing is built and off by default.** A paraphrase arriving
  while a near-enough request is generating can wait for that answer rather than
  start a second generation — the window the semantic cache structurally cannot
  cover, since nothing is stored until the leader finishes. Measured through the
  gateway: **two concurrent paraphrases produce 2 generations with it off and 1
  with it on**, the second marked `x-lcp-cache: semantic` with its similarity
  recorded. Off by default because it accepts the *same* false-hit rate as the
  semantic cache on a different corpus, and 0.95 is the knee rather than a safe
  point. It is **best effort**: two paraphrases arriving genuinely simultaneously
  both find an empty registry and both generate, and closing that would mean
  holding a lock across the embedding — the cost this layer exists not to pay
  twice. No campaign number for it yet; the published semantic table is one user
  per prompt, so it cannot show this either way.
- **A 200 can carry no answer, and the gateway now counts it.** A reasoning
  model's preamble is billed against `max_tokens`, so a cap smaller than it
  returns empty content with `finish_reason: length` and a real charge. Verified
  against `qwen3.5:0.8b` — this project's own declared cheap tier — through a
  live gateway at the default cap: HTTP 200, empty content, 96 tokens, $4.32e-6.
  `lcp_answerless_responses_total` and a log line name the likely cause. It is
  not turned into an error: the upstream did what it was asked and the tokens
  were really spent.
- **Shed-to-cheaper is built and does not arm.** The measured delta is +0.183
  with a 95% upper bound of +0.274 against a 10-point tolerance fixed before the
  run, so the gateway refuses it. Forced on for one campaign, it cut modelled
  spend 14.9% and improved latency by nothing at all, because both models share
  one GPU — shedding relieves latency only where the cheaper tier has independent
  capacity. See the section above.
- **Proxy overhead is resolved per stage, not end to end.** The load test cannot
  see 4 ms through a backend with seconds of variance; two campaigns tried. The
  stage histograms answer it directly — see above.
- **Every storm arm's decision log is a partial sample.** The writer sheds 65% of
  rows under 1,500 req/s of refusals. That is the intended trade and it is
  counted, but per-tenant percentiles for those arms come from locust.
