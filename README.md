# llm-control-plane

**When a company puts language models behind its products, every team's code
starts calling the same few models — and nothing in between is watching.** One
team's runaway job can spend the month's budget by lunchtime, or fill the queue
so everybody else's requests crawl, and the first anybody knows is the invoice.

This is the thing that goes in between. It decides **who may call what**, **what
it may cost**, and **how much of a busy machine any one team may hold** — and it
answers, for every request, what was decided and why.

![The operator view: five headline numbers over per-tenant spend, model latency,
backend health and cache outcomes](docs/img/ops.png)

**The proxy is not the contribution — the measurement is.** LiteLLM and Portkey
already exist. What follows is a cost and latency study of what a control plane
in front of a saturated inference backend actually does to your tail latency,
with a working gateway attached so the numbers mean something. It includes the
results that **refused a feature**: load shedding is built, measured, and does
not turn on, because the quality it costs was worse than the tolerance fixed
before the run.

Every number here was produced by a committed load test you can re-run, and the
full write-up of each campaign is in [`docs/`](docs/). Read
[Honesty of these numbers](#honesty-of-these-numbers) before quoting any of them.

## See it running, in about five minutes

```bash
make setup && make up     # venv, config from the tracked examples, Postgres + Redis
make warm                 # load the models — a cold call measured 54.5 s on this host
make run                  # the gateway, with /ops on   → http://127.0.0.1:8080/ops
make observe              # Prometheus + Grafana        → http://localhost:3300
make demo                 # in another terminal: one of everything, for the panels
```

**The JWT secret.** The gateway refuses to start on the development secret
published here. `make run`, `make run-stub` and the load-test scripts opt in for
local use; anywhere else, set `LCP_JWT_SECRET`.

**No GPU, no models pulled?** `make run-stub` runs the same gateway against the
test suite's own fake backend. Everything above the model is real — auth, policy,
admission, the limits, the caches, the decision log; only the inference is
invented, and the script says so where it matters.

`make demo` provokes each decision the gateway can make, because a dashboard of
nothing but successes demonstrates half of it: a cache hit that runs no model, a
credential refused by policy, and a burst where two requests are served and six
are turned away by the in-flight cap. [`docs/demo.md`](docs/demo.md) is what each
step is showing.

**Poking at the API:** [`api/openapi.json`](api/openapi.json) imports into Postman
or Insomnia; [`api/gateway.http`](api/gateway.http) is the same requests for
anyone who would rather click Send in an editor. Both are checked against the
running app by the suite.

**How it is built:** [architecture](docs/architecture.md) — the request path,
what each stage owns, and which way every dependency fails ·
[design](docs/design.md) — the decisions that could have gone the other way, and
what each costs · [workflow](docs/workflow.md) — setup, the gate, and how a
measurement is run so its result can be trusted.

---

## What it does

`make check` is the gate — ruff, formatting, and a suite whose size is whatever
`make test` reports. Every capability here is measured in [`docs/`](docs/).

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
substitutes for the other; see [isolation](docs/isolation.md).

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
its own snapshot partial when the decision log has dropped rows, and drills down
to one tenant's traffic and the limits actually enforced on it.

**How the rules change.** An `/admin` panel that edits policy and entitlements at
runtime by **writing the file** — so a change stays the reviewable diff the
policy engine was designed around — and shows what the change would do to every
(subject, model) pair before it is made. Off by default, writes gated on an
operator token that is separate from tenant auth. See
[admin](docs/admin.md).

**How an agent asks.** An MCP server over that same API — an HTTP client of it,
not a second copy — whose most useful tool answers **"would this call be
permitted"** without making it, naming the stage that would refuse it. `mcp` is an
optional extra; the gateway's runtime dependencies are unchanged. See
[mcp](docs/mcp.md).

**Three layers can serve an answer other than the one asked for** — the semantic
cache, semantic coalescing and shedding — and **all three are off by default**.
Each is a decision about a measured error rate, not a flag to flip.

## What the measurements found

Every number here was produced by a committed campaign you can re-run, and each
links to how it was arrived at — including the runs that were thrown away.

| Finding | Detail |
|---|---|
| **The cache moves throughput by about two orders of magnitude**, not because it makes the backend faster but because it removes requests from a queue-bound backend's queue: hundreds of req/s or single digits on the same hardware, depending on how often traffic repeats. Two runs gave 270 vs 4.6 req/s and 852 vs 6.3 req/s, so the scale holds and an exact multiplier does not | [caching](docs/caching.md) |
| **The gateway costs ~10 ms**, visible only at concurrency 1 — at 50 users queueing buries it, and reporting "free under load" would report the instrument's limits as a property of the system | [overhead](docs/overhead.md) |
| **A spend ceiling does not buy latency isolation.** A neighbour's burst took the victim's p95 from 780 ms to 5800 ms; only a concurrency cap recovered it, and only a rate limit kept a rejection storm out of the pipeline | [isolation](docs/isolation.md) |
| **Shed-to-cheaper is built and refuses to arm.** Three candidate pairs, one tolerance fixed before any run, all three failed — the cheap tier anchors the comparison, so a fourth would not help | [shedding](docs/shedding.md) |
| **A semantic cache is the only layer that can be wrong**, so the threshold was measured first: paraphrases and adversarial near-misses overlap almost entirely, and 0.95 is a knee rather than a safe point | [semantic](docs/semantic.md) |
| **Coalescing makes cost stop depending on arrival timing.** The same 35 paraphrases cost 35, 24 or 18 generations with it off, decided only by how they happened to arrive; with it on, 25, 18, 18. It is worth most exactly where the semantic cache is worth nothing — the two cover disjoint windows | [coalescing](docs/coalescing.md) |
| **Three defects were found by running rather than reading** — an embedding backend that returned identical vectors for different words, cache writes lost in a teardown, and arms that reported clean while measuring nothing | [semantic](docs/semantic.md) |
| **The policy stage costs about 0.03–0.06 ms for up to 100 rules** (0.30 ms at 1,000), swept against rule count | [policy](docs/policy.md) |
| **The ops view marks its own snapshot partial** when the decision log has shed rows — which it does hardest during the incidents somebody opens it to understand | [ops](docs/ops.md) |
| **An admin panel and a git workflow are not a trade-off.** The panel writes the file and reloads from it, so it can do nothing a diff cannot show; what it adds is the impact table — which credential loses which model — computed before the write | [admin](docs/admin.md) |
| **"Would this call be permitted" is answerable without making it**, and worth answering: otherwise the only way to ask is to try, which spends quota, takes a slot, and writes a refusal somebody has to interpret later | [mcp](docs/mcp.md) |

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
  [overhead](docs/overhead.md).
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
latency. [workflow](docs/workflow.md) covers the rest — the gate, adding a
capability, and how to tell a real measurement from a clean-looking artefact.

The load tests talk to host Ollama on `http://localhost:11434`. There is a
second Ollama on 11435 belonging to another project; do not point this at it.

---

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
  TTFT. Live chunk relay to followers is not built; see [caching](docs/caching.md). This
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
  point. It is **best effort**: a pair arriving genuinely simultaneously both find
  an empty registry and both generate, and closing that would mean holding a lock
  across the embedding — the cost this layer exists not to pay twice. **In
  aggregate that pairwise limit matters far less than it sounds**: at 0 ms
  designed spread, where the semantic cache serves nothing at all, coalescing
  still absorbed 10 of 35 requests. It is the only arm whose result moves between
  replicates, because there it is a race — see
  [coalescing](docs/coalescing.md).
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
  capacity. See [shedding](docs/shedding.md).
- **Proxy overhead is resolved per stage, not end to end.** The load test cannot
  see 4 ms through a backend with seconds of variance; two campaigns tried. The
  stage histograms answer it directly — see [overhead](docs/overhead.md).
- **Every storm arm's decision log is a partial sample.** The writer sheds 65% of
  rows under 1,500 req/s of refusals. That is the intended trade and it is
  counted, but per-tenant percentiles for those arms come from locust.

## Licence

All rights reserved. The source is published to be read and evaluated; see
[LICENSE](LICENSE).
