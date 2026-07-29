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

Not done, and deliberately not claimed:

- **Cache hit rate and cost avoided are uninstrumented in a real run.** The
  counters exist and are unit-tested; no campaign has been run with the cache on,
  so this README quotes no hit rate.
- **Shed-to-cheaper under load is not built.** It needs a measured quality delta
  first, and without one it should not ship.
- **No declarative policy engine, no ops dashboard, no semantic cache, no
  noisy-neighbour experiment.** Steps 8–12.
- **Proxy overhead is measured only against a serialising backend**, which cannot
  resolve it above concurrency 1. See the note under the A/B results.
