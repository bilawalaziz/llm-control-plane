# What the cache does

Hit rate is reported against the workload's distinct-prompt count, because a hit rate on its own describes the corpus rather than the cache. Includes the stampede the first campaign found and the single-flight arm that fixed it.

Part of the [llm-control-plane](../README.md) measurement write-up.

---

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
billed — see [Honesty](../README.md#honesty-of-these-numbers).

**The hit-rate column is the least interesting one in the table.** It tracks the
repeat rate by construction. The column that says something about the system is
*upstream calls*: 16 requests reached a backend out of 24,233.

**The result is what that does to the shape of the system.** A hit is served from
Redis in ~11 ms; a miss waits on a serialising GPU for ~950 ms. So the same
gateway, same hardware, same concurrency, delivers **hundreds of req/s or single
digits** depending on how often the traffic repeats — **about two orders of
magnitude**. The cache does not make the backend faster. It removes requests
from the queue, and on a queue-bound backend that is the only lever that changes
throughput at all.

**No exact multiplier is quoted, because it did not hold between runs.** The table
above is the first campaign: 270 against 4.6 req/s
([`u8_stats.csv`](../loadtest/results/cache/u8_stats.csv),
[`u512_stats.csv`](../loadtest/results/cache/u512_stats.csv)). The later
single-flight-off arms, with the same user count and duration, gave 852 against
6.3 req/s
([`u8-sffalse_stats.csv`](../loadtest/results/cache/u8-sffalse_stats.csv),
[`u512-sffalse_stats.csv`](../loadtest/results/cache/u512-sffalse_stats.csv)).
Read the `gateway total` row in each. Both runs support the direction and the
scale, and no explanation for the gap between them is recorded.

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

Run the arms with `./loadtest/run_cache.sh`. It now runs each pool size with
single-flight off and on, writing `u<N>-sffalse_*` and `u<N>-sftrue_*`; it no
longer writes the unsuffixed files the first table was read from. Raw scrapes and
CSVs: [`loadtest/results/cache/`](../loadtest/results/cache/).

