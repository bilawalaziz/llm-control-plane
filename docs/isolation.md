# Tenant isolation under load

What one tenant's burst does to another, and the two instruments that bound it. A spend ceiling and a concurrency ceiling are different tools; only one of them recovers the victim's latency.

Part of the [llm-control-plane](../README.md) measurement write-up.

---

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
output: [`loadtest/results/noisy/`](../loadtest/results/noisy/).

