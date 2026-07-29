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

> ⚠️ **These numbers predate the router.** They were taken against a
> single-backend path, before routing, failover, circuit breaking and the cache
> were wired in. They remain accurate for what they measure — the proxy overhead
> of the step-2 gateway — and they are **not** a measurement of the system as it
> now stands. Re-running them against the three-backend path is the next piece of
> work, and no figure here should be quoted as the gateway's current cost or
> latency until that happens.
>
> The backend set also changed after these runs: `mistral:latest` was dropped
> because llama + phi + mistral is 7.9 GB against ~6.0 GB usable, and a set that
> does not fit does not fail — it pages, at roughly 54s per reload, which a load
> test would report as gateway latency.

### Baseline: backend direct, no gateway in the path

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

- [x] Step 1 — committed baseline load test, no gateway in the path
- [ ] Step 2 — streaming gateway + Postgres decision log
- [ ] Step 3 — JWT auth and principals
- [ ] Step 4 — pre-flight admission control
- [ ] Step 5 — three backends and routing
- [ ] Step 6 — per-backend circuit breaker
- [ ] Step 7 — exact-match cache
